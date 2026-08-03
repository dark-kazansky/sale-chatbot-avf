#!/usr/bin/env python3
"""
MSB Sales Chatbot CLI (Streaming, Multi-Model).

Backends:
  • Bedrock Claude (Opus / Sonnet / Haiku) — supports prompt caching (PROMPT_CACHE)
  • OpenRouter (Qwen / Gemma)

Knowledge injection is controlled by KNOWLEDGE_MODE in .env:
  in_context → whole wiki every turn
  category   → an LLM routes each query to only the relevant wiki sections
  rag        → (reserved; falls back to in_context)

Run from project root: python -m src.chatbot
"""

import sys
import os
import httpx

# Force UTF-8 for terminal I/O (fixes Vietnamese input on macOS)
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
sys.stdin.reconfigure(encoding="utf-8", errors="surrogateescape")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from src.config import (
    OPENROUTER_MODEL_1, OPENROUTER_MODEL_2,
    OPUS_ARN, SONNET_ARN, HAIKU_ARN,
    KNOWLEDGE_MODE, PROMPT_CACHE,
    HALLUCINATION_CHECK, HALLUCINATION_MODEL,
)
from src.prompt_builder import build_prompt
from src.llm_clients import openrouter_stream, bedrock_stream, sanitize_text

# choice → (label, backend, model_id)
MODELS = {
    "1": ("Claude Haiku", "bedrock", HAIKU_ARN),
    "2": ("Claude Sonnet", "bedrock", SONNET_ARN),
    "3": ("Claude Opus", "bedrock", OPUS_ARN),
    "4": ("Qwen 3.5", "openrouter", OPENROUTER_MODEL_1),
    "5": ("Gemma 4", "openrouter", OPENROUTER_MODEL_2),
}


def select_model() -> str:
    """Display model selection menu."""
    print("\nSelect model:")
    print("  [1] Claude Haiku")
    print("  [2] Claude Sonnet")
    print("  [3] Claude Opus")
    print("  [4] Qwen 3.5 (OpenRouter)")
    print("  [5] Gemma 4 (OpenRouter)")
    while True:
        choice = input("\nSelect (1-5): ").strip()
        if choice in MODELS:
            return choice
        print("Select a number from 1 to 5.")


def stream_reply(messages: list[dict], model_choice: str) -> str:
    """Route to the chosen backend and stream the response."""
    label, backend, model_id = MODELS[model_choice]
    sys.stdout.write(f"\n🤖 [{label}]: ")
    sys.stdout.flush()

    if backend == "bedrock":
        reply = bedrock_stream(messages, model_id, use_cache=PROMPT_CACHE)
    else:
        reply = openrouter_stream(messages, model_id)

    print()
    return reply


def _run_hallucination_check(response: str, messages: list[dict], model_choice: str) -> str | None:
    """Run hallucination check. If FAIL, return corrected answer. If PASS/WARNING, return None."""
    from src.hallucination_check import check_hallucination
    from src.retriever import get_knowledge

    try:
        result = check_hallucination(
            response=response,
            conversation_context=messages[-6:],
            provider="bedrock",
            model=HALLUCINATION_MODEL,
        )

        icon = {"PASS": "✅", "WARNING": "⚠️", "FAIL": "❌"}[result.verdict.value]

        if result.verdict.value == "PASS":
            print(f"   {icon} Verified: grounded in knowledge base.")
            return None

        if result.verdict.value == "WARNING":
            print(f"   {icon} Minor: {result.summary}")
            return None

        # FAIL — need to correct
        print(f"   {icon} Hallucination detected — correcting...")
        if result.claims:
            for c in result.claims:
                if c.status in ("FABRICATED", "CONTRADICTED"):
                    print(f"      ❌ {c.claim}")

        # Use suggested_fix if available
        if result.suggested_fix and len(result.suggested_fix) > 20:
            return result.suggested_fix

        # Otherwise re-generate with strict grounding
        print(f"   🔄 Re-generating with strict grounding...")
        user_query = None
        for m in reversed(messages):
            if m["role"] == "user":
                user_query = m["content"]
                break

        if not user_query:
            return None

        knowledge = get_knowledge(user_query)
        correction_messages = [
            {"role": "system", "content": (
                "Bạn là trợ lý tài chính MSB. Trả lời CHỈ dựa trên thông tin dưới đây. "
                "Nếu không tìm thấy thông tin, nói rõ rằng bạn không có dữ liệu.\n\n"
                f"--- KIẾN THỨC ---\n{knowledge}\n--- HẾT ---"
            )},
            {"role": "user", "content": user_query},
        ]

        label, backend, model_id = MODELS[model_choice]
        sys.stdout.write(f"\n🤖 [{label}] (corrected): ")
        sys.stdout.flush()

        if backend == "bedrock":
            corrected = bedrock_stream(correction_messages, model_id, use_cache=False)
        else:
            corrected = openrouter_stream(correction_messages, model_id)
        print()
        return corrected

    except Exception as e:
        print(f"   ⚠️ Hallucination check error: {type(e).__name__}: {str(e)[:80]}")
        return None


def main():
    print("=" * 60)
    print("  MSB Sales Chatbot - Acknowledge & Validate")
    print("  Streaming | Multi-Model | Bedrock + OpenRouter")
    print(f"  Knowledge: {KNOWLEDGE_MODE}   Prompt cache: {'on' if PROMPT_CACHE else 'off'}")
    print("  Type 'quit' or 'exit' to end")
    print("=" * 60)

    model_choice = select_model()
    label = MODELS[model_choice][0]
    print(f"\n  → Model: {label}")
    print("-" * 60)

    # Initial system prompt (no specific query yet → overview in smart modes)
    system_prompt = build_prompt(query=None)
    messages = [{"role": "system", "content": system_prompt}]

    # Generate dynamic welcome message
    welcome_messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                "Hãy chào đón khách hàng bằng một câu ngắn gọn, thân thiện, "
                "giới thiệu bạn là trợ lý tài chính MSB và hỏi khách hàng hôm nay "
                "cần hỗ trợ về các sản phẩm của MSB. Mỗi lần chào khác nhau "
                "một chút cho tự nhiên."
            ),
        },
    ]

    welcome = stream_reply(welcome_messages, model_choice)
    messages.append({"role": "assistant", "content": sanitize_text(welcome)})

    # Chat loop
    while True:
        try:
            user_input = input("\n🧑 Khách hàng: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\n\nKết thúc hội thoại. Tạm biệt!")
            break

        if not user_input:
            continue
        if user_input.lower() in ("quit", "exit", "q"):
            print("\nKết thúc hội thoại. Tạm biệt!")
            break

        # In smart modes, refresh the injected knowledge for THIS query.
        if KNOWLEDGE_MODE != "in_context":
            messages[0] = {"role": "system", "content": build_prompt(query=user_input)}

        messages.append({"role": "user", "content": user_input})

        try:
            reply = stream_reply(messages, model_choice)
            messages.append({"role": "assistant", "content": sanitize_text(reply)})

            # Auto-verify response against knowledge base
            if HALLUCINATION_CHECK and reply.strip():
                corrected = _run_hallucination_check(reply, messages, model_choice)
                if corrected:
                    # Replace the hallucinated answer with the corrected one
                    messages[-1] = {"role": "assistant", "content": sanitize_text(corrected)}

        except httpx.HTTPStatusError as e:
            print(f"\n❌ API Error: {e.response.status_code} - {e.response.text}")
        except Exception as e:
            print(f"\n❌ Error: {e}")


if __name__ == "__main__":
    main()
