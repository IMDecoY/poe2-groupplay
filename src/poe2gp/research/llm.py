"""LLM backends: local Qwen (OpenAI-compatible), headless Claude Code, Hermes CLI."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from poe2gp.research import usage_guard
from poe2gp.research.errors import BackendUnavailable, ExtractionError, LlmError

__all__ = [
    "BackendUnavailable",
    "ClaudeCodeRunner",
    "ExtractionError",
    "HermesRunner",
    "LlmError",
    "QwenLlm",
    "extract_json",
]

logger = logging.getLogger(__name__)

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*\n?(.*?)```", re.DOTALL)
_DECODER = json.JSONDecoder()

QWEN_TIMEOUT = 300.0
MAX_RETRY_TOKENS = 16_000  # cap for the retry after reasoning ate the whole answer budget
# llama.cpp Qwen4 chat template: reasoning_effort in {xhigh, high, low, off} (checked via /props
# and a live call 2026-12-08). "low" keeps JSON extraction fast; the answer lands in `content`
# and the thinking in `reasoning_content`, so it never pollutes the JSON.
QWEN_TEMPLATE_KWARGS = {"reasoning_effort": "low"}

ClaudeRun = Callable[..., "subprocess.CompletedProcess[str]"]

CLAUDE_TOOLS = "WebSearch,WebFetch"
HERMES_REASONING = "low"
HERMES_MAX_TURNS = 14


def extract_json(text: str) -> Any:
    """Leniently find the first JSON object/array in `text`.

    Strips <think> blocks and code fences, then tries each `{`/`[` position until a
    balanced, valid JSON value decodes. Raises ExtractionError if none is found.
    """
    cleaned = _THINK_RE.sub("", text)
    if "</think>" in cleaned.lower():  # opening tag cut off
        cleaned = re.split(r"</think>", cleaned, flags=re.IGNORECASE)[-1]
    candidates = [cleaned]
    candidates.extend(m.group(1) for m in _FENCE_RE.finditer(cleaned))
    for candidate in candidates:
        found = _first_json(candidate)
        if found is not None:
            return found[0]
    raise ExtractionError(f"no JSON found in model output (began: {text.strip()[:120]!r})")


def _first_json(text: str) -> tuple[Any] | None:
    for index, char in enumerate(text):
        if char not in "{[":
            continue
        try:
            value, _ = _DECODER.raw_decode(text, index)
        except ValueError:
            continue
        return (value,)
    return None


class QwenLlm:
    """OpenAI-compatible chat client for the local llama.cpp Qwen server."""

    def __init__(self, client: httpx.Client, base_url: str, model: str) -> None:
        self._client = client
        self._url = base_url.rstrip("/") + "/v1/chat/completions"
        self._model = model
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.calls = 0

    def _complete(
        self, messages: list[dict[str, str]], max_tokens: int, reasoning: str = "low"
    ) -> tuple[str, str | None]:
        """(content, finish_reason) of one chat completion."""
        payload = {
            "model": self._model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "chat_template_kwargs": {"reasoning_effort": reasoning},
        }
        try:
            response = self._client.post(self._url, json=payload, timeout=QWEN_TIMEOUT)
            response.raise_for_status()
            body = response.json()
            choice = body["choices"][0]
            content = choice["message"]["content"]
            finish = choice.get("finish_reason")
        except httpx.HTTPError as exc:
            raise LlmError(f"Qwen request failed: {exc.__class__.__name__}: {exc}") from exc
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LlmError(f"Qwen returned an unexpected response: {exc!r}") from exc
        usage = body.get("usage") or {}
        self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        self.completion_tokens += int(usage.get("completion_tokens") or 0)
        self.calls += 1
        return (content if isinstance(content, str) else ""), (
            finish if isinstance(finish, str) else None
        )

    def chat_json[M: BaseModel](
        self,
        system: str,
        user: str,
        model_cls: type[M],
        *,
        max_tokens: int = 4096,
        reasoning: str = "low",
    ) -> M:
        """Ask for JSON matching `model_cls`; one repair retry, then ExtractionError."""
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        raw, finish = self._complete(messages, max_tokens, reasoning)
        if not raw.strip() and finish == "length":
            # The reasoning used the whole budget before any answer (seen on long Chinese
            # guides): ask again, fresh, with room for both.
            max_tokens = max(max_tokens, min(max_tokens * 2, MAX_RETRY_TOKENS))
            logger.warning("Qwen reasoning hit the token limit; retrying with %d", max_tokens)
            raw, finish = self._complete(messages, max_tokens, reasoning)
        try:
            return _validate(raw, model_cls)
        except ExtractionError as first:
            logger.warning("Qwen output invalid, retrying once: %s", first)
            error = str(first)
        messages += [
            {"role": "assistant", "content": raw},
            {
                "role": "user",
                "content": "Your previous answer was invalid: "
                f"{error[:1500]}\nReply again with ONLY the corrected JSON object.",
            },
        ]
        raw, _ = self._complete(messages, max_tokens, reasoning)
        return _validate(raw, model_cls)


def _validate[M: BaseModel](raw: str, model_cls: type[M]) -> M:
    data = extract_json(raw)
    try:
        return model_cls.model_validate(data)
    except ValidationError as exc:
        raise ExtractionError(f"schema validation failed: {exc.errors(include_url=False)}") from exc


def _as_dict(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LlmError(f"{what} answer was not a JSON object")
    return value


class ClaudeCodeRunner:
    """Headless `claude -p` limited to WebSearch/WebFetch, in an empty temp directory."""

    def __init__(
        self,
        bin: str,
        model: str,
        usage_file: Any,
        *,
        timeout: float = 900,
        run: ClaudeRun = subprocess.run,
        workdir_factory: Callable[[], AbstractContextManager[str]] = tempfile.TemporaryDirectory,
    ) -> None:
        self._bin = bin
        self._model = model
        self._usage_file = usage_file
        self._timeout = timeout
        self._run = run
        self._workdir_factory = workdir_factory
        self.sessions = 0
        self.total_cost_usd = 0.0
        self.last: dict[str, Any] = {}

    def build_argv(self, exe: str, prompt: str, schema: dict[str, Any]) -> list[str]:
        return [
            exe,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(schema),
            "--model",
            self._model,
            # Only web tools exist at all (--tools), and only they are pre-approved; anything
            # else that would need approval is denied (dontAsk), never prompted.
            "--tools",
            CLAUDE_TOOLS,
            "--allowedTools",
            CLAUDE_TOOLS,
            "--permission-mode",
            "dontAsk",
            # Isolation: no MCP servers, no user settings/hooks, no skills, nothing saved.
            "--strict-mcp-config",
            "--setting-sources",
            "project,local",
            "--disable-slash-commands",
            "--no-session-persistence",
        ]

    def run_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        usage_guard.check(self._usage_file)
        exe = shutil.which(self._bin)
        if exe is None:
            raise BackendUnavailable(f"Claude CLI {self._bin!r} not available (not on PATH)")
        argv = self.build_argv(exe, prompt, schema)
        with self._workdir_factory() as workdir:
            try:
                proc = self._run(
                    argv,
                    cwd=workdir,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=self._timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise LlmError(f"Claude Code session timed out after {self._timeout:g}s") from exc
            except OSError as exc:
                raise BackendUnavailable(f"Claude CLI could not be started: {exc}") from exc
        self.sessions += 1
        return self._parse(proc)

    def _parse(self, proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        try:
            event = json.loads(proc.stdout)
        except ValueError as exc:
            tail = (proc.stderr or proc.stdout or "").strip()[-200:]
            raise LlmError(f"Claude CLI gave no JSON (exit {proc.returncode}): {tail}") from exc
        if isinstance(event, list):  # verbose/stream-style array: take the result event
            results = [e for e in event if isinstance(e, dict) and e.get("type") == "result"]
            if not results:
                raise LlmError("Claude CLI output had no result event")
            event = results[-1]
        event = _as_dict(event, "Claude CLI")
        cost = event.get("total_cost_usd")
        if isinstance(cost, int | float):
            self.total_cost_usd += float(cost)
        self.last = {
            "total_cost_usd": cost,
            "num_turns": event.get("num_turns"),
            "duration_ms": event.get("duration_ms"),
            "subtype": event.get("subtype"),
        }
        logger.info("Claude Code session finished: %s", self.last)
        if event.get("is_error"):
            detail = str(event.get("result") or event.get("api_error_status") or "")[:200]
            raise LlmError(f"Claude Code error (subtype={event.get('subtype')}): {detail}")
        structured = event.get("structured_output")
        if isinstance(structured, dict):
            return structured
        text = event.get("result")
        if not isinstance(text, str) or not text.strip():
            raise LlmError(f"Claude Code returned no answer (subtype={event.get('subtype')})")
        return _as_dict(extract_json(text), "Claude Code")


class HermesRunner:
    """One-shot `hermes chat` (web tools only), same invocation as priceHistory."""

    def __init__(
        self,
        bin: str,
        *,
        timeout: float = 1500,
        run: ClaudeRun = subprocess.run,
        workdir_factory: Callable[[], AbstractContextManager[str]] = tempfile.TemporaryDirectory,
    ) -> None:
        self._bin = bin
        self._timeout = timeout
        self._run = run
        self._workdir_factory = workdir_factory

    def run_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        exe = shutil.which(self._bin)
        if exe is None:
            raise BackendUnavailable(f"Hermes CLI {self._bin!r} not available (not on PATH)")
        full_prompt = (
            f"{prompt}\n\nAnswer format: your final message must be exactly one JSON object, "
            "nothing else (no markdown, no code fences, no commentary). It must validate "
            f"against this JSON Schema:\n\n{json.dumps(schema, indent=2)}"
        )
        with self._workdir_factory() as folder:
            argv = [
                exe,
                "chat",
                "-q",
                full_prompt,
                "--format",
                "stream-json",
                "-Q",
                "-t",
                "web",  # web tools only: no shell, no files, no messaging
                "--reasoning",
                HERMES_REASONING,
                "--max-turns",
                str(HERMES_MAX_TURNS),
                "--in",
                folder,
            ]
            try:
                proc = self._run(
                    argv,
                    cwd=folder,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=self._timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise LlmError(f"Hermes timed out after {self._timeout:g}s") from exc
            except OSError as exc:
                raise BackendUnavailable(f"Hermes could not be started: {exc}") from exc
        event = self._result_event(proc.stdout or "", proc.stderr or "")
        if event.get("exit_code"):
            raise LlmError(f"Hermes did not finish (exit {event['exit_code']})")
        structured = event.get("structured_output")
        if isinstance(structured, dict):
            return structured
        text = event.get("result") or event.get("text") or ""
        return _as_dict(extract_json(str(text)), "Hermes")

    @staticmethod
    def _result_event(output: str, errors: str) -> dict[str, Any]:
        for line in reversed(output.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "result":
                return event
        hint = (errors or output).strip().splitlines()[-1:] or ["no answer"]
        raise LlmError(f"Hermes gave no result ({hint[0][:200]}). Is it logged in?")
