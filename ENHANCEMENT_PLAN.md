# MSB Sales Chatbot — Enhancement Plan

_Review date: 2026-07-01. Based on a full read of `src/`, `frontend/`, `skills/`, and the docs._

## What this project is (as-built)

A Vietnamese-language financial-product advisor for MSB with three moving parts:

1. **Content pipeline** — `crawler.py` deep-crawls msb.com.vn into `documents/raw/` (~610 files), `compile_pipeline.py` filters + chunks + sends them to Claude Opus (Bedrock) to produce two curated wikis (`msb-products-compiled.md`, `msb-organization-compiled.md`).
2. **Two front-ends** — a Python CLI (`chatbot.py`) and a Next.js 16 web app (`frontend/`), both streaming OpenAI-style SSE, both able to route to Bedrock Claude (Haiku/Sonnet/Opus) or OpenRouter (Qwen/Gemma).
3. **Grounding tools** — a `retriever.py` with three knowledge-injection modes (`in_context` / `category` / `rag`) and a standalone `hallucination_check.py` LLM-judge.

The architecture is sound. The problems are drift, duplication, fragility, and the total absence of tests — not design.

---

## Findings by severity

### P0 — Correctness / will-bite-you-soon

1. **Fragile Bedrock stream parser** (`bedrock_client.py:59-132`). The AWS Event Stream binary frames are parsed by scanning for `{"type"` / `{"bytes"` and brace-counting to find the JSON end. This ignores the event-stream framing (length prefixes, CRC) and will mis-split if the model emits text containing unescaped-looking brace patterns at frame boundaries, or silently drop tokens. The `except (json.JSONDecodeError, KeyError, Exception)` swallows every error, so failures are invisible. This is the single riskiest piece of code in the repo — it's on the hot path for every Bedrock response in **both** front-ends.
   - **Fix:** parse the event stream properly. Either use `boto3`'s `invoke_model_with_response_stream` (which yields decoded events via `botocore.eventstream`) instead of hand-rolling over `httpx`, or add a real event-stream frame decoder. Keep bearer-token auth if that's a hard requirement, but decode frames correctly.

2. **`requirements.txt` is missing most runtime deps.** It lists only `httpx`, `python-dotenv`, `crawl4ai`. The code imports `boto3`, `botocore`, `fastapi`, `uvicorn`, `pydantic`, `numpy`, and `cohere`. A fresh `pip install -r requirements.txt` produces an environment that cannot run the API, the compile pipeline, or RAG mode.
   - **Fix:** pin all real dependencies. Consider splitting `requirements.txt` (runtime) from `requirements-dev.txt`, or move to `pyproject.toml`.

3. **Secrets are sitting in a plaintext `.env` on disk (5.3 KB, real keys).** The repo is not under git, so `.gitignore` protects nothing today. The moment this becomes a git repo (which the plan below recommends), there is a real risk of committing live Bedrock/OpenRouter/Cohere keys.
   - **Fix:** rotate any keys that have been shared; confirm `.env` is gitignored *before* `git init`; document key handling in the README.

### P1 — Drift & dead code (actively misleads anyone touching the repo)

4. **`README.md` describes a different project.** It documents an Azure/OpenRouter-only architecture, a wrong directory tree, a wrong knowledge file (`documents/msb-sale-knowledge.md`, which does not exist), and model list ("Qwen 3.6 (35B)"). It has no mention of Bedrock, the two wikis, the three knowledge modes, the FastAPI server, or `run.sh`.
   - **Fix:** rewrite the README to match the as-built system. `CLAUDE.md` is far more accurate — use it as the source of truth.

5. **Dead / stale config in `config.py`.** `KNOWLEDGE_PATH` points at the nonexistent `msb-sale-knowledge.md` and is unused. The Azure block (`AZURE_*`) is still wired into `hallucination_check.py` as the **default** provider (`provider="azure"`), even though every actual caller passes `provider="bedrock"`. This leaves two untested code paths (`_call_azure`, `_call_openrouter`) shipping with the module.
   - **Fix:** delete `KNOWLEDGE_PATH`; make `bedrock` the default provider in `check_hallucination`; either delete the Azure/OpenRouter judge paths or clearly mark them optional and cover them with config guards.

6. **The two front-ends disagree on model IDs.** `config.py` defaults to `qwen/qwen3.5-9b` and `google/gemma-4-31b-it`; the frontend hardcodes `qwen/qwen3.6-35b-a3b` and `google/gemma-3-27b-it`; `.env.example` uses yet another combination. The CLI menu label says "Qwen 3.5", the frontend card says "Qwen 3.5" but sends `qwen3.6-35b`. At least one of these is a broken model ID that will 400 at request time.
   - **Fix:** define the model catalog once (a single JSON/TS constant consumed by both, or have the frontend fetch it from the Python API) and verify each ID resolves on OpenRouter.

7. **Frontend model cards always say "OpenRouter."** `chat.tsx:242` hardcodes the sublabel `OpenRouter` on every card, including the three Bedrock models. Cosmetic but user-facing and wrong.

### P2 — Missing capabilities the code is already reaching for

8. **No tests anywhere.** Zero. The most fragile code (SSE/event-stream parsing, `_parse_ids`, `_parse_result` JSON extraction, chunking, category routing) is exactly the code that benefits most from unit tests and has none.
   - **Fix:** add `pytest`. Start with pure-function coverage (parsers, chunker, filename builder, prompt builder) — no network needed — then add a mocked-transport test for the stream parsers.

9. **Hallucination check is built but never wired into a live loop.** The CLI runs it only if `HALLUCINATION_CHECK=true` (off by default); the web app never calls `/api/check` at all despite the endpoint existing. So the flagship "grounded answers" feature is dark in the product people actually use.
   - **Fix:** wire `/api/check` into the web chat as a post-response verification badge (PASS/WARNING/FAIL), or make a deliberate decision to drop it. Right now it's half-built in three places.

10. **Web app markdown rendering is bold-only.** `formatMarkdown` in `chat.tsx` handles `**bold**` and nothing else — no lists, links, tables, or line-level headings. The compiled wiki and the sales persona both emit richer markdown, so answers render as walls of text.
    - **Fix:** use a small markdown renderer (e.g. `react-markdown` + `remark-gfm`), sanitized.

11. **RAG mode blocks the first query on a synchronous embed of the whole wiki.** `_retrieve_rag` auto-builds the index inline on first use (Cohere embed of every chunk), stalling the first user turn by seconds. Also `KNOWLEDGE_MODE=rag` is documented as "not yet wired" in `chatbot.py`'s docstring but is in fact implemented — another doc drift.
    - **Fix:** build the index at startup / as an explicit step (`python -m src.retriever --build`), and fix the docstring.

### P3 — Polish

12. **`.DS_Store` files committed throughout** (`skills/`, `frontend/src/`, root). Add to `.gitignore` and remove.
13. **`crawler.py` help text is inconsistent** — `--depth` default is `4` in code but help says `2`; README says `--max-pages` default `50` but code default is `None`.
14. **CORS in `api.py` is hardcoded to localhost:3000** — fine for dev, will need to be config-driven for any deployment.
15. **No structured logging** — everything is `print()` with emoji. Fine for a CLI, awkward for the FastAPI service (no request logs, no levels).

---

## Recommended phasing

**Phase 1 — Stop the bleeding (½–1 day).** Items 2, 4, 5, 12, 13. Fix `requirements.txt`, rewrite the README, delete dead config, gitignore + remove `.DS_Store`. Pure cleanup, no behavior change, unblocks everyone else.

**Phase 2 — De-risk the hot path (1–2 days).** Items 1, 8. Replace the hand-rolled Bedrock event-stream parser with a correct decoder, and add a pytest suite covering it plus the other parsers. This is where a latent production outage is hiding.

**Phase 3 — Unify the front-ends (1 day).** Items 6, 7, 3. Single source of truth for the model catalog; verify IDs; align the CLI and web app; confirm secret handling before any git init.

**Phase 4 — Finish the half-built features (2–3 days).** Items 9, 10, 11. Decide the fate of the hallucination check and wire it (or cut it), add real markdown rendering to the web UI, make RAG indexing explicit.

**Phase 5 — Deployment readiness (as needed).** Items 14, 15. Config-driven CORS, structured logging, and a deployment story for the FastAPI + Next.js pair.

---

## Two decisions worth making explicitly

- **One front-end or two?** Maintaining a Python CLI and a Next.js app that must be kept in sync by hand (and currently aren't) is a recurring tax. If the CLI is only a dev tool, say so and stop syncing model lists into it. If both are products, invest in the shared-catalog fix (item 6) so they can't drift.
- **Is the hallucination check part of the product?** It's implemented three times (CLI path, API endpoint, standalone CLI) and active in none by default. Either promote it to a first-class, on-by-default feature with a UI, or remove the dead endpoints. Half-built is the worst state.
