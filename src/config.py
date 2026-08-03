"""Centralized configuration and path management."""

import os
from pathlib import Path
from dotenv import load_dotenv

# Project root = parent of src/
PROJECT_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(PROJECT_ROOT / ".env")

# ── Paths ──
SKILLS_DIR = PROJECT_ROOT / "skills"
DOCUMENTS_DIR = PROJECT_ROOT / "documents"

SKILL_PATH = SKILLS_DIR / "acknowledge_validation_sale" / "SKILL.md"
KNOWLEDGE_PATH = DOCUMENTS_DIR / "msb-sale-knowledge.md"

# ── Azure OpenAI ──
AZURE_ENDPOINT = os.getenv("AZURE_OPENAI_LLM_URL", "")
AZURE_API_KEY = os.getenv("AZURE_OPENAI_LLM_API_KEY", "")
AZURE_MODEL = os.getenv("AZURE_OPENAI_LLM_MODEL", "gpt-4o")
AZURE_API_VERSION = "2024-08-01-preview"

# ── OpenRouter ──
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL_1 = os.getenv("OPENROUTER_MODEL_1", "qwen/qwen3.5-9b")
OPENROUTER_MODEL_2 = os.getenv("OPENROUTER_MODEL_2", "google/gemma-4-31b-it")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# ── Bedrock (Claude) ──
BEDROCK_REGION = os.getenv("AWS_REGION", "ap-southeast-1")
OPUS_ARN = os.getenv("OPUS_ARN", "")
SONNET_ARN = os.getenv("SONNET_ARN", "")
HAIKU_ARN = os.getenv("HAIKU_ARN", "")

# ── Cohere (embeddings + rerank — used by KNOWLEDGE_MODE=rag) ──
COHERE_API_KEY = os.getenv("COHERE_API_KEY", "")
COHERE_EMBED_ID = os.getenv("COHERE_EMBED_ID", "embed-v4.0")
COHERE_RERANK_ID = os.getenv("COHERE_RERANK_ID", "rerank-v4.0-pro")

# ── Active knowledge base (the compiled product wiki) ──
PRODUCTS_WIKI = DOCUMENTS_DIR / "wiki" / "msb-products-compiled.md"


def _envbool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


# ── Knowledge injection strategy (how the wiki is fed to the chatbot) ──
#   in_context → inject the entire wiki every turn (simplest; most tokens)
#   category   → an LLM routes the query to the relevant wiki sections and
#                injects only those (no embeddings; big token savings)
#   rag        → embed + retrieve only the most relevant chunks (Cohere);
#                not yet wired — currently falls back to `in_context`
KNOWLEDGE_MODE = os.getenv("KNOWLEDGE_MODE", "in_context").strip().lower()

# category mode: max number of wiki sections to inject per query
CATEGORY_MAX_SECTIONS = int(os.getenv("CATEGORY_MAX_SECTIONS", "4"))
# model used for the cheap category-routing classification call
CATEGORY_ROUTER_ARN = os.getenv("CATEGORY_ROUTER_ARN", HAIKU_ARN)

# rag mode
RAG_TOP_K = int(os.getenv("RAG_TOP_K", "5"))
RAG_CANDIDATES = int(os.getenv("RAG_CANDIDATES", "20"))
RAG_RERANK = _envbool("RAG_RERANK", "true")
# Minimum cosine similarity score to keep a chunk (0.0–1.0). Chunks below this
# threshold are discarded even if they'd otherwise be in the top-K.
RAG_TOP_P = float(os.getenv("RAG_TOP_P", "0.3"))
VECTORDB_DIR = PROJECT_ROOT / "vectordb"

# ── Prompt caching (Bedrock/Anthropic): cache the static system block so
#    repeated turns reuse it at a fraction of the input-token cost.
#    Most effective with KNOWLEDGE_MODE=in_context (static block across turns). ──
PROMPT_CACHE = _envbool("PROMPT_CACHE", "false")

# ── Hallucination check: auto-verify each chatbot response against the wiki.
#    Adds one LLM call per turn (latency + cost). ──
HALLUCINATION_CHECK = _envbool("HALLUCINATION_CHECK", "false")
# Model used for the hallucination check (bedrock model name: haiku/sonnet/opus)
HALLUCINATION_MODEL = os.getenv("HALLUCINATION_MODEL", "haiku")

# -- Crawl Page URLs --
urls = '''
https://www.msb.com.vn/khach-hang-ca-nhan/
'''
