"""Live I/O handlers for glsim.

Provides real web and LLM handlers that replace mocks when running
contracts in simulator mode.
"""

from __future__ import annotations

import importlib.util
import os
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit


def _normalize_local_runtime_url(url: str) -> str:
    """Map Docker's host alias to loopback for local, non-container glsim runs."""
    parts = urlsplit(url)
    if parts.hostname != "host.docker.internal":
        return url

    host = "127.0.0.1"
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _sanitize_json_str(answer: str) -> str:
    """Clean up a JSON-mode model answer as GenVM's LLM providers do.

    Trims it, strips a Markdown code fence and closes JSON cut off mid-way.
    """
    answer = answer.strip()
    for fence in ("```json", "```"):
        if answer.startswith(fence):
            answer = answer[len(fence) :]
            break
    return _complete_json(answer.removesuffix("```").strip())


def _trailing_unicode_escape(s: str) -> int | None:
    tail = s[-6:]
    if len(tail) == 6 and tail[:2] == "\\u":
        try:
            return int(tail[2:], 16)
        except ValueError:
            return None
    return None


def _complete_json(partial: str) -> str:
    """Close a truncated JSON text: a port of GenVM's ``complete_json``."""
    result = partial.rstrip()
    # Each frame is (closing char, whether the current object member has its colon)
    stack: list[list[Any]] = []
    in_string = False
    escape_next = False

    for ch in partial:
        if escape_next:
            escape_next = False
            continue
        if ch == "\\" and in_string:
            escape_next = True
        elif ch == '"':
            in_string = not in_string
        elif in_string:
            continue
        elif ch == "{":
            stack.append(["}", False])
        elif ch == "[":
            stack.append(["]", False])
        elif ch in "}]":
            if stack:
                stack.pop()
        elif ch == ":":
            if stack:
                stack[-1][1] = True
        elif ch == "," and stack and stack[-1][0] == "}":
            stack[-1][1] = False

    if in_string:
        if escape_next:
            result = result[:-1]
        # Drop an escape cut inside its \uXXXX digits
        hex_count = 0
        had_u = False
        for ch in reversed(result[-4:]):
            if ch in "0123456789abcdefABCDEF":
                hex_count += 1
                continue
            had_u = ch in "uU"
            break
        if had_u:
            rest = result[: len(result) - hex_count - 1]
            slashes = len(rest) - len(rest.rstrip("\\"))
            if slashes % 2 == 1:
                result = result[: len(result) - 2 - hex_count]
        # A surrogate pair cut in half leaves a lone surrogate, which JSON rejects
        while (cp := _trailing_unicode_escape(result)) is not None:
            high = _trailing_unicode_escape(result[:-6])
            paired = (
                0xDC00 <= cp < 0xE000 and high is not None and 0xD800 <= high < 0xDC00
            )
            if paired or not 0xD800 <= cp < 0xE000:
                break
            result = result[:-6]
        result += '"'

    result = result.rstrip()
    if result.endswith("{"):
        pass
    elif result.endswith(":"):
        result += "null"
    elif result.endswith(("-", ".", "+")) or (
        result.endswith(("e", "E")) and len(result) > 1 and result[-2].isdigit()
    ):
        result += "0"
    elif result.endswith(","):
        result = result[:-1]
    elif stack and stack[-1] == ["}", False]:
        result += ":null"
    else:
        for const in ("true", "false", "null"):
            for i in range(1, len(const)):
                if result.endswith(const[: len(const) - i]):
                    result += const[len(const) - i :]
                    break
            if result.endswith(const):
                break

    for closing, _ in reversed(stack):
        result += closing
    return result or "{}"


def create_web_handler(use_browser: bool = True) -> Callable:
    """Create a handler that makes real HTTP/browser requests.

    Args:
        use_browser: If True, use Playwright for browser-rendered pages.
                     Falls back to httpx if Playwright is not installed.

    Returns:
        A callable that takes web_data dict and returns wasi-format response.
    """
    # Lazy-init state shared across calls
    state: dict[str, Any] = {"browser": None, "context": None, "httpx_client": None}

    _has_playwright = use_browser and importlib.util.find_spec("playwright") is not None

    def _get_httpx():
        if state["httpx_client"] is None:
            import httpx

            state["httpx_client"] = httpx.Client(timeout=30, follow_redirects=True)
        return state["httpx_client"]

    def _get_browser():
        if state["browser"] is None:
            # Optional dependency, checked by _has_playwright
            from playwright.sync_api import (  # pyright: ignore[reportMissingImports]
                sync_playwright,
            )

            pw = sync_playwright().start()
            state["_pw"] = pw
            state["browser"] = pw.chromium.launch(headless=True)
            state["context"] = state["browser"].new_context()
        return state["context"]

    def _browser_fetch(url: str) -> dict:
        url = _normalize_local_runtime_url(url)
        ctx = _get_browser()
        page = ctx.new_page()
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            status = resp.status if resp else 200
            body = page.inner_text("body")
            return {
                "status": status,
                "headers": {},
                "body": body.encode("utf-8"),
            }
        finally:
            page.close()

    def _httpx_fetch(url: str, method: str, headers: dict, body: bytes | None) -> dict:
        url = _normalize_local_runtime_url(url)
        client = _get_httpx()
        resp = client.request(method, url, headers=headers, content=body)
        return {
            "status": resp.status_code,
            "headers": dict(resp.headers),
            "body": resp.content,
        }

    def handler(data: Any) -> dict:
        url = data.get("url", "")
        method = data.get("method", "GET")
        headers = data.get("headers", {})
        req_body = data.get("body")
        if isinstance(req_body, str):
            req_body = req_body.encode("utf-8")

        try:
            if use_browser and _has_playwright and method.upper() == "GET":
                resp = _browser_fetch(url)
            else:
                resp = _httpx_fetch(url, method, headers, req_body)

            return {"ok": {"response": resp}}
        except Exception as exc:
            # Return error as a failed HTTP response rather than crashing
            return {
                "ok": {
                    "response": {
                        "status": 502,
                        "headers": {},
                        "body": f"live_io web error: {exc}".encode(),
                    }
                }
            }

    return handler


def create_llm_handler(provider_config: str | None = None) -> Callable:
    """Create a handler that calls real LLM APIs.

    Args:
        provider_config: Format "provider:model", e.g. "openai:gpt-4o".
                         Defaults to "openai:gpt-4o-mini".

    Returns:
        A callable that takes prompt_data dict and returns wasi-format response.
    """
    config = provider_config or "openai:gpt-4o-mini"
    parts = config.split(":", 1)
    provider = parts[0]
    model = parts[1] if len(parts) > 1 else "gpt-4o-mini"

    # Lazy-init httpx client
    state: dict[str, Any] = {"client": None}

    def _get_client():
        if state["client"] is None:
            import httpx

            state["client"] = httpx.Client(timeout=120)
        return state["client"]

    def _call_openai(prompt: str, response_format: str | None = None) -> str:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY not set")

        client = _get_client()
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
        }
        if response_format == "json":
            payload["response_format"] = {"type": "json_object"}

        resp = client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"]

    def _call_anthropic(prompt: str, response_format: str | None = None) -> str:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY not set")

        client = _get_client()
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": 4096,
            "messages": [{"role": "user", "content": prompt}],
        }

        resp = client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        return data["content"][0]["text"]

    callers = {
        "openai": _call_openai,
        "anthropic": _call_anthropic,
    }

    def handler(data: Any) -> dict:
        prompt = data.get("prompt", "")
        response_format = data.get("response_format")

        caller = callers.get(provider)
        if caller is None:
            return {"ok": f"Unsupported LLM provider: {provider}"}

        try:
            result = caller(prompt, response_format)
            if response_format == "json":
                result = _sanitize_json_str(result)
            return {"ok": result}
        except Exception as exc:
            return {"ok": f"live_io LLM error: {exc}"}

    return handler
