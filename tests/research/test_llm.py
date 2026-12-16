from __future__ import annotations

import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from poe2gp.research import llm as llm_mod
from poe2gp.research.errors import BackendUnavailable
from poe2gp.research.llm import (
    ClaudeCodeRunner,
    ExtractionError,
    HermesRunner,
    LlmError,
    QwenLlm,
    extract_json,
)
from poe2gp.research.usage_guard import UsageLimitError

FIXTURE = Path(__file__).parent.parent / "fixtures" / "research" / "claude_code_output.json"
SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


class Ok(BaseModel):
    ok: bool


@contextmanager
def _fake_workdir():
    yield "/fake/workdir"


# ---- extract_json -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1}', {"a": 1}),
        ('<think>hmm {"x": 2}</think>\n{"a": 1}', {"a": 1}),
        ('```json\n{"a": [1, 2]}\n```', {"a": [1, 2]}),
        ('Sure! Here you go: {"a": {"b": "}"}} hope it helps', {"a": {"b": "}"}}),
        ("[1, 2, 3] trailing", [1, 2, 3]),
        ('{broken} then {"a": 1}', {"a": 1}),
        ('reasoning...</think>{"a": 1}', {"a": 1}),
    ],
)
def test_extract_json_variants(text: str, expected: Any) -> None:
    assert extract_json(text) == expected


def test_extract_json_none() -> None:
    with pytest.raises(ExtractionError):
        extract_json("no json here <think>{}</think>")


# ---- Qwen ---------------------------------------------------------------------------------


def _qwen(contents: list[str], seen: list[dict]) -> QwenLlm:
    replies = iter(contents)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": next(replies)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return QwenLlm(client, "http://qwen.test:11434/", "m")


def test_qwen_ok() -> None:
    seen: list[dict] = []
    q = _qwen(['<think>x</think>{"ok": true}'], seen)
    assert q.chat_json("sys", "user", Ok) == Ok(ok=True)
    body = seen[0]
    assert body["response_format"] == {"type": "json_object"}
    assert body["temperature"] == 0.2
    assert body["chat_template_kwargs"] == {"reasoning_effort": "low"}
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert (q.prompt_tokens, q.completion_tokens, q.calls) == (10, 5, 1)


def test_repair_retry() -> None:
    seen: list[dict] = []
    q = _qwen(["not json at all", '{"ok": true}'], seen)
    assert q.chat_json("s", "u", Ok).ok is True
    assert len(seen) == 2
    assert seen[1]["messages"][-2] == {"role": "assistant", "content": "not json at all"}
    assert "invalid" in seen[1]["messages"][-1]["content"]
    assert q.prompt_tokens == 20


def test_repair_fails() -> None:
    seen: list[dict] = []
    q = _qwen(['{"ok": "maybe"}', '{"nope": 1}', '{"ok": true}'], seen)
    with pytest.raises(ExtractionError):
        q.chat_json("s", "u", Ok)
    assert len(seen) == 2  # exactly one retry


def test_qwen_http_error() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(LlmError):
        QwenLlm(client, "http://x", "m").chat_json("s", "u", Ok)


# ---- Claude Code --------------------------------------------------------------------------


def _usage_file(tmp_path: Path, five: float = 10, seven: float = 10) -> Path:
    path = tmp_path / "usage.json"
    path.write_text(
        json.dumps(
            {
                "rate_limits": {
                    "five_hour": {"used_percentage": five},
                    "seven_day": {"used_percentage": seven},
                }
            }
        )
    )
    return path


class FakeRun:
    def __init__(self, stdout: str = "", returncode: int = 0, exc: Exception | None = None):
        self.stdout, self.returncode, self.exc = stdout, returncode, exc
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs))
        if self.exc:
            raise self.exc
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, "")


@pytest.fixture
def claude_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_mod.shutil, "which", lambda b: f"/usr/bin/{b}")


def _runner(tmp_path: Path, run: FakeRun, **kw: Any) -> ClaudeCodeRunner:
    return ClaudeCodeRunner(
        "claude",
        "claude-haiku-5-5",
        _usage_file(tmp_path),
        run=run,
        workdir_factory=_fake_workdir,
        **kw,
    )


def test_claude_code_runner(tmp_path: Path, claude_on_path: None) -> None:
    run = FakeRun(FIXTURE.read_text())
    runner = _runner(tmp_path, run)
    assert runner.run_json('Return {"ok": true}', SCHEMA) == {"ok": True}
    argv, kwargs = run.calls[0]
    assert argv[:3] == ["/usr/bin/claude", "-p", 'Return {"ok": true}']
    assert argv[argv.index("--output-format") + 1] == "json"
    assert json.loads(argv[argv.index("--json-schema") + 1]) == SCHEMA
    assert argv[argv.index("--model") + 1] == "claude-haiku-5-5"
    assert argv[argv.index("--allowedTools") + 1] == "WebSearch,WebFetch"
    assert argv[argv.index("--tools") + 1] == "WebSearch,WebFetch"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert "--strict-mcp-config" in argv
    assert not kwargs.get("shell")
    assert kwargs["cwd"] == "/fake/workdir"
    assert kwargs["timeout"] == 900
    assert runner.total_cost_usd == pytest.approx(json.loads(FIXTURE.read_text())["total_cost_usd"])
    assert runner.last["num_turns"] == 2


def test_claude_result_fallback(tmp_path: Path, claude_on_path: None) -> None:
    out = json.dumps({"is_error": False, "result": 'Here: {"ok": true}', "total_cost_usd": 0.5})
    runner = _runner(tmp_path, FakeRun(out))
    assert runner.run_json("p", SCHEMA) == {"ok": True}
    assert runner.total_cost_usd == 0.5


def test_claude_code_is_error(tmp_path: Path, claude_on_path: None) -> None:
    out = json.dumps(
        {"is_error": True, "subtype": "error_max_turns", "result": "boom", "total_cost_usd": 0.1}
    )
    runner = _runner(tmp_path, FakeRun(out, returncode=1))
    with pytest.raises(LlmError, match="error_max_turns"):
        runner.run_json("p", SCHEMA)
    assert runner.total_cost_usd == 0.1


def test_claude_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_mod.shutil, "which", lambda b: None)
    run = FakeRun()
    with pytest.raises(BackendUnavailable, match="not available"):
        _runner(tmp_path, run).run_json("p", SCHEMA)
    assert run.calls == []


def test_claude_timeout(tmp_path: Path, claude_on_path: None) -> None:
    run = FakeRun(exc=subprocess.TimeoutExpired(["claude"], 5))
    with pytest.raises(LlmError, match="timed out"):
        _runner(tmp_path, run, timeout=5).run_json("p", SCHEMA)
    assert run.calls[0][1]["timeout"] == 5


def test_usage_guard(tmp_path: Path, claude_on_path: None) -> None:
    run = FakeRun(FIXTURE.read_text())
    runner = ClaudeCodeRunner(
        "claude", "m", _usage_file(tmp_path, five=95), run=run, workdir_factory=_fake_workdir
    )
    with pytest.raises(UsageLimitError):
        runner.run_json("p", SCHEMA)
    assert run.calls == []


# ---- Hermes -------------------------------------------------------------------------------


def test_hermes_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_mod.shutil, "which", lambda b: f"/usr/bin/{b}")
    stdout = "\n".join(
        [
            json.dumps({"type": "tool_call", "name": "web_search"}),
            json.dumps(
                {"type": "result", "exit_code": 0, "result": 'Done:\n```json\n{"ok": true}\n```'}
            ),
        ]
    )
    run = FakeRun(stdout)
    result = HermesRunner("hermes", run=run, workdir_factory=_fake_workdir).run_json(
        "find stuff", SCHEMA
    )
    assert result == {"ok": True}
    argv, kwargs = run.calls[0]
    assert argv[:3] == ["/usr/bin/hermes", "chat", "-q"]
    assert "find stuff" in argv[3] and '"ok"' in argv[3]
    assert argv[argv.index("-t") + 1] == "web"
    assert argv[argv.index("--in") + 1] == "/fake/workdir"
    assert not kwargs.get("shell")
    assert kwargs["timeout"] == 1500


def test_hermes_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_mod.shutil, "which", lambda b: f"/usr/bin/{b}")
    bad = json.dumps({"type": "result", "exit_code": 2})
    with pytest.raises(LlmError, match="exit 2"):
        HermesRunner("hermes", run=FakeRun(bad), workdir_factory=_fake_workdir).run_json(
            "p", SCHEMA
        )
    with pytest.raises(LlmError, match="no result"):
        HermesRunner("hermes", run=FakeRun("garbage"), workdir_factory=_fake_workdir).run_json(
            "p", SCHEMA
        )
    monkeypatch.setattr(llm_mod.shutil, "which", lambda b: None)
    with pytest.raises(BackendUnavailable):
        HermesRunner("hermes", run=FakeRun()).run_json("p", SCHEMA)


def test_reasoning_param_sent() -> None:
    seen: list[dict] = []
    q = _qwen(['{"ok": true}', '{"ok": true}'], seen)
    q.chat_json("sys", "user", Ok, reasoning="off")
    assert seen[0]["chat_template_kwargs"] == {"reasoning_effort": "off"}
    q.chat_json("sys", "user", Ok)
    assert seen[1]["chat_template_kwargs"] == {"reasoning_effort": "low"}


def _qwen_finish(replies: list[tuple[str, str]], seen: list[dict]) -> QwenLlm:
    it = iter(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        content, finish = next(it)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}, "finish_reason": finish}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return QwenLlm(client, "http://qwen.test:11434/", "m")


def test_reasoning_ate_budget_retries_fresh_with_double_tokens() -> None:
    seen: list[dict] = []
    q = _qwen_finish([("", "length"), ('{"ok": true}', "stop")], seen)
    assert q.chat_json("s", "u", Ok, max_tokens=6000) == Ok(ok=True)
    assert [b["max_tokens"] for b in seen] == [6000, 12000]
    assert seen[1]["messages"] == seen[0]["messages"]  # fresh ask, not a repair turn


def test_reasoning_retry_is_capped() -> None:
    seen: list[dict] = []
    q = _qwen_finish([("", "length"), ('{"ok": true}', "stop")], seen)
    q.chat_json("s", "u", Ok, max_tokens=10_000)
    assert seen[1]["max_tokens"] == 16_000


def test_empty_stop_answer_goes_to_repair_not_budget_retry() -> None:
    seen: list[dict] = []
    q = _qwen_finish([("", "stop"), ('{"ok": true}', "stop")], seen)
    assert q.chat_json("s", "u", Ok, max_tokens=6000).ok is True
    assert [b["max_tokens"] for b in seen] == [6000, 6000]
    assert "invalid" in seen[1]["messages"][-1]["content"]
