"""cursor-agent usage: per-model-call lines, mid-run reconnects, version, and the env that enables them."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from primase.agents import LocalInvocation, get_agent
from primase.agents.cursor_cli import (
    EMIT_USAGE_ENV,
    _default_binary,
    parse_cursor_stream,
    version_from_command,
)
from primase.collect import collect_trial

SID = "4fc14247-3f85-41de-b2b3-bad05491745c"
# Real `result.usage` of the Happy DOM control t2 trial: only the 7 post-reconnect calls.
POST_RESULT = {"inputTokens": 20, "outputTokens": 3541, "cacheReadTokens": 1168589, "cacheWriteTokens": 6230}


def _assistant(mid: str) -> dict:
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "x"}]},
        "session_id": SID,
        "model_call_id": mid,
    }


def _tool(mid: str, i: int) -> list[dict]:
    call = {"shellToolCall": {"args": {"command": "ls"}, "result": {"success": {"interleavedOutput": "ab"}}}}
    base = {"type": "tool_call", "call_id": f"c{i}", "model_call_id": mid, "session_id": SID}
    return [{**base, "subtype": "started"}, {**base, "subtype": "completed", "tool_call": call}]


def _usage(mid: str | None, inp: int, out: int, cr: int, cw: int, reasoning: int = 0) -> dict:
    ev = {
        "type": "usage",
        "subtype": "model_call",
        "usage": {"inputTokens": inp, "outputTokens": out, "cacheReadTokens": cr, "cacheWriteTokens": cw},
        "session_id": SID,
        "timestamp_ms": 1,
    }
    if reasoning:
        ev["usage"]["reasoningTokens"] = reasoning
    if mid is not None:
        ev["model_call_id"] = mid
    return ev


RECONNECT = [
    {"type": "connection", "subtype": "reconnecting", "session_id": SID, "attempt": 1, "endpoint_url": "https://x"},
    {"type": "retry", "subtype": "starting", "session_id": SID, "attempt": 1, "is_resume": True},
    {"type": "retry", "subtype": "resuming", "session_id": SID, "checkpoint_turn_count": 1, "attempt": 1},
    {"type": "connection", "subtype": "reconnected", "session_id": SID},
]


def _post_call_usage(i: int) -> tuple[int, int, int, int]:
    """Split POST_RESULT over the 7 post-reconnect calls so they sum exactly to it."""
    vals = list(POST_RESULT.values())
    return tuple(v // 7 + (v % 7 if i == 6 else 0) for v in vals)  # type: ignore[return-value]


def happy_dom_t2(with_model_call: bool, pre: int = 46, post: int = 7) -> list[dict]:
    """46 calls, connection drop + resume, 7 more calls, then a `result` covering only the last 7."""
    lines: list[dict] = [
        {"type": "system", "subtype": "init", "session_id": SID, "model": "Auto Balance", "cwd": "/app"},
        {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "task"}]}},
    ]
    for i in range(pre):
        mid = f"pre-{i}"
        lines += [_assistant(mid), *_tool(mid, i)]
        if with_model_call:
            lines.append(_usage(mid, 10, 1000, 20_000 + i * 1000, 3000))
    lines += RECONNECT
    for i in range(post):
        mid = f"post-{i}"
        lines += [_assistant(mid), *_tool(mid, 100 + i)]
        if with_model_call:
            lines.append(_usage(mid, *_post_call_usage(i)))
    lines.append(
        {
            "type": "result",
            "subtype": "success",
            "duration_ms": 867457,
            "is_error": False,
            "result": "done",
            "session_id": SID,
            "usage": dict(POST_RESULT),
        }
    )
    return lines


def _write(tmp_path: Path, lines: list[dict], name: str = "cursor-cli.txt") -> Path:
    p = tmp_path / name
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return p


def _tok(m) -> tuple[int, int, int, int]:
    return (m.input_tokens, m.output_tokens, m.cache_read_tokens, m.cache_write_tokens)


PRE_TOTAL = (46 * 10, 46 * 1000, sum(20_000 + i * 1000 for i in range(46)), 46 * 3000)
POST_TOTAL = tuple(POST_RESULT.values())
FULL_TOTAL = tuple(a + b for a, b in zip(PRE_TOTAL, POST_TOTAL, strict=True))


def test_post_call_split_sums_to_result():
    assert tuple(sum(_post_call_usage(i)[k] for i in range(7)) for k in range(4)) == POST_TOTAL


def test_reconnect_with_model_call_lines_recovers_full_usage(tmp_path):
    m = parse_cursor_stream(_write(tmp_path, happy_dom_t2(with_model_call=True)))
    assert m.has_usage and _tok(m) == FULL_TOTAL
    assert m.extra["usage_source"] == "model_call"
    assert m.extra["usage_reconnect"] is True and m.extra["reconnect_events"] == 4
    assert m.extra["usage_model_calls"] == 53
    assert tuple(m.extra["usage_result_totals"].values()) == POST_TOTAL
    assert tuple(m.extra["usage_model_call_totals"].values()) == FULL_TOTAL
    assert m.extra["usage_result_undercount"] is True
    assert "usage_partial" not in m.extra
    assert m.n_turns == 53 and m.n_tool_calls == 53 and m.n_shell_calls == 53
    assert m.result_events == 1 and m.is_error is False and m.model == "Auto Balance"


def test_reconnect_without_model_call_lines_is_partial(tmp_path):
    m = parse_cursor_stream(_write(tmp_path, happy_dom_t2(with_model_call=False)))
    assert m.has_usage and _tok(m) == POST_TOTAL  # what the CLI reported: the resumed stream only
    assert m.extra["usage_source"] == "result"
    assert m.extra["usage_reconnect"] is True
    assert m.extra["usage_partial"] is True
    assert "CURSOR_EMIT_MODEL_CALL_USAGE" in m.extra["usage_partial_reason"]
    assert "usage_model_calls" not in m.extra


def test_model_call_dedup_by_id_last_wins(tmp_path):
    lines = happy_dom_t2(with_model_call=True)
    # resumed stream re-emits the last pre-reconnect call (same id, final numbers) and a stale duplicate
    i = next(k for k, ev in enumerate(lines) if ev.get("type") == "connection")
    lines.insert(i, _usage("pre-45", 1, 1, 1, 1))  # stale, superseded below
    lines.insert(i + 5, _usage("pre-45", 10, 1000, 20_000 + 45 * 1000, 3000))
    lines.insert(i + 6, _usage("post-0", *_post_call_usage(0)))
    m = parse_cursor_stream(_write(tmp_path, lines))
    assert m.extra["usage_model_calls"] == 53
    assert _tok(m) == FULL_TOTAL


def test_model_call_without_id_counted_once_each(tmp_path):
    lines = [
        _usage(None, 1, 2, 3, 4),
        _usage(None, 1, 2, 3, 4),
        _usage("a", 10, 20, 30, 40, reasoning=5),
        {
            "type": "result",
            "is_error": False,
            "usage": {"inputTokens": 12, "outputTokens": 24, "cacheReadTokens": 36, "cacheWriteTokens": 48},
        },
    ]
    m = parse_cursor_stream(_write(tmp_path, lines))
    assert m.extra["usage_model_calls"] == 3
    assert _tok(m) == (12, 24, 36, 48)
    assert m.extra["usage_source"] == "result"  # equal, no reconnect → authoritative result
    assert m.extra["reasoning_tokens"] == 5
    assert m.n_turns == 1  # only the call with an id counts as a distinct model call


def test_clean_run_prefers_result_when_sums_match(tmp_path):
    lines = [ev for ev in happy_dom_t2(with_model_call=True) if ev.get("type") not in ("connection", "retry")]
    # result now covers every call (no reconnect)
    lines[-1]["usage"] = dict(zip(POST_RESULT, FULL_TOTAL, strict=True))
    m = parse_cursor_stream(_write(tmp_path, lines))
    assert _tok(m) == FULL_TOTAL
    assert m.extra["usage_source"] == "result"
    for k in ("usage_reconnect", "usage_partial", "usage_result_undercount"):
        assert k not in m.extra


def test_silent_undercount_without_reconnect_uses_model_calls(tmp_path):
    lines = [ev for ev in happy_dom_t2(with_model_call=True) if ev.get("type") not in ("connection", "retry")]
    m = parse_cursor_stream(_write(tmp_path, lines))
    assert _tok(m) == FULL_TOTAL
    assert m.extra["usage_source"] == "model_call" and m.extra["usage_result_undercount"] is True
    assert "usage_reconnect" not in m.extra and "usage_partial" not in m.extra


def test_killed_agent_with_model_calls_is_partial_lower_bound(tmp_path):
    lines = happy_dom_t2(with_model_call=True)[:-1]  # no result
    m = parse_cursor_stream(_write(tmp_path, lines))
    assert m.has_usage and _tok(m) == FULL_TOTAL
    assert m.extra["usage_source"] == "model_call" and m.extra["usage_partial"] is True
    assert m.result_events == 0


def test_no_usage_at_all(tmp_path):
    lines = [ev for ev in happy_dom_t2(with_model_call=False) if ev.get("type") != "result"]
    m = parse_cursor_stream(_write(tmp_path, lines))
    assert not m.has_usage and "usage_source" not in m.extra
    assert m.extra["usage_reconnect"] is True


def test_legacy_stream_unchanged(tmp_path):
    """A pre-change trace (result only, no reconnect) parses exactly as before."""
    lines = [ev for ev in happy_dom_t2(with_model_call=False) if ev.get("type") not in ("connection", "retry")]
    m = parse_cursor_stream(_write(tmp_path, lines))
    assert _tok(m) == POST_TOTAL and m.extra["usage_source"] == "result"
    assert "usage_partial" not in m.extra and "usage_reconnect" not in m.extra


def _trial(tmp_path: Path, lines: list[dict], argv0: str | None = None) -> Path:
    trial = tmp_path / "job" / "t__1"
    (trial / "agent").mkdir(parents=True)
    _write(trial / "agent", lines)
    if argv0:
        (trial / "agent" / "command.json").write_text(json.dumps([argv0, "-p", "<instruction>"]))
    (trial / "result.json").write_text(
        json.dumps({"agent_info": {"name": "cursor-cli"}, "verifier_result": {"rewards": {"reward": 1.0}}})
    )
    return trial


def test_collect_trial_surfaces_reconnect_fields(tmp_path):
    r = collect_trial(_trial(tmp_path, happy_dom_t2(with_model_call=True)), "local")
    assert r.usage_reconnect is True and r.usage_partial is False and r.usage_source == "model_call"
    assert r.total_tokens == sum(FULL_TOTAL)
    r2 = collect_trial(_trial(tmp_path / "b", happy_dom_t2(with_model_call=False)), "local")
    assert r2.usage_reconnect is True and r2.usage_partial is True and r2.usage_source == "result"
    assert r2.total_tokens == sum(POST_TOTAL)


def test_partial_cursor_trial_excluded_from_token_deltas(tmp_path):
    from primase.report import _usable  # type: ignore[attr-defined]

    ok = collect_trial(_trial(tmp_path, happy_dom_t2(with_model_call=True)), "local")
    bad = collect_trial(_trial(tmp_path / "b", happy_dom_t2(with_model_call=False)), "local")
    assert _usable(ok) and not _usable(bad)


def test_version_from_local_command_json(tmp_path):
    v = "/Users/x/.local/share/cursor-agent/versions/2026.11.22-e9042b2/cursor-agent"
    r = collect_trial(_trial(tmp_path, happy_dom_t2(with_model_call=True), argv0=v), "local")
    assert r.agent_version == "2026.11.22-e9042b2"
    assert version_from_command(tmp_path / "nope") is None
    d = tmp_path / "plain"
    d.mkdir()
    (d / "command.json").write_text(json.dumps(["cursor-agent", "-p"]))
    assert version_from_command(d) is None


def test_default_binary_resolves_versioned_symlink(tmp_path, monkeypatch):
    target = tmp_path / "share" / "cursor-agent" / "versions" / "2026.11.22-e9042b2" / "cursor-agent"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n")
    link = tmp_path / "bin" / "cursor-agent"
    link.parent.mkdir()
    link.symlink_to(target)
    import primase.agents.cursor_cli as cc

    monkeypatch.setattr(cc.shutil, "which", lambda name: str(link))
    assert _default_binary() == str(target.resolve())
    monkeypatch.setattr(cc.shutil, "which", lambda name: "/usr/local/bin/cursor-agent")
    assert _default_binary() == "cursor-agent"  # not an installer layout → leave as-is
    monkeypatch.setattr(cc.shutil, "which", lambda name: None)
    assert _default_binary() == "cursor-agent"


def test_local_command_sets_emit_env(tmp_path):
    ws, ad = tmp_path / "ws", tmp_path / "ad"
    cmd = get_agent("cursor-cli").local_command(LocalInvocation("go", "m", ws, ad, kwargs={"binary": "cursor-agent"}))
    assert cmd is not None and cmd.env == EMIT_USAGE_ENV == {"CURSOR_EMIT_MODEL_CALL_USAGE": "1"}
    assert cmd.argv[:2] == ["cursor-agent", "-p"] and "stream-json" in cmd.argv
    gen = get_agent("cursor-cli").local_command(
        LocalInvocation("go", None, ws, ad, kwargs={"local_command": ["my-cursor", "{workspace}"]})
    )
    assert gen is not None and gen.env["CURSOR_EMIT_MODEL_CALL_USAGE"] == "1"
    # other agents are untouched
    cc = get_agent("claude-code").local_command(LocalInvocation("go", "m", ws, ad))
    assert cc is not None and "CURSOR_EMIT_MODEL_CALL_USAGE" not in cc.env


def test_harbor_command_passes_emit_env(bench_root):
    import yaml

    from primase.backends import get_backend
    from primase.config import load_config
    from primase.orchestrator import plan

    data = {
        "name": "exp",
        "root": "..",
        "models": [{"id": "composer-2.5"}],
        "tiers": ["medium"],
        "suites": [{"id": "tb"}],
        "variants": {"control": {"dir": "control"}, "treatment": {"dir": "treatment"}},
        "baseline": "control",
        "agent": {"name": "cursor-cli"},
        "budget": {},
    }
    p = bench_root / "experiments" / "e.yaml"
    p.parent.mkdir(exist_ok=True)
    p.write_text(yaml.safe_dump(data))
    [trial, *_] = plan(load_config(p))[0]
    cmd = get_backend("harbor", bench_root).build_command(trial.spec, trial.ctx)
    i = cmd.index("--ae")
    assert cmd[i + 1] == "CURSOR_EMIT_MODEL_CALL_USAGE=1"
    data["agent"] = {"name": "claude-code"}
    p.write_text(yaml.safe_dump(data))
    [trial2, *_] = plan(load_config(p))[0]
    assert "--ae" not in get_backend("harbor", bench_root).build_command(trial2.spec, trial2.ctx)


@pytest.mark.parametrize("bad", ["not json", "[1,2]", '{"type":"usage","subtype":"model_call","usage":"x"}'])
def test_garbage_lines_ignored(tmp_path, bad):
    p = tmp_path / "cursor-cli.txt"
    p.write_text(bad + "\n" + json.dumps({"type": "result", "usage": POST_RESULT}) + "\n")
    m = parse_cursor_stream(p)
    assert _tok(m) == POST_TOTAL


_KEYS = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens")


def test_collect_trial_persists_usage_reconciliation(tmp_path):
    r = collect_trial(_trial(tmp_path, happy_dom_t2(with_model_call=True)), "local")
    assert r.usage_model_calls == 53
    assert r.usage_model_call_totals == dict(zip(_KEYS, FULL_TOTAL, strict=True))
    assert r.usage_result_totals == POST_RESULT
    r2 = collect_trial(_trial(tmp_path / "b", happy_dom_t2(with_model_call=False)), "local")
    assert r2.usage_model_calls is None and r2.usage_model_call_totals is None
    assert r2.usage_result_totals is None  # only reported alongside per-call lines


def test_usage_reconciliation_csv_round_trip_and_backward_compat(tmp_path):
    from primase.report import row_from_csv, write_csv
    from primase.schema import CSV_FIELDS

    r = collect_trial(_trial(tmp_path, happy_dom_t2(with_model_call=True)), "local")
    path = write_csv([r], tmp_path / "trials.csv")
    (rec,) = list(csv.DictReader(path.open()))
    back = row_from_csv(rec)
    assert back.usage_model_calls == 53
    assert back.usage_model_call_totals == r.usage_model_call_totals
    assert back.usage_result_totals == POST_RESULT
    # a trials.csv written before these columns existed still loads
    old = {k: v for k, v in rec.items() if not k.startswith(("usage_model_call", "usage_result_totals"))}
    assert set(rec) - set(old) == {"usage_model_calls", "usage_model_call_totals", "usage_result_totals"}
    assert set(old) < set(CSV_FIELDS)
    legacy = row_from_csv(old)
    assert legacy.usage_model_calls is None and legacy.usage_result_totals is None


def test_report_usage_reconciliation_section(tmp_path):
    from primase.report import usage_reconciliation_lines

    lost = collect_trial(_trial(tmp_path, happy_dom_t2(with_model_call=True)), "local")
    same = collect_trial(_trial(tmp_path / "b", happy_dom_t2(with_model_call=True, pre=0)), "local")
    none = collect_trial(_trial(tmp_path / "c", happy_dom_t2(with_model_call=False)), "local")
    assert usage_reconciliation_lines([none]) == []
    text = "\n".join(usage_reconciliation_lines([lost, same, none]))
    assert "exactly the final `result` usage in 1/2 trials" in text
    assert f"{sum(FULL_TOTAL):,}" in text and f"{sum(POST_TOTAL):,}" in text
    assert text.count("| `") == 1  # only the mismatched trial is listed
