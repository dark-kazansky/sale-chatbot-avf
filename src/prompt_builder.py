#!/usr/bin/env python3
"""
Prompt Builder.
Loads SKILL.md and injects product + organization knowledge into the
{{PRODUCT_CATALOG}} and {{ORGANIZATION_KNOWLEDGE}} placeholders.
The product knowledge slice is chosen by the retriever according to
KNOWLEDGE_MODE in .env (in_context / category / rag).
Organization knowledge is always injected in full (it's small, ~32KB).

Usage:
    from src.prompt_builder import build_prompt
    system_prompt = build_prompt()                 # no query (e.g. welcome)
    system_prompt = build_prompt(query=user_text)  # query-aware (category/rag)
"""

import functools
from pathlib import Path

from src.retriever import get_knowledge

PROJECT_ROOT = Path(__file__).resolve().parent.parent

SKILL_PATH = PROJECT_ROOT / "skills" / "acknowledge_validation_sale" / "SKILL.md"
COMPILED_PATH = PROJECT_ROOT / "documents" / "wiki" / "msb-products-compiled.md"
ORG_PATH = PROJECT_ROOT / "documents" / "wiki" / "msb-organization-compiled.md"


@functools.lru_cache(maxsize=4)
def load_file(path: Path) -> str:
    """Load a text file with UTF-8 fallback (cached)."""
    if not path.exists():
        print(f"⚠️  File not found: {path}")
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def build_prompt(skill_path: Path = SKILL_PATH, query: str | None = None) -> str:
    """
    Build the final system prompt:
    1. Load SKILL.md (contains {{PRODUCT_CATALOG}} and {{ORGANIZATION_KNOWLEDGE}} placeholders)
    2. Ask the retriever for the relevant product knowledge slice
    3. Load the organization wiki (always full — it's small)
    4. Replace placeholders
    5. Return complete prompt ready for LLM
    """
    skill = load_file(skill_path)
    product_knowledge = get_knowledge(query)
    org_knowledge = load_file(ORG_PATH)

    prompt = skill
    if "{{PRODUCT_CATALOG}}" in prompt:
        prompt = prompt.replace("{{PRODUCT_CATALOG}}", product_knowledge)
    else:
        prompt += f"\n\n---\n\n[DỮ LIỆU SẢN PHẨM]\n{product_knowledge}\n"

    if "{{ORGANIZATION_KNOWLEDGE}}" in prompt:
        prompt = prompt.replace("{{ORGANIZATION_KNOWLEDGE}}", org_knowledge)

    return prompt


if __name__ == "__main__":
    prompt = build_prompt()
    print(f"✅ Prompt built successfully")
    print(f"   Skill:     {SKILL_PATH.name} ({SKILL_PATH.stat().st_size // 1024}KB)")
    if COMPILED_PATH.exists():
        print(f"   Products:  {COMPILED_PATH.name} ({COMPILED_PATH.stat().st_size // 1024}KB)")
    if ORG_PATH.exists():
        print(f"   Org:       {ORG_PATH.name} ({ORG_PATH.stat().st_size // 1024}KB)")
    print(f"   Total:     {len(prompt) // 1000}k chars (~{len(prompt) // 4} tokens est.)")
    print(f"\n--- First 500 chars ---")
    print(prompt[:500])
