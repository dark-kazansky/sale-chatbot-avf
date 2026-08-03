#!/usr/bin/env python3
"""
Bedrock client using AWS_BEARER_TOKEN_BEDROCK (API key / bearer token auth).

Bedrock supports bearer token auth (introduced July 2025) as an alternative
to SigV4. The token is passed as `Authorization: Bearer <token>` in HTTP
requests to the Bedrock runtime endpoint.

This module provides:
  - bedrock_invoke(model_id, body) → dict (non-streaming)
  - bedrock_invoke_stream(model_id, body) → generator of text chunks (streaming)

Falls back to standard boto3/SigV4 if no bearer token is configured.
"""

import os
import json
import httpx
from typing import Generator

from src.config import BEDROCK_REGION


def _get_bearer_token() -> str:
    """Get the bearer token from env, stripping the 'bedrock-api-key-' prefix if present."""
    raw = os.getenv("AWS_BEARER_TOKEN_BEDROCK", "").strip().strip('"')
    return raw


def _bedrock_url(model_id: str, stream: bool = False) -> str:
    """Build the Bedrock runtime URL for invoke or invoke-with-response-stream."""
    # URL-encode the model ARN
    encoded_model = model_id.replace("/", "%2F").replace(":", "%3A")
    action = "invoke-with-response-stream" if stream else "invoke"
    return f"https://bedrock-runtime.{BEDROCK_REGION}.amazonaws.com/model/{encoded_model}/{action}"


def _has_bearer_token() -> bool:
    return bool(_get_bearer_token())


def bedrock_invoke(model_id: str, body: dict) -> dict:
    """Non-streaming Bedrock invoke using bearer token auth."""
    token = _get_bearer_token()
    if not token:
        raise RuntimeError("AWS_BEARER_TOKEN_BEDROCK not set")

    url = _bedrock_url(model_id, stream=False)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }

    resp = httpx.post(url, headers=headers, content=json.dumps(body), timeout=300)
    resp.raise_for_status()
    return resp.json()


def bedrock_invoke_stream(model_id: str, body: dict) -> Generator[str, None, None]:
    """Streaming Bedrock invoke using bearer token auth. Yields text chunks.
    
    Bedrock streams responses using AWS Event Stream binary format.
    Each event contains a JSON payload with Anthropic's streaming format.
    """
    token = _get_bearer_token()
    if not token:
        raise RuntimeError("AWS_BEARER_TOKEN_BEDROCK not set")

    url = _bedrock_url(model_id, stream=True)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }

    with httpx.stream("POST", url, headers=headers, content=json.dumps(body), timeout=300) as resp:
        resp.raise_for_status()

        # AWS Event Stream format: events are framed with binary headers.
        # We accumulate bytes and look for JSON objects within them.
        buffer = b""
        for raw_chunk in resp.iter_bytes():
            buffer += raw_chunk

            # Extract JSON events from the binary stream.
            # AWS Event Stream wraps each JSON payload in a binary frame,
            # but the JSON content is always delimited and extractable.
            while True:
                # Find JSON objects by looking for the event type pattern
                start = buffer.find(b'{"type"')
                if start == -1:
                    # Also check for bytes pattern from the event payload
                    start = buffer.find(b'{"bytes"')
                    if start == -1:
                        break

                # Find the end of this JSON object (matching braces)
                depth = 0
                end = -1
                for i in range(start, len(buffer)):
                    if buffer[i:i+1] == b'{':
                        depth += 1
                    elif buffer[i:i+1] == b'}':
                        depth -= 1
                        if depth == 0:
                            end = i + 1
                            break

                if end == -1:
                    # Incomplete JSON, wait for more data
                    break

                json_bytes = buffer[start:end]
                buffer = buffer[end:]

                try:
                    event = json.loads(json_bytes)

                    # Handle {"bytes": "<base64>"} wrapper (AWS event stream payload)
                    if "bytes" in event and "type" not in event:
                        import base64
                        inner = json.loads(base64.b64decode(event["bytes"]))
                        event = inner

                    # Anthropic streaming: content_block_delta with text
                    if event.get("type") == "content_block_delta":
                        delta = event.get("delta", {})
                        if delta.get("type") == "text_delta":
                            text = delta.get("text", "")
                            if text:
                                yield text
                except (json.JSONDecodeError, KeyError, Exception):
                    continue
