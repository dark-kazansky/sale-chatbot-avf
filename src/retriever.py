#!/usr/bin/env python3
"""
Knowledge retriever — selects what slice of the compiled wiki to inject into
the chatbot system prompt, based on KNOWLEDGE_MODE in .env.

Modes:
  in_context → return the entire wiki (simplest; most tokens)
  category   → an LLM (cheap Haiku) routes the query to the most relevant wiki
               sections and returns only those (no embeddings; big savings)
  rag        → Cohere embed + numpy cosine search + optional Cohere rerank.
               Vectors cached in vectordb/ as .npz. Rebuilds automatically
               when the wiki changes.

Public API:
    get_knowledge(query: str | None) -> str
    build_index(force: bool = False)     # CLI: python -m src.retriever --build

Any failure in a smart mode falls back to returning the entire wiki, so the
chatbot never breaks just because routing/embedding was unavailable.
"""

import re
import json
import hashlib
import functools
from pathlib import Path

import numpy as np

from src.config import (
    PRODUCTS_WIKI, KNOWLEDGE_MODE, CATEGORY_MAX_SECTIONS, CATEGORY_ROUTER_ARN,
    RAG_TOP_K, RAG_CANDIDATES, RAG_RERANK, RAG_TOP_P,
    COHERE_API_KEY, COHERE_EMBED_ID, COHERE_RERANK_ID,
    VECTORDB_DIR,
)

_SEP = re.compile(r"^---\s*$", re.MULTILINE)
_MIN_CHUNK_CHARS = 200

# Vector store paths
_INDEX_PATH = VECTORDB_DIR / "embeddings.npz"
_META_PATH = VECTORDB_DIR / "meta.json"


# ══════════════════════════════════════════════════════════════
# Wiki loading & chunking (shared by all modes)
# ══════════════════════════════════════════════════════════════

@functools.lru_cache(maxsize=1)
def _load_wiki() -> str:
    """Load the compiled product wiki (cached in memory)."""
    if not PRODUCTS_WIKI.exists():
        print(f"⚠️  Knowledge file not found: {PRODUCTS_WIKI}")
        return ""
    return PRODUCTS_WIKI.read_text(encoding="utf-8", errors="replace")


def _chunk_title(text: str) -> str:
    """Derive a short title for a chunk: first markdown heading, else first line."""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            return s.lstrip("#").strip()
    for line in text.splitlines():
        s = line.strip()
        if s:
            return s[:80]
    return "(untitled)"


@functools.lru_cache(maxsize=1)
def _chunks() -> tuple:
    """Split the wiki into sections on `---` separators. Short fragments are
    merged into the previous chunk. Returns a tuple of {id, title, text} dicts."""
    text = _load_wiki()
    if not text:
        return tuple()

    raw = [p.strip() for p in _SEP.split(text)]
    raw = [p for p in raw if p]

    merged: list[str] = []
    for part in raw:
        if merged and len(part) < _MIN_CHUNK_CHARS:
            merged[-1] = merged[-1] + "\n\n" + part
        else:
            merged.append(part)

    return tuple(
        {"id": i, "title": _chunk_title(t), "text": t}
        for i, t in enumerate(merged)
    )


# ══════════════════════════════════════════════════════════════
# Category routing mode
# ══════════════════════════════════════════════════════════════

def _overview() -> str:
    """A compact list of available section titles — used when there is no query
    yet (e.g., the welcome turn), so the assistant can still greet and funnel."""
    chunks = _chunks()
    if not chunks:
        return _load_wiki()
    lines = [f"- {c['title']}" for c in chunks]
    return "DANH MỤC KIẾN THỨC SẴN CÓ (Knowledge sections available):\n" + "\n".join(lines)


def _route_category(query: str) -> str:
    """Use a cheap LLM to pick the most relevant section IDs for the query,
    then return the full text of just those sections."""
    from src.llm_clients import bedrock_invoke

    chunks = _chunks()
    if not chunks:
        return _load_wiki()

    catalog = "\n".join(f"[{c['id']}] {c['title']}" for c in chunks)

    system = (
        "You are a routing classifier for an MSB bank knowledge base. "
        "Given a customer query and a numbered list of knowledge sections, "
        f"choose up to {CATEGORY_MAX_SECTIONS} section IDs most relevant to answering it. "
        "Respond with ONLY a JSON array of integer IDs, e.g. [3, 12]. "
        "If nothing is relevant, return []."
    )
    user = f"SECTIONS:\n{catalog}\n\nCUSTOMER QUERY: {query}\n\nRelevant section IDs (JSON array):"

    raw = bedrock_invoke(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        model_id=CATEGORY_ROUTER_ARN,
        max_tokens=80,
    )

    ids = _parse_ids(raw, max_id=len(chunks) - 1)
    if not ids:
        return _overview()

    selected = [chunks[i]["text"] for i in ids[:CATEGORY_MAX_SECTIONS]]
    return "\n\n---\n\n".join(selected)


def _parse_ids(raw: str, max_id: int) -> list[int]:
    """Extract integer section IDs from the router's reply, robust to prose/markdown."""
    match = re.search(r"\[[^\]]*\]", raw)
    candidates: list[int] = []
    if match:
        try:
            candidates = [int(x) for x in json.loads(match.group(0))]
        except (ValueError, json.JSONDecodeError):
            candidates = [int(x) for x in re.findall(r"\d+", match.group(0))]
    else:
        candidates = [int(x) for x in re.findall(r"\d+", raw)]

    seen, out = set(), []
    for i in candidates:
        if 0 <= i <= max_id and i not in seen:
            seen.add(i)
            out.append(i)
    return out


# ══════════════════════════════════════════════════════════════
# RAG mode — Cohere embed + numpy cosine + optional Cohere rerank
# ══════════════════════════════════════════════════════════════

def _wiki_hash() -> str:
    """MD5 of the wiki file — used to detect when re-embedding is needed."""
    if not PRODUCTS_WIKI.exists():
        return ""
    return hashlib.md5(PRODUCTS_WIKI.read_bytes()).hexdigest()


def _cohere_embed(texts: list[str], input_type: str = "search_document") -> np.ndarray:
    """Embed a list of texts using Cohere embed API. Returns (N, dim) float32 array."""
    import cohere

    co = cohere.ClientV2(api_key=COHERE_API_KEY)

    # Cohere embed-v4 accepts up to 96 texts per call
    batch_size = 96
    all_embeddings = []

    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        resp = co.embed(
            model=COHERE_EMBED_ID,
            input_type=input_type,
            texts=batch,
            embedding_types=["float"],
        )
        all_embeddings.extend(resp.embeddings.float_)

    return np.array(all_embeddings, dtype=np.float32)


def _cohere_rerank(query: str, documents: list[str], top_n: int) -> list[int]:
    """Rerank documents with Cohere. Returns sorted indices (most relevant first)."""
    import cohere

    co = cohere.ClientV2(api_key=COHERE_API_KEY)
    resp = co.rerank(
        model=COHERE_RERANK_ID,
        query=query,
        documents=documents,
        top_n=top_n,
    )
    return [r.index for r in resp.results]


def _index_is_current() -> bool:
    """Check if the saved index matches the current wiki (by hash)."""
    if not _INDEX_PATH.exists() or not _META_PATH.exists():
        return False
    try:
        meta = json.loads(_META_PATH.read_text(encoding="utf-8"))
        return meta.get("wiki_hash") == _wiki_hash()
    except Exception:
        return False


def build_index(force: bool = False) -> None:
    """Build (or rebuild) the embedding index from the wiki chunks.
    Skips if the index is already up-to-date unless force=True."""
    if not force and _index_is_current():
        print("✅ Embedding index is up-to-date.")
        return

    chunks = _chunks()
    if not chunks:
        print("❌ No chunks to embed.")
        return

    texts = [c["text"] for c in chunks]
    titles = [c["title"] for c in chunks]

    print(f"🔄 Embedding {len(texts)} chunks with Cohere {COHERE_EMBED_ID}...")
    embeddings = _cohere_embed(texts, input_type="search_document")
    print(f"   ✅ Embeddings shape: {embeddings.shape}")

    # Save
    VECTORDB_DIR.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(_INDEX_PATH, embeddings=embeddings)

    meta = {
        "wiki_hash": _wiki_hash(),
        "wiki_file": str(PRODUCTS_WIKI.name),
        "num_chunks": len(chunks),
        "embed_model": COHERE_EMBED_ID,
        "embed_dim": int(embeddings.shape[1]),
        "titles": titles,
    }
    _META_PATH.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"   ✅ Index saved: {_INDEX_PATH.name} ({_INDEX_PATH.stat().st_size // 1024} KB)")


def _load_index() -> np.ndarray | None:
    """Load the embedding matrix from disk. Returns None if unavailable."""
    if not _INDEX_PATH.exists():
        return None
    try:
        data = np.load(_INDEX_PATH)
        return data["embeddings"]
    except Exception:
        return None


def _retrieve_rag(query: str) -> str:
    """Retrieve the most relevant wiki sections using cosine similarity,
    optionally followed by Cohere reranking."""
    chunks = _chunks()
    if not chunks:
        return _load_wiki()

    # Auto-build index if missing or outdated
    if not _index_is_current():
        try:
            build_index()
        except Exception as e:
            print(f"⚠️  Index build failed ({type(e).__name__}: {str(e)[:80]}); using entire wiki.")
            return _load_wiki()

    embeddings = _load_index()
    if embeddings is None or len(embeddings) != len(chunks):
        print("⚠️  Embedding index corrupted or mismatched; using entire wiki.")
        return _load_wiki()

    # Embed the query
    query_vec = _cohere_embed([query], input_type="search_query")[0]

    # Cosine similarity (normalize vectors first, handle edge cases)
    norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
    norms = np.where(norms == 0, 1.0, norms)
    normed_embeddings = embeddings / norms

    q_norm = np.linalg.norm(query_vec)
    if q_norm > 0:
        query_vec = query_vec / q_norm

    with np.errstate(all="ignore"):
        scores = np.nan_to_num(normed_embeddings @ query_vec, nan=0.0, posinf=0.0, neginf=0.0)

    # Filter by minimum relevance score (RAG_TOP_P)
    sorted_indices = np.argsort(scores)[::-1]
    top_indices = [int(i) for i in sorted_indices[:RAG_CANDIDATES] if scores[i] >= RAG_TOP_P]

    if not top_indices:
        # Nothing above threshold — return overview instead of empty
        return _overview()

    # Optional rerank
    if RAG_RERANK and COHERE_RERANK_ID and len(top_indices) > RAG_TOP_K:
        candidate_texts = [chunks[i]["text"] for i in top_indices]
        try:
            reranked_local = _cohere_rerank(query, candidate_texts, top_n=RAG_TOP_K)
            final_indices = [top_indices[j] for j in reranked_local]
        except Exception as e:
            print(f"⚠️  Rerank failed ({type(e).__name__}); using cosine top-K only.")
            final_indices = top_indices[:RAG_TOP_K]
    else:
        final_indices = top_indices[:RAG_TOP_K]

    selected = [chunks[i]["text"] for i in final_indices]
    return "\n\n---\n\n".join(selected)


# ══════════════════════════════════════════════════════════════
# Public dispatcher
# ══════════════════════════════════════════════════════════════

def get_knowledge(query: str | None) -> str:
    """Return the wiki text to inject into {{PRODUCT_CATALOG}} for this turn,
    according to KNOWLEDGE_MODE. Falls back to the entire wiki on any error."""
    mode = KNOWLEDGE_MODE

    if mode == "in_context":
        return _load_wiki()

    if mode == "category":
        if not query:
            return _overview()
        try:
            return _route_category(query)
        except Exception as e:
            print(f"⚠️  Category routing failed ({type(e).__name__}: {str(e)[:80]}); using entire wiki.")
            return _load_wiki()

    if mode == "rag":
        if not query:
            return _overview()
        try:
            return _retrieve_rag(query)
        except Exception as e:
            print(f"⚠️  RAG retrieval failed ({type(e).__name__}: {str(e)[:80]}); using entire wiki.")
            return _load_wiki()

    print(f"⚠️  Unknown KNOWLEDGE_MODE='{mode}'; using entire wiki.")
    return _load_wiki()


# ══════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import sys

    args = sys.argv[1:]

    # Build index command
    if "--build" in args:
        force = "--force" in args
        build_index(force=force)
        sys.exit(0)

    chunks = _chunks()
    print(f"KNOWLEDGE_MODE = {KNOWLEDGE_MODE}")
    print(f"Wiki: {PRODUCTS_WIKI.name} ({len(_load_wiki())//1000}k chars, {len(chunks)} sections)")
    print(f"Index exists: {_INDEX_PATH.exists()} | Current: {_index_is_current()}")

    q = " ".join(a for a in args if not a.startswith("--")) or None
    if q:
        out = get_knowledge(q)
        print(f"\nQuery: {q}")
        print(f"Selected knowledge: {len(out)//1000}k chars ({len(out)} chars)")
        print("\n--- first 800 chars ---")
        print(out[:800])
