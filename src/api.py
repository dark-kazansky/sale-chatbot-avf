#!/usr/bin/env python3
"""
Retriever API — lightweight FastAPI server that exposes the knowledge retriever
to the Next.js frontend (or any HTTP client).

Endpoints:
  POST /api/prompt   → returns the full system prompt with knowledge injected
  GET  /api/health   → health check

Run:
  python -m src.api                     # default port 8000
  python -m src.api --port 8001         # custom port
  uvicorn src.api:app --reload          # dev mode with hot reload
"""

import argparse
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from src.prompt_builder import build_prompt
from src.config import KNOWLEDGE_MODE, OPUS_ARN, SONNET_ARN, HAIKU_ARN

app = FastAPI(title="MSB Knowledge Retriever API", version="1.0")

# Allow the Next.js frontend (localhost:3000) to call this API
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_methods=["POST", "GET"],
    allow_headers=["*"],
)


class PromptRequest(BaseModel):
    query: str | None = None


class PromptResponse(BaseModel):
    system_prompt: str
    knowledge_mode: str
    chars: int


@app.get("/api/health")
def health():
    return {"status": "ok", "knowledge_mode": KNOWLEDGE_MODE}


@app.post("/api/prompt", response_model=PromptResponse)
def get_prompt(req: PromptRequest):
    """Build and return the system prompt with knowledge injected for the given query."""
    prompt = build_prompt(query=req.query)
    return PromptResponse(
        system_prompt=prompt,
        knowledge_mode=KNOWLEDGE_MODE,
        chars=len(prompt),
    )


# ── Bedrock chat streaming (called by the Next.js frontend) ──

BEDROCK_MODELS = {
    "haiku": HAIKU_ARN,
    "sonnet": SONNET_ARN,
    "opus": OPUS_ARN,
}


class BedrockChatRequest(BaseModel):
    model: str  # "haiku", "sonnet", or "opus"
    system_prompt: str
    messages: list[dict]


@app.post("/api/chat/bedrock")
def bedrock_chat(req: BedrockChatRequest):
    """Stream a Bedrock Claude response as plain text chunks using bearer token auth."""
    import json
    from src.config import PROMPT_CACHE
    from src.bedrock_client import bedrock_invoke_stream, _has_bearer_token

    model_id = BEDROCK_MODELS.get(req.model)
    if not model_id:
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse(
            f"Unknown model: {req.model}. Valid: {list(BEDROCK_MODELS.keys())}",
            status_code=400,
        )

    if not _has_bearer_token():
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse(
            "AWS_BEARER_TOKEN_BEDROCK not configured",
            status_code=500,
        )

    # Build Anthropic Messages API body
    if PROMPT_CACHE and req.system_prompt:
        system_field = [{
            "type": "text",
            "text": req.system_prompt,
            "cache_control": {"type": "ephemeral"},
        }]
    else:
        system_field = req.system_prompt

    body = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 2048,
        "system": system_field,
        "messages": req.messages,
    }

    def generate():
        try:
            for chunk in bedrock_invoke_stream(model_id, body):
                yield chunk
        except Exception as e:
            yield f"\n[Error: {type(e).__name__}: {str(e)[:200]}]"

    return StreamingResponse(generate(), media_type="text/plain; charset=utf-8")


# ── Hallucination check endpoint (called by the Next.js frontend) ──

class CheckRequest(BaseModel):
    response: str
    messages: list[dict] | None = None
    query: str | None = None  # original user query (for re-generation on FAIL)


class ClaimOut(BaseModel):
    claim: str
    status: str
    evidence: str


class CheckResponse(BaseModel):
    verdict: str
    claims: list[ClaimOut]
    summary: str
    suggested_fix: str
    corrected_answer: str | None = None  # populated if verdict=FAIL


@app.post("/api/check", response_model=CheckResponse)
def hallucination_check_endpoint(req: CheckRequest):
    """Verify a chatbot response against the knowledge base.
    If FAIL, returns a corrected_answer grounded in the wiki."""
    from src.hallucination_check import check_hallucination
    from src.config import HALLUCINATION_MODEL
    from src.retriever import get_knowledge
    from src.bedrock_client import bedrock_invoke

    result = check_hallucination(
        response=req.response,
        conversation_context=req.messages,
        provider="bedrock",
        model=HALLUCINATION_MODEL,
    )

    corrected = None
    if result.verdict.value == "FAIL":
        # Try suggested_fix first
        if result.suggested_fix and len(result.suggested_fix) > 20:
            corrected = result.suggested_fix
        elif req.query:
            # Re-generate with strict grounding
            knowledge = get_knowledge(req.query)
            body = {
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 1024,
                "system": (
                    "Bạn là trợ lý tài chính MSB. Trả lời CHỈ dựa trên thông tin dưới đây. "
                    "Nếu không tìm thấy thông tin, nói rõ rằng bạn không có dữ liệu.\n\n"
                    f"--- KIẾN THỨC ---\n{knowledge}\n--- HẾT ---"
                ),
                "messages": [{"role": "user", "content": req.query}],
            }
            try:
                resp = bedrock_invoke(HAIKU_ARN, body)
                corrected = resp["content"][0]["text"]
            except Exception:
                pass

    return CheckResponse(
        verdict=result.verdict.value,
        claims=[ClaimOut(claim=c.claim, status=c.status, evidence=c.evidence) for c in result.claims],
        summary=result.summary,
        suggested_fix=result.suggested_fix,
        corrected_answer=corrected,
    )


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser(description="MSB Knowledge Retriever API")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", type=str, default="127.0.0.1")
    args = parser.parse_args()

    print(f"🚀 Retriever API starting on http://{args.host}:{args.port}")
    print(f"   KNOWLEDGE_MODE = {KNOWLEDGE_MODE}")
    uvicorn.run(app, host=args.host, port=args.port)
