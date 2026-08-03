# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

MSB Sales Chatbot — a Vietnamese-language financial product advisor for MSB (Ngân hàng TMCP Hàng Hải Việt Nam). It has two independent front-ends sharing the same OpenRouter/Azure LLM backends, plus a content pipeline that crawls msb.com.vn, compiles raw pages into a product knowledge base, and verifies chatbot answers against it.

The project is **not a git repository**. Most prose (skills, prompts, README) is in Vietnamese.

## The data pipeline (the core architecture)

Three stages, run in order, each its own CLI module under `src/`:

1. **Crawl** (`python -m src.crawler`) — Crawl4AI deep-crawls msb.com.vn and writes one markdown file per page into `documents/raw/` (~600 files). Filenames are derived from the URL (`build_output_filename`). Batch mode (no URL arg) reads the `urls` string in `src/config.py`.
2. **Compile** (`python -m src.compile_pipeline`) — filters `documents/raw/` down to product pages (via `PRODUCT_PATTERNS` / `SKIP_PATTERNS`), chunks them to fit token limits, and sends each chunk to Azure GPT-4o using `skills/product_compiling/SKILL.md` as the extraction prompt. Output is the single curated file `documents/wiki/msb-products-compiled.md`. Supports **incremental updates**: `documents/.compile_manifest.json` stores per-file MD5 hashes; on re-run only added/modified/removed files are sent to the LLM (full recompile if >30 changes or `--full`).
3. **Serve / Verify** — `msb-products-compiled.md` is the knowledge base injected into both the chatbot system prompt and the hallucination checker.

`documents/wiki/msb-products-compiled.md` is **generated** — edit the raw sources or the compiling skill and re-run the pipeline rather than hand-editing it.

## Two front-ends (kept in sync manually)

- **Python CLI** (`src/chatbot.py`, `python -m src.chatbot`) — streaming SSE chat loop. `src/prompt_builder.py` builds the system prompt by injecting `msb-products-compiled.md` into the `{{PRODUCT_CATALOG}}` placeholder in `skills/acknowledge_validation_sale/SKILL.md`. Model menu options route through `src/llm_clients.py` (`azure_stream` / `openrouter_stream`). Note: menu option 1 streams from **Azure** despite the "OpenRouter GPT-4o" label, and option 4 runs all three models A/B/C.
- **Next.js web app** (`frontend/`, `cd frontend && npm run dev`) — `src/app/api/chat/route.ts` is a thin streaming proxy to OpenRouter; `src/components/chat.tsx` is the whole UI. The web app uses its **own** short system prompt (`SYSTEM_PROMPT` env var or a hardcoded default in `route.ts`) and does **not** load the compiled knowledge base — it is not wired to `prompt_builder.py`. Keep this in mind when changing prompts: the CLI and web app have separate prompt sources.

Both back-ends speak the OpenAI chat-completions SSE format. `src/llm_clients.py` contains the UTF-8/surrogate sanitization (`sanitize_text`, `safe_json_bytes`, incremental decoder) that keeps Vietnamese text from breaking the stream — reuse those helpers rather than re-parsing SSE by hand.

## Skills (LLM prompts, not code)

`skills/*/SKILL.md` are the system prompts that define each LLM stage. They are the highest-leverage files for behavior changes:
- `acknowledge_validation_sale/` — the customer-facing sales persona (CLI chatbot). Contains the `{{PRODUCT_CATALOG}}` placeholder.
- `product_compiling/` — the extraction schema used during compile.
- `hallucination_check/` — the auditor prompt used by `src/hallucination_check.py`.

## Hallucination check

`src/hallucination_check.py` is an LLM-as-judge that scores a response against `msb-products-compiled.md` and returns a structured `HallucinationResult` (PASS / WARNING / FAIL with per-claim status). Run standalone: `python -m src.hallucination_check -r "<response>"` or `-f <file>`. It is **not** yet wired into either chat loop — it is a standalone verification tool.

## Commands

```bash
# Python (run from project root)
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then fill in keys

python -m src.chatbot                       # CLI chatbot
python -m src.crawler <url> --depth 2       # crawl (omit url = batch from config)
python -m src.compile_pipeline              # incremental compile (--full to force)
python -m src.compile_pipeline --filter the # compile only matching files
python -m src.prompt_builder                # print/inspect the built system prompt
python -m src.hallucination_check -r "..."  # verify a response

# Next.js frontend (run from frontend/)
cd frontend && npm install
npm run dev        # dev server on :3000
npm run build
npm run lint
```

## Configuration

- Python config is centralized in `src/config.py` (loads root `.env`). Azure and OpenRouter keys + model IDs live there.
- The frontend reads `frontend/.env.local` (`OPENROUTER_API_KEY`, optional `SYSTEM_PROMPT`).
- Default model IDs reference `qwen/qwen3.5-9b` and `google/gemma-4-31b-it`; the CLI menu labels say "Qwen 3.5" / "Gemma 4". Keep model IDs consistent across `config.py`, `route.ts`, and `chat.tsx` when changing models.

## Frontend caveat

`frontend/AGENTS.md` warns that this is a non-standard Next.js (v16) with breaking changes — read `frontend/node_modules/next/dist/docs/` before writing frontend code rather than relying on prior Next.js knowledge.

## Notes

- `taste-skill-main/` is a vendored third-party skill repo, unrelated to the chatbot — ignore unless explicitly asked.
- `frontend/.kiro*` directories belong to the KiroGraph code-graph tool, not application code.
- `.env` is gitignored; never commit real keys. README references `documents/msb-sale-knowledge.md`, but the actual knowledge file the code uses is `documents/wiki/msb-products-compiled.md`.
</content>
</invoke>
