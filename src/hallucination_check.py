#!/usr/bin/env python3
"""
Hallucination Check Module for MSB Sales Chatbot.

Verifies that chatbot responses are grounded in the knowledge base.
Uses an LLM as a judge to cross-reference claims against source documents.

Usage:
    from src.hallucination_check import check_hallucination, HallucinationVerdict

    result = check_hallucination(
        response="Phí thường niên thẻ World Elite là 15.000.000 VNĐ/năm",
        knowledge_base="...",
    )
    print(result.verdict)  # PASS / WARNING / FAIL
"""

import json
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

import httpx

from src.config import (
    AZURE_API_KEY,
    AZURE_API_VERSION,
    AZURE_ENDPOINT,
    AZURE_MODEL,
    DOCUMENTS_DIR,
    OPENROUTER_API_KEY,
    OPENROUTER_URL,
    PROJECT_ROOT,
)
from src.llm_clients import safe_json_bytes, sanitize_text


# ── Paths ──
SKILL_PATH = PROJECT_ROOT / "skills" / "hallucination_check" / "SKILL.md"
COMPILED_KNOWLEDGE_PATH = DOCUMENTS_DIR / "wiki" / "msb-products-compiled.md"


class Verdict(str, Enum):
    PASS = "PASS"
    WARNING = "WARNING"
    FAIL = "FAIL"


@dataclass
class ClaimResult:
    """Result for a single extracted claim."""
    claim: str
    status: str  # SUPPORTED, FABRICATED, CONTRADICTED, PARTIALLY_CORRECT, UNVERIFIABLE
    evidence: str


@dataclass
class HallucinationResult:
    """Full hallucination check result."""
    verdict: Verdict
    claims: list[ClaimResult] = field(default_factory=list)
    summary: str = ""
    suggested_fix: str = ""
    raw_output: str = ""


def _load_skill() -> str:
    """Load the hallucination check skill prompt."""
    if not SKILL_PATH.exists():
        raise FileNotFoundError(f"Hallucination check skill not found: {SKILL_PATH}")
    return SKILL_PATH.read_text(encoding="utf-8", errors="replace")


def _load_knowledge(knowledge_path: Path | None = None) -> str:
    """Load compiled knowledge base."""
    path = knowledge_path or COMPILED_KNOWLEDGE_PATH
    if not path.exists():
        raise FileNotFoundError(f"Knowledge base not found: {path}")
    return path.read_text(encoding="utf-8", errors="replace")


def _build_verification_messages(
    response_to_check: str,
    knowledge_base: str,
    conversation_context: list[dict] | None = None,
) -> list[dict]:
    """Build the messages payload for the verification LLM call."""
    skill_prompt = _load_skill()

    system_content = (
        f"{skill_prompt}\n\n"
        "---\n\n"
        "## KNOWLEDGE BASE (authoritative source of truth)\n\n"
        f"{knowledge_base}\n"
    )

    user_content = "## RESPONSE TO VERIFY\n\n"

    if conversation_context:
        user_content += "### Conversation Context:\n"
        for msg in conversation_context[-6:]:  # Last 6 messages max for context
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            if role == "system":
                continue
            label = "Khách hàng" if role == "user" else "Chatbot"
            user_content += f"**{label}:** {content}\n\n"
        user_content += "---\n\n"

    user_content += (
        "### Response being checked:\n"
        f"{response_to_check}\n\n"
        "---\n\n"
        "Perform the hallucination check following the process in your instructions. "
        "Return your analysis in the following JSON format:\n\n"
        "```json\n"
        "{\n"
        '  "verdict": "PASS" | "WARNING" | "FAIL",\n'
        '  "claims": [\n'
        "    {\n"
        '      "claim": "the factual claim extracted",\n'
        '      "status": "SUPPORTED" | "FABRICATED" | "CONTRADICTED" | "PARTIALLY_CORRECT" | "UNVERIFIABLE",\n'
        '      "evidence": "brief explanation or source reference"\n'
        "    }\n"
        "  ],\n"
        '  "summary": "1-2 sentence summary",\n'
        '  "suggested_fix": "corrected response if verdict is FAIL, empty string otherwise"\n'
        "}\n"
        "```\n\n"
        "Return ONLY the JSON block, no other text."
    )

    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    ]


def _call_azure(messages: list[dict], max_tokens: int = 2048, temperature: float = 0.1) -> str:
    """Non-streaming call to Azure OpenAI for verification."""
    url = (
        f"{AZURE_ENDPOINT}/openai/deployments/{AZURE_MODEL}"
        f"/chat/completions?api-version={AZURE_API_VERSION}"
    )
    headers = {"Content-Type": "application/json", "api-key": AZURE_API_KEY}
    payload = {
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }

    response = httpx.post(url, headers=headers, content=safe_json_bytes(payload), timeout=90)
    response.raise_for_status()
    data = response.json()
    return data["choices"][0]["message"]["content"]


def _call_openrouter(
    messages: list[dict],
    model: str = "openai/gpt-4o",
    max_tokens: int = 2048,
    temperature: float = 0.1,
) -> str:
    """Non-streaming call to OpenRouter for verification."""
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "HTTP-Referer": "https://msb-chatbot.local",
        "X-OpenRouter-Title": "MSB Hallucination Check",
    }
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }

    response = httpx.post(OPENROUTER_URL, headers=headers, content=safe_json_bytes(payload), timeout=90)
    response.raise_for_status()
    data = response.json()
    return data["choices"][0]["message"]["content"]


def _call_bedrock(messages: list[dict], model_name: str = "haiku", max_tokens: int = 2048) -> str:
    """Non-streaming call to Bedrock via bearer token for verification."""
    from src.bedrock_client import bedrock_invoke
    from src.config import HAIKU_ARN, SONNET_ARN, OPUS_ARN

    model_map = {"haiku": HAIKU_ARN, "sonnet": SONNET_ARN, "opus": OPUS_ARN}
    model_id = model_map.get(model_name, HAIKU_ARN)

    # Split system/user messages for Anthropic format
    system_parts = []
    convo = []
    for m in messages:
        if m["role"] == "system":
            system_parts.append(m["content"])
        else:
            convo.append({"role": m["role"], "content": m["content"]})

    body = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": max_tokens,
        "messages": convo,
    }
    if system_parts:
        body["system"] = "\n\n".join(system_parts)

    result = bedrock_invoke(model_id, body)
    return result["content"][0]["text"]


def _parse_result(raw_output: str) -> HallucinationResult:
    """Parse the LLM JSON response into a structured result."""
    # Extract JSON from potential markdown code block
    text = raw_output.strip()
    if text.startswith("```"):
        # Remove ```json and trailing ```
        lines = text.split("\n")
        lines = [l for l in lines if not l.strip().startswith("```")]
        text = "\n".join(lines)

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Fallback: try to find JSON in the output
        start = text.find("{")
        end = text.rfind("}") + 1
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start:end])
            except json.JSONDecodeError:
                return HallucinationResult(
                    verdict=Verdict.WARNING,
                    summary="Could not parse verification output. Manual review recommended.",
                    raw_output=raw_output,
                )
        else:
            return HallucinationResult(
                verdict=Verdict.WARNING,
                summary="Could not parse verification output. Manual review recommended.",
                raw_output=raw_output,
            )

    # Map verdict string
    verdict_str = data.get("verdict", "WARNING").upper()
    try:
        verdict = Verdict(verdict_str)
    except ValueError:
        verdict = Verdict.WARNING

    # Parse claims
    claims = []
    for c in data.get("claims", []):
        claims.append(ClaimResult(
            claim=c.get("claim", ""),
            status=c.get("status", "UNVERIFIABLE"),
            evidence=c.get("evidence", ""),
        ))

    return HallucinationResult(
        verdict=verdict,
        claims=claims,
        summary=data.get("summary", ""),
        suggested_fix=data.get("suggested_fix", ""),
        raw_output=raw_output,
    )


def check_hallucination(
    response: str,
    knowledge_base: str | None = None,
    knowledge_path: Path | None = None,
    conversation_context: list[dict] | None = None,
    provider: str = "azure",
    model: str | None = None,
) -> HallucinationResult:
    """
    Check a chatbot response for hallucinations against the knowledge base.

    Args:
        response: The chatbot response text to verify.
        knowledge_base: Direct knowledge base text. If None, loads from compiled file.
        knowledge_path: Path to knowledge base file. Used if knowledge_base is None.
        conversation_context: Optional conversation history for context.
        provider: "azure" or "openrouter".
        model: Model override for openrouter (default: openai/gpt-4o).

    Returns:
        HallucinationResult with verdict, claims analysis, and suggested fix.
    """
    # Load knowledge
    if knowledge_base is None:
        knowledge_base = _load_knowledge(knowledge_path)

    # Truncate knowledge if too large (keep first 80k chars ~20k tokens)
    max_kb_chars = 80_000
    if len(knowledge_base) > max_kb_chars:
        knowledge_base = knowledge_base[:max_kb_chars] + "\n\n[... truncated for token limit ...]"

    # Build messages
    messages = _build_verification_messages(response, knowledge_base, conversation_context)

    # Call LLM
    if provider == "azure":
        raw_output = _call_azure(messages)
    elif provider == "bedrock":
        raw_output = _call_bedrock(messages, model_name=model or "haiku")
    else:
        raw_output = _call_openrouter(messages, model=model or "openai/gpt-4o")

    # Parse and return
    return _parse_result(raw_output)


def format_result(result: HallucinationResult) -> str:
    """Format a HallucinationResult as a readable string (for CLI/logging)."""
    icon = {"PASS": "✅", "WARNING": "⚠️", "FAIL": "❌"}[result.verdict.value]
    lines = [
        f"\n{'='*50}",
        f"  HALLUCINATION CHECK: {icon} {result.verdict.value}",
        f"{'='*50}",
    ]

    if result.claims:
        lines.append(f"\n  Claims analyzed: {len(result.claims)}")
        lines.append(f"  {'─'*46}")
        for i, c in enumerate(result.claims, 1):
            status_icon = {
                "SUPPORTED": "✅",
                "FABRICATED": "❌",
                "CONTRADICTED": "❌",
                "PARTIALLY_CORRECT": "⚠️",
                "UNVERIFIABLE": "❓",
            }.get(c.status, "❓")
            lines.append(f"  {i}. {status_icon} [{c.status}]")
            lines.append(f"     Claim: {c.claim}")
            lines.append(f"     Evidence: {c.evidence}")
            lines.append("")

    if result.summary:
        lines.append(f"  Summary: {result.summary}")

    if result.suggested_fix:
        lines.append(f"\n  Suggested fix:")
        lines.append(f"  {result.suggested_fix}")

    lines.append(f"{'='*50}\n")
    return "\n".join(lines)


# ── CLI entry point ──
if __name__ == "__main__":
    """Quick test: verify a sample response from command line."""
    import argparse

    parser = argparse.ArgumentParser(description="MSB Chatbot Hallucination Check")
    parser.add_argument("--response", "-r", type=str, help="Response text to verify")
    parser.add_argument("--file", "-f", type=str, help="File containing response to verify")
    parser.add_argument("--provider", "-p", default="bedrock", choices=["azure", "openrouter", "bedrock"])
    parser.add_argument("--model", "-m", type=str, default=None, help="Model for openrouter")
    args = parser.parse_args()

    if args.file:
        response_text = Path(args.file).read_text(encoding="utf-8")
    elif args.response:
        response_text = args.response
    else:
        # Interactive: read from stdin
        print("Paste the chatbot response to verify (Ctrl+D to finish):")
        response_text = sys.stdin.read().strip()

    if not response_text:
        print("No response text provided.")
        sys.exit(1)

    print(f"\nVerifying with {args.provider}...")
    result = check_hallucination(
        response=response_text,
        provider=args.provider,
        model=args.model,
    )
    print(format_result(result))
