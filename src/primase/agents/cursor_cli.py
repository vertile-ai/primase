"""cursor-cli (cursor-agent) plugin: stream-json parser + included-usage budget hook."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from .base import (
    AgentMetrics,
    AgentPlugin,
    BudgetHook,
    LocalCommand,
    LocalInvocation,
    generic_local_command,
    mcp_config,
)

STREAM = "cursor-cli.txt"

#: Env that makes ``cursor-agent --output-format stream-json`` ask the server for per-model-call usage
#: (``AgentRunRequest.emit_model_call_usage``) and print one
#: ``{"type":"usage","subtype":"model_call","model_call_id":…,"usage":{…}}`` line per call. Without it the
#: only usage is the terminal ``result`` event, which after a mid-run reconnect covers just the resumed
#: stream (cursor-agent overwrites, not sums, the per-stream ``turnEnded`` usage).
EMIT_USAGE_ENV = {"CURSOR_EMIT_MODEL_CALL_USAGE": "1"}

_USAGE_KEYS = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens")
_RECONNECT_TYPES = frozenset({"connection", "retry"})
_VERSION_IN_PATH = re.compile(r"[/\\]versions[/\\](\d{4}\.\d{1,2}\.\d{1,2}-[0-9A-Za-z]+)[/\\]")

_CLIENT_ONLY_KEYS = {
    "beforeFullFileContent",
    "afterFullFileContent",
    "relatedCursorRules",
    "relatedCursorRulePaths",
}


def tool_output(name: str, result: Any) -> tuple[int, int]:
    """(model-visible chars ≈, shell output chars) for one completed cursor tool call.

    cursor-agent's stream carries client-side extras (full before/after file contents of edits,
    rule lists), so the raw JSON overstates what the model reads. Approximation: shell →
    interleavedOutput (or stdout+stderr), read → content, edit → diffString+message, others →
    JSON of the payload minus client-only keys.
    """
    if result is None:
        return 0, 0
    if isinstance(result, str):
        return len(result), (len(result) if name == "shellToolCall" else 0)
    payload = result
    if isinstance(result, dict) and len(result) >= 1:
        inner = next(
            (result[k] for k in ("success", "failure", "error", "rejected") if isinstance(result.get(k), dict)),
            None,
        )
        payload = inner if inner is not None else result
    if not isinstance(payload, dict):
        n = len(json.dumps(payload))
        return n, 0
    if name == "shellToolCall":
        out = payload.get("interleavedOutput")
        if out is None:
            out = (payload.get("stdout") or "") + (payload.get("stderr") or "")
        return len(out), len(out)
    if name == "readToolCall" and isinstance(payload.get("content"), str):
        return len(payload["content"]), 0
    if name == "editToolCall":
        return len(payload.get("diffString") or "") + len(payload.get("message") or ""), 0
    return len(json.dumps({k: v for k, v in payload.items() if k not in _CLIENT_ONLY_KEYS})), 0


def _usage_tuple(u: dict[str, Any]) -> tuple[int, int, int, int]:
    return tuple(int(u.get(k) or 0) for k in _USAGE_KEYS)  # type: ignore[return-value]


def _usage_dict(v: list[int] | tuple[int, ...]) -> dict[str, int]:
    return dict(zip(_USAGE_KEYS, (int(x) for x in v), strict=True))


def parse_cursor_stream(path: Path) -> AgentMetrics:
    """Aggregate a cursor-agent stream-json log. Unknown/invalid lines are ignored.

    Usage sources, in order of trust:

    * ``result.usage`` (summed over ``result`` events) — authoritative when the run had no
      ``connection`` / ``retry`` events. After a mid-run reconnect it only covers the resumed stream.
    * per-model-call ``{"type":"usage","subtype":"model_call"}`` lines (emitted when
      ``CURSOR_EMIT_MODEL_CALL_USAGE=1``), deduplicated by ``model_call_id`` (last line wins; lines
      without an id are each counted once). Used instead of ``result.usage`` when a reconnect
      happened, when their sum exceeds ``result.usage`` (silent under-count), or when there is no
      ``result`` at all (killed agent → ``usage_partial``).

    ``extra`` keys: ``usage_source`` (``result`` / ``model_call``), ``usage_reconnect`` and
    ``reconnect_events`` (a ``connection``/``retry`` event was seen), ``usage_model_calls`` /
    ``usage_model_call_totals`` / ``usage_result_totals`` (audit), ``usage_result_undercount``
    (per-call sum > result), ``usage_partial`` (a lower bound: no final ``result``, or a reconnect
    without per-call lines), ``usage_partial_reason``.
    """
    out = AgentMetrics()
    if not path.exists():
        return out
    model_calls: set[str] = set()
    by_name: dict[str, int] = {}
    tool_calls = 0
    shell_calls = 0
    tool_chars = 0
    shell_chars = 0
    result_usage = [0, 0, 0, 0]
    has_result_usage = False
    call_usage: dict[str, tuple[int, int, int, int]] = {}
    call_reasoning: dict[str, int] = {}
    reconnect_events = 0
    for lineno, line in enumerate(path.read_text(errors="replace").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        if t == "system":
            out.model = ev.get("model") or out.model
            for k in ("cursor_agent_version", "agent_version", "cli_version", "version"):
                if isinstance(ev.get(k), str) and ev[k]:
                    out.agent_version = ev[k]
                    break
        elif t == "assistant" and ev.get("model_call_id"):
            model_calls.add(ev["model_call_id"])
        elif t == "tool_call":
            if ev.get("model_call_id"):
                model_calls.add(ev["model_call_id"])
            if ev.get("subtype") == "completed":
                for name, call in (ev.get("tool_call") or {}).items():
                    if not isinstance(call, dict):
                        continue
                    tool_calls += 1
                    by_name[name] = by_name.get(name, 0) + 1
                    shell_calls += int(name == "shellToolCall")
                    vis, sh = tool_output(name, call.get("result"))
                    tool_chars += vis
                    shell_chars += sh
        elif t == "usage" and ev.get("subtype") == "model_call":
            u = ev.get("usage")
            if isinstance(u, dict):
                mid = ev.get("model_call_id")
                key = str(mid) if mid else f"_line{lineno}"
                call_usage[key] = _usage_tuple(u)
                call_reasoning[key] = int(u.get("reasoningTokens") or 0)
                if mid:
                    model_calls.add(str(mid))
        elif t in _RECONNECT_TYPES:
            reconnect_events += 1
        elif t == "result":
            out.result_events += 1
            out.is_error = bool(ev.get("is_error"))
            u = ev.get("usage")
            if isinstance(u, dict):
                has_result_usage = True
                for i, v in enumerate(_usage_tuple(u)):
                    result_usage[i] += v
                c = u.get("totalCost", u.get("cost"))
                if c is not None:
                    out.reported_cost_usd = (out.reported_cost_usd or 0.0) + float(c)
                    out.cost_source = "cursor_cli"

    reconnected = reconnect_events > 0
    per_call = [sum(v[i] for v in call_usage.values()) for i in range(4)]
    if reconnected:
        out.extra["usage_reconnect"] = True
        out.extra["reconnect_events"] = reconnect_events
    if call_usage:
        out.extra["usage_model_calls"] = len(call_usage)
        out.extra["usage_model_call_totals"] = _usage_dict(per_call)
        reasoning = sum(call_reasoning.values())
        if reasoning:
            out.extra["reasoning_tokens"] = reasoning
        if has_result_usage:
            out.extra["usage_result_totals"] = _usage_dict(result_usage)
    undercount = bool(call_usage) and has_result_usage and sum(per_call) > sum(result_usage)
    chosen: list[int] | None = None
    if call_usage and (not has_result_usage or reconnected or undercount):
        chosen = per_call
        out.extra["usage_source"] = "model_call"
        if undercount:
            out.extra["usage_result_undercount"] = True
        if not has_result_usage:
            out.extra["usage_partial"] = True
            out.extra["usage_partial_reason"] = "no final result event; per-model-call sum is a lower bound"
    elif has_result_usage:
        chosen = result_usage
        out.extra["usage_source"] = "result"
        if reconnected:
            if not call_usage:
                out.extra["usage_partial"] = True
                out.extra["usage_partial_reason"] = (
                    "reconnect without per-model-call usage lines; result.usage covers only the resumed "
                    "stream (set CURSOR_EMIT_MODEL_CALL_USAGE=1)"
                )
    if chosen is not None:
        out.has_usage = True
        out.input_tokens, out.output_tokens, out.cache_read_tokens, out.cache_write_tokens = chosen
    out.n_turns = len(model_calls)
    out.n_tool_calls = tool_calls
    out.n_shell_calls = shell_calls
    out.tool_output_chars = tool_chars
    out.shell_output_chars = shell_chars
    out.extra["tool_calls_by_name"] = dict(sorted(by_name.items()))
    return out


def version_from_command(agent_dir: Path) -> str | None:
    """cursor-agent version from the local runner's ``command.json`` (argv[0] under ``…/versions/<v>/``)."""
    try:
        argv = json.loads((Path(agent_dir) / "command.json").read_text())
    except (OSError, ValueError):
        return None
    if isinstance(argv, list) and argv and isinstance(argv[0], str):
        m = _VERSION_IN_PATH.search(argv[0])
        return m.group(1) if m else None
    return None


class IncludedModelsHook(BudgetHook):
    """Reject models that do not match Cursor included-usage allow-list patterns."""

    def __init__(self, patterns: list[str], allow_non_included: bool = False) -> None:
        self.patterns = list(patterns)
        self.allow_non_included = allow_non_included

    def check_model(self, model_id: str) -> None:
        if self.allow_non_included or not self.patterns:
            return
        if not any(fnmatch.fnmatchcase(model_id, p) for p in self.patterns):
            from ..budget import BudgetExceeded

            raise BudgetExceeded(
                f"model {model_id!r} is not in cursor-cli included_models {self.patterns}; "
                "set agent.plugin.allow_non_included_models: true to bill credits"
            )


class CursorCliPlugin(AgentPlugin):
    name = "cursor-cli"
    billed_cost_sources = frozenset({"cursor_cli"})

    def local_command(self, inv: LocalInvocation) -> LocalCommand | None:
        return _cursor_local_command(inv)

    def harbor_env(self, kwargs: dict[str, Any] | None = None) -> dict[str, str]:
        return dict(EMIT_USAGE_ENV)

    def collect(self, agent_dir: Path) -> AgentMetrics:
        m = parse_cursor_stream(Path(agent_dir) / STREAM)
        if m.agent_version is None and (m.has_usage or m.result_events or m.n_tool_calls):
            m.agent_version = version_from_command(agent_dir)
        return m

    def budget_hooks(self, plugin_config: dict[str, Any] | None = None) -> list[BudgetHook]:
        cfg = plugin_config or {}
        patterns = list(cfg.get("included_models") or [])
        allow = bool(cfg.get("allow_non_included_models", False))
        if not patterns and not allow:
            return []
        return [IncludedModelsHook(patterns, allow_non_included=allow)]


def _cursor_local_command(inv: LocalInvocation) -> LocalCommand | None:
    """``cursor-agent -p --output-format stream-json`` headless on the host → ``cursor-cli.txt``.

    MCP servers: cursor-agent reads ``.cursor/mcp.json`` from the workspace; it is written there (and
    ``--approve-mcps`` passed) only when the variant defines servers.
    kwargs: ``binary`` (default ``cursor-agent``), ``force`` (default true), ``extra_args`` (list).
    """
    generic = generic_local_command(inv, default_stdout=STREAM)
    if generic is not None:
        generic.env = {**EMIT_USAGE_ENV, **generic.env}
        return generic
    kw = inv.kwargs
    binary = str(kw.get("binary") or "") or _default_binary()
    argv = [binary, "-p", inv.instruction, "--output-format", "stream-json"]
    if inv.model:
        argv += ["--model", inv.model]
    argv += ["--workspace", str(inv.workspace), "--trust"]
    if kw.get("force", True):
        argv += ["--force"]
    files: dict[str, str] = {}
    if inv.mcp_servers:
        argv += ["--approve-mcps"]
        files[str(inv.workspace / ".cursor" / "mcp.json")] = json.dumps(mcp_config(inv.mcp_servers), indent=2)
    argv += [str(a) for a in kw.get("extra_args") or []]
    return LocalCommand(argv=argv, stdout_file=STREAM, env=dict(EMIT_USAGE_ENV), files=files)


def _default_binary() -> str:
    """``cursor-agent``, resolved to its ``…/versions/<v>/cursor-agent`` target when it is the installer's
    symlink, so ``command.json`` records the exact version (no extra ``--version`` process)."""
    found = shutil.which("cursor-agent")
    if found:
        real = os.path.realpath(found)
        if _VERSION_IN_PATH.search(real):
            return real
    return "cursor-agent"
