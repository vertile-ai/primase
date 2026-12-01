"""Probes: registry + config, nodelog.cjs runtime behaviour, backend injection, collection, reporting."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from primase.backends import get_backend
from primase.cli import main as cli_main
from primase.collect import collect_trial
from primase.config import load_config
from primase.orchestrator import Orchestrator, plan
from primase.probes import (
    Probe,
    collect_probes,
    get_probe,
    list_probes,
    local_env,
    prepend_node_options,
    report_lines,
    summarize_calls,
    validate_probes,
)
from primase.probes.nodelog import asset_path, command_label
from primase.report import markdown, row_from_csv, write_csv
from primase.schema import TrialResult
from primase.secrets import SecretStore

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")
LOGGER = str(asset_path())


# --- registry & config ---------------------------------------------------------------------------


def test_registry_lists_builtin_nodelog():
    assert "nodelog" in list_probes()
    assert isinstance(get_probe("nodelog"), Probe)
    with pytest.raises(KeyError, match="unknown probe 'nope'"):
        get_probe("nope")


def _harbor_cfg(root: Path, **over):
    data = {
        "name": "exp",
        "root": "..",
        "models": [{"id": "composer-2.5"}],
        "suites": [{"id": "tb", "tasks": ["rlf"]}],
        "tiers": ["low", "medium"],
        "variants": {"control": {"dir": "control"}, "treatment": {"dir": "treatment"}},
        "baseline": "control",
        "agent": {"name": "cursor-cli", "plugin": {"included_models": ["composer-2.5"]}},
        "budget": {},
    }
    data.update(over)
    p = root / "experiments" / "e.yaml"
    p.write_text(yaml.safe_dump(data))
    return load_config(p)


def test_config_probe_shorthand_options_and_errors(bench_root):
    cfg = _harbor_cfg(bench_root, probes=["nodelog"])
    assert [p.model_dump() for p in cfg.probes] == [{"name": "nodelog", "options": {}}]
    cfg = _harbor_cfg(bench_root, probes=[{"name": "nodelog", "options": {"out_cap": 1024, "output": False}}])
    assert cfg.probes[0].options == {"out_cap": 1024, "output": False}
    with pytest.raises(Exception, match="unknown probe 'nope'"):
        _harbor_cfg(bench_root, probes=["nope"])
    with pytest.raises(Exception, match="unknown option 'bogus'"):
        _harbor_cfg(bench_root, probes=[{"name": "nodelog", "options": {"bogus": 1}}])
    with pytest.raises(Exception, match="out_cap must be a non-negative integer"):
        _harbor_cfg(bench_root, probes=[{"name": "nodelog", "options": {"out_cap": -1}}])
    assert validate_probes([{"name": "nodelog"}, {"name": "nodelog"}]) == ["probe 'nodelog' listed twice"]


def test_probe_less_config_hash_is_unchanged(bench_root):
    cfg = _harbor_cfg(bench_root)
    assert "probes" not in cfg.canonical_dict()
    with_probe = _harbor_cfg(bench_root, probes=["nodelog"])
    assert with_probe.canonical_dict()["probes"] == [{"name": "nodelog", "options": {}}]
    assert with_probe.config_hash() != cfg.config_hash()


def test_plan_passes_probes_to_every_variant(bench_root):
    trials, _ = plan(_harbor_cfg(bench_root, probes=["nodelog"]))
    assert {t.spec.variant for t in trials} == {"control", "treatment"}
    assert all(t.ctx.probes == [{"name": "nodelog", "options": {}}] for t in trials)


# --- NODE_OPTIONS composition ----------------------------------------------------------------------


def test_prepend_node_options_keeps_existing_and_is_idempotent():
    flag = "--require /p/nodelog.cjs"
    assert prepend_node_options(flag, None) == flag
    assert prepend_node_options(flag, "") == flag
    assert prepend_node_options(flag, "--require /opt/x.cjs") == f"{flag} --require /opt/x.cjs"
    assert prepend_node_options(flag, f"{flag} --max-old-space-size=4096") == f"{flag} --max-old-space-size=4096"


def test_local_env_preserves_node_options_and_knobs(tmp_path):
    env = local_env(
        [{"name": "nodelog", "options": {"out_cap": 10, "output": False}}],
        {"NODE_OPTIONS": "--require /opt/other.cjs", "PATH": "/bin"},
        tmp_path,
    )
    assert env["NODE_OPTIONS"] == f"--require {LOGGER} --require /opt/other.cjs"
    assert env["NODELOG_DIR"] == str(tmp_path / "nodelog")
    assert env["NODELOG_OUT_CAP"] == "10" and env["NODELOG_OUTPUT"] == "0"
    assert env["PATH"] == "/bin"
    assert (tmp_path / "nodelog").is_dir()


# --- Harbor injection --------------------------------------------------------------------------------


def _harbor_cmd(bench_root: Path, variant: str, **over) -> tuple[list[str], object]:
    trials, _ = plan(_harbor_cfg(bench_root, **over))
    p = next(t for t in trials if t.spec.variant == variant)
    b = get_backend("harbor", p.ctx.root)
    b.prepare_run(p.spec, p.ctx)
    return b.build_command(p.spec, p.ctx), p


def _ae(cmd: list[str]) -> dict[str, str]:
    return dict(cmd[i + 1].split("=", 1) for i, a in enumerate(cmd) if a == "--ae")


def test_harbor_without_probes_adds_nothing(bench_root):
    cmd, _ = _harbor_cmd(bench_root, "control")
    assert "--mounts" not in cmd
    assert "NODELOG_DIR" not in _ae(cmd)


def test_harbor_injects_env_and_readonly_mount(bench_root):
    d = bench_root / "work" / "variants" / "tb" / "treatment" / "rlf"
    (d / "environment" / "Dockerfile").write_text('FROM node:20\nENV NODE_OPTIONS="--require /opt/addon/preload.cjs"\n')
    cmd, p = _harbor_cmd(bench_root, "treatment", probes=["nodelog"])
    env = _ae(cmd)
    assert env["NODELOG_DIR"] == "/logs/agent/nodelog"
    # the image's NODE_OPTIONS is kept after the logger (--ae replaces the container value)
    assert env["NODE_OPTIONS"] == "--require /opt/primase/probes/nodelog/nodelog.cjs --require /opt/addon/preload.cjs"
    assert env["CURSOR_EMIT_MODEL_CALL_USAGE"] == "1"  # plugin env still there
    mounts = json.loads(cmd[cmd.index("--mounts") + 1])
    assert len(mounts) == 1 and mounts[0]["target"] == "/opt/primase/probes/nodelog" and mounts[0]["read_only"]
    staged = Path(mounts[0]["source"]) / "nodelog.cjs"
    assert staged.read_bytes() == Path(LOGGER).read_bytes()
    assert (p.ctx.jobs_dir / ".probes") in staged.parents
    # the verifier is untouched: nothing probe-related is written into the task
    toml = tomllib.loads((p.ctx.task_dir / "task.toml").read_text())
    assert "NODE_OPTIONS" not in json.dumps(toml)
    # control arm: same logger, empty base
    cmd_c, _ = _harbor_cmd(bench_root, "control", probes=["nodelog"])
    assert _ae(cmd_c)["NODE_OPTIONS"] == "--require /opt/primase/probes/nodelog/nodelog.cjs"


def test_harbor_base_node_options_from_task_env_and_image(bench_root, monkeypatch):
    d = bench_root / "work" / "variants" / "tb" / "treatment" / "rlf"
    (d / "task.toml").write_text(
        '[agent]\ntimeout_sec = 100.0\n[environment]\ndocker_image = "img:1"\n[environment.env]\nFOO = "${HOST_FOO}"\n'
    )
    calls: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(argv, *a, **kw):
        if argv[:3] == ["docker", "image", "inspect"]:
            calls.append(list(argv))
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(["PATH=/bin", "NODE_OPTIONS=--require /img.cjs"]), ""
            )
        return real_run(argv, *a, **kw)

    monkeypatch.setattr("primase.backends.harbor.subprocess.run", fake_run)
    cmd, _ = _harbor_cmd(bench_root, "treatment", probes=["nodelog"])
    assert _ae(cmd)["NODE_OPTIONS"].endswith(" --require /img.cjs")
    assert any(c[-1] == "img:1" for c in calls)
    # task.toml [environment.env] wins over the image ENV
    (d / "task.toml").write_text(
        '[agent]\ntimeout_sec = 100.0\n[environment]\ndocker_image = "img:1"\n[environment.env]\nNODE_OPTIONS = "--x"\n'
    )
    cmd, _ = _harbor_cmd(bench_root, "treatment", probes=["nodelog"])
    assert _ae(cmd)["NODE_OPTIONS"] == "--require /opt/primase/probes/nodelog/nodelog.cjs --x"
    # explicit override
    cmd, _ = _harbor_cmd(bench_root, "treatment", probes=[{"name": "nodelog", "options": {"node_options": "--y"}}])
    assert _ae(cmd)["NODE_OPTIONS"] == "--require /opt/primase/probes/nodelog/nodelog.cjs --y"


def test_validate_probe_support_per_backend(bench_root):
    trials, _ = plan(_harbor_cfg(bench_root, probes=["nodelog"], extra_args={"harbor": ["--mounts", "[]"]}))
    p = trials[0]
    v = get_backend("harbor", p.ctx.root).validate(p.spec, p.ctx)
    assert not v.ok and any("drop --mounts" in m for m in v.messages)
    assert any(m.startswith("probes=nodelog") for m in v.messages)
    v = get_backend("pier", p.ctx.root).validate(p.spec, p.ctx)
    assert not v.ok and any("not supported by the pier backend" in m for m in v.messages)


# --- nodelog.cjs runtime ---------------------------------------------------------------------------


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "NODE_OPTIONS" and not k.startswith(("NODELOG", "AGENTIC_NODE"))}
    env.update(extra)
    return env


def _node(args: list[str], logdir: Path | str | None = None, **extra: str) -> subprocess.CompletedProcess[bytes]:
    env = _clean_env(**extra)
    if logdir is not None:
        env.update({"NODE_OPTIONS": f"--require {LOGGER}", "NODELOG_DIR": str(logdir)})
    assert NODE
    return subprocess.run([NODE, *args], env=env, capture_output=True, timeout=60)


def _records(d: Path) -> list[dict]:
    return [json.loads(line) for line in (d / "calls.jsonl").read_text().splitlines()]


SCRIPT = "process.stdout.write('out-1\\n'); console.error('err-1'); console.log('out-2', Buffer.from('é').toString());"


@needs_node
@pytest.mark.parametrize("tail", ["", "process.exitCode = 3;", "process.exit(5);"])
def test_nodelog_output_and_exit_code_identical(tmp_path, tail):
    raw = _node(["-e", SCRIPT + tail])
    logged = _node(["-e", SCRIPT + tail], tmp_path)
    assert (logged.stdout, logged.stderr, logged.returncode) == (raw.stdout, raw.stderr, raw.returncode)
    start, end = _records(tmp_path)
    assert start["ev"] == "start" and end["ev"] == "end"
    for k in ("pid", "ppid", "ts", "cwd", "execPath", "argv", "execArgv", "isTTY", "NODE_OPTIONS"):
        assert k in start
    assert end["exitCode"] == raw.returncode
    assert end["stdoutBytes"] == len(raw.stdout) and end["stderrBytes"] == len(raw.stderr)
    assert (tmp_path / end["outFile"]).read_text() == "out-1\nerr-1\nout-2 é\n"


@needs_node
def test_nodelog_disabled_without_dir_or_with_flag(tmp_path):
    assert _node(["-e", SCRIPT], NODE_OPTIONS=f"--require {LOGGER}").returncode == 0
    assert _node(["-e", SCRIPT], tmp_path, NODELOG="0").returncode == 0
    assert list(tmp_path.iterdir()) == []


@needs_node
def test_nodelog_links_children_and_skips_worker_threads(tmp_path):
    code = (
        "const { execFileSync } = require('node:child_process');"
        "const { Worker } = require('node:worker_threads');"
        "execFileSync(process.execPath, ['-e', 'process.stdout.write(\"kid\\\\n\")'], { stdio: 'inherit' });"
        "new Worker('1', { eval: true }).on('exit', () => console.log('done'));"
    )
    r = _node(["-e", code], tmp_path)
    assert r.returncode == 0, r.stderr
    assert r.stdout == b"kid\ndone\n"
    root, kid = [x for x in _records(tmp_path) if x["ev"] == "start"]
    assert (root["parent"], root["depth"]) == (None, 0)
    assert (kid["parent"], kid["depth"]) == (root["id"], 1)


@needs_node
def test_nodelog_head_tail_cap_and_true_byte_count(tmp_path):
    r = _node(
        ["-e", "process.stdout.write('A'.repeat(1000) + 'B'.repeat(300000) + 'C'.repeat(1000))"],
        tmp_path,
        NODELOG_OUT_CAP="2048",
    )
    assert len(r.stdout) == 302000
    end = next(x for x in _records(tmp_path) if x["ev"] == "end")
    assert end["stdoutBytes"] == 302000 and end["truncated"] is True
    text = (tmp_path / end["outFile"]).read_text()
    assert text.startswith("A" * 1000 + "B" * 1048) and text.endswith("B" * 1048 + "C" * 1000)
    assert "[nodelog: 297904 bytes omitted]" in text


@needs_node
def test_nodelog_total_budget_keeps_counts_only(tmp_path):
    _node(["-e", "console.log('x'.repeat(5000))"], tmp_path, NODELOG_MAX_BYTES="1000")
    end = next(x for x in _records(tmp_path) if x["ev"] == "end")
    assert (end["outFile"], end["outDropped"], end["stdoutBytes"]) == (None, "max_bytes", 5001)


@needs_node
def test_nodelog_skips_agent_cli_processes(tmp_path):
    _node(["-e", "1", "--", "--output-format", "stream-json"], tmp_path)
    fake = tmp_path / "x" / "cursor-agent" / "versions" / "1"
    fake.mkdir(parents=True)
    (fake / "index.js").write_text("console.log(1)")
    logdir = tmp_path / "log"
    _node([str(fake / "index.js")], logdir)
    assert not (tmp_path / "calls.jsonl").exists() and not (logdir / "calls.jsonl").exists()


@needs_node
def test_nodelog_unwritable_dir_is_silent(tmp_path):
    raw = _node(["-e", SCRIPT + "process.exitCode = 4"])
    r = _node(["-e", SCRIPT + "process.exitCode = 4"], "/dev/null/nope")
    assert (r.stdout, r.stderr, r.returncode) == (raw.stdout, raw.stderr, 4)


@needs_node
def test_nodelog_uncaught_exception_recorded_unchanged(tmp_path):
    raw = _node(["-e", "throw new Error('boom')"])
    r = _node(["-e", "throw new Error('boom')"], tmp_path)
    assert (r.returncode, r.stderr) == (raw.returncode, raw.stderr)
    end = next(x for x in _records(tmp_path) if x["ev"] == "end")
    assert "boom" in end["uncaught"]


# --- summarize / collect / report ----------------------------------------------------------------


def _write_calls(d: Path, records: list[dict]) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / "calls.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))


CALLS = [
    {"ev": "start", "id": "1", "parent": None, "argv": ["node", "/usr/lib/node_modules/npm/bin/npx-cli.js", "vitest"]},
    {"ev": "start", "id": "2", "parent": "1", "argv": ["node", "/app/node_modules/vitest/vitest.mjs", "run"]},
    {"ev": "start", "id": "3", "parent": "2", "argv": ["node", "/app/node_modules/vitest/dist/workers/forks.js"]},
    {"ev": "end", "id": "2", "exitCode": 1, "durMs": 900, "stdoutBytes": 2000, "stderrBytes": 100},
    {"ev": "end", "id": "1", "exitCode": 1, "durMs": 1000, "stdoutBytes": 0, "stderrBytes": 0},
    {"ev": "start", "id": "4", "parent": "gone", "argv": ["node"], "execArgv": ["-e", "1"]},
    {"ev": "end", "id": "4", "exitCode": 0, "durMs": 5, "stdoutBytes": 3, "stderrBytes": 0, "truncated": True},
    "not json",
]


def test_command_labels():
    assert command_label({"argv": ["node", "/x/npm/bin/npx-cli.js", "-y", "jest"]}) == "npx jest"
    assert command_label({"argv": ["node", "/usr/bin/npm", "run", "t"]}) == "npm run"
    assert command_label({"argv": ["n", "/a/node_modules/.pnpm/v@1/node_modules/@scope/pkg/bin/x.js"]}) == (
        "@scope/pkg:bin/x.js"
    )
    assert command_label({"argv": ["n", "/app/src/main.js"], "cwd": "/app"}) == "src/main.js"
    assert command_label({"argv": ["n"], "execArgv": ["--test"]}) == "node --test"


def test_summarize_calls(tmp_path):
    d = tmp_path / "nodelog"
    d.mkdir()
    (d / "calls.jsonl").write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in CALLS) + "\n")
    s = summarize_calls(d / "calls.jsonl")
    assert (s["invocations"], s["roots"], s["children"], s["unfinished"], s["nonzero_exit"]) == (4, 2, 2, 1, 2)
    assert (s["stdout_bytes"], s["stderr_bytes"], s["root_stdout_bytes"], s["root_wall_ms"]) == (2003, 100, 3, 1005)
    assert s["truncated"] == 1
    assert s["by_command"]["npx vitest"] == {
        "count": 1,
        "roots": 1,
        "nonzero_exit": 1,
        "unfinished": 0,
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "dur_ms": 1000.0,
    }
    assert s["by_command"]["vitest:dist/workers/forks.js"]["unfinished"] == 1


def _trial(tmp_path: Path, name: str, with_probe: bool) -> Path:
    t = tmp_path / "job" / f"task__{name}"
    (t / "agent").mkdir(parents=True)
    (t / "result.json").write_text(json.dumps({"task_name": "task", "verifier_result": {"rewards": {"reward": 1}}}))
    if with_probe:
        _write_calls(t / "agent" / "nodelog", [r for r in CALLS if isinstance(r, dict)])
    return t


def test_collect_report_with_and_without_probe_data(tmp_path):
    plain = collect_trial(_trial(tmp_path, "a", False), "harbor")
    assert plain.probes is None
    assert collect_probes(tmp_path / "job" / "task__a" / "agent") is None
    probed = collect_trial(_trial(tmp_path, "b", True), "harbor")
    assert probed.probes and probed.probes["nodelog"]["invocations"] == 4
    assert probed.probes["nodelog"]["out_files"] == 0

    base = {"suite": "s", "model": "m", "task": "task", "trial_index": 1}
    rows_plain = [plain.model_copy(update={**base, "variant": v}) for v in ("control", "x")]
    md_plain = markdown(rows_plain, "t", baseline="control")
    assert "nodelog" not in md_plain and report_lines(rows_plain) == []
    rows = [probed.model_copy(update={**base, "variant": v}) for v in ("control", "x")]
    md = markdown(rows, "t", baseline="control")
    assert "## Node processes (nodelog probe" in md
    assert md.index("## Node processes") < md.index("## Pass rate")
    assert "| s | m | control | 1 | 4 | 2 | 2 | 1 | 2 |" in md
    assert "`npx vitest` 1" in md
    # CSV round trip keeps the probe dict
    path = write_csv(rows, tmp_path / "t.csv")
    import csv

    with path.open() as f:
        back = [row_from_csv(r) for r in csv.DictReader(f)]
    assert back[0].probes == rows[0].probes


def test_cli_probe_list_and_summary(tmp_path, capsys):
    assert cli_main(["probe"]) == 0
    assert "nodelog" in capsys.readouterr().out
    _trial(tmp_path, "b", True)
    assert cli_main(["probe", "nodelog", str(tmp_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert next(iter(out.values()))["invocations"] == 4
    assert cli_main(["probe", "nodelog", str(tmp_path / "job" / "task__b" / "agent")]) == 0
    capsys.readouterr()
    assert cli_main(["probe", "nodelog", str(tmp_path / "none")]) == 1
    assert cli_main(["probe", "nope"]) == 2


# --- local backend end to end ----------------------------------------------------------------------


@needs_node
def test_local_backend_nodelog_end_to_end(tmp_path):
    root = tmp_path / "bench"
    task = root / "work" / "variants" / "web" / "shared" / "t1"
    (task / "tests").mkdir(parents=True)
    (root / "experiments").mkdir(parents=True)
    (root / "suites.json").write_text(json.dumps({"suites": [{"id": "web", "runner": "local", "tasks": {"t1": {}}}]}))
    (task / "task.toml").write_text("[agent]\ntimeout_sec = 30.0\n[verifier]\ntimeout_sec = 30.0\n")
    (task / "instruction.md").write_text("do it\n")
    (task / "tests" / "test.sh").write_text('echo 1 > "$PRIMASE_VERIFIER_DIR/reward.txt"\n')
    # fake agent: records the env it saw, then runs node (which spawns a child node)
    agent = (
        'printf "%s\\n" "$NODELOG_DIR" "$NODE_OPTIONS" > seen.txt; '
        f"\"{NODE}\" -e \"require('child_process').execFileSync(process.execPath, ['-e', '1']); console.log(42)\""
    )
    data = {
        "name": "probe-local",
        "root": "..",
        "agent": {"name": "claude-code", "kwargs": {"local_command": ["bash", "-c", agent]}},
        "models": [{"id": "fake", "provider_prefix": "anthropic"}],
        "suites": [{"id": "web"}],
        "variants": {"a": {"dir": "shared", "env": {"NODE_OPTIONS": "--max-old-space-size=512"}}},
        "budget": {"stop_on_billed_cost": False},
        "probes": ["nodelog"],
    }
    (root / "experiments" / "e.yaml").write_text(yaml.safe_dump(data))
    cfg = load_config(root / "experiments" / "e.yaml")
    trials, _ = plan(cfg)
    orch = Orchestrator(cfg, SecretStore.load([], None, environ={}))
    for _p, v in orch.validate(trials):
        assert v.ok, v.messages
    rows, _abort = orch.run(trials)
    (row,) = rows
    assert isinstance(row, TrialResult)
    trial = Path(row.trial_dir or "")
    ws = Path(json.loads((trial / "result.json").read_text())["workspace"])
    nodelog_dir, node_options = (ws / "seen.txt").read_text().splitlines()
    # the agent's NODELOG_DIR is a scratch dir: it never learns the trial path
    assert str(trial) not in nodelog_dir and "primase-probe-" in nodelog_dir
    assert node_options == f"--require {LOGGER} --max-old-space-size=512"
    assert not Path(nodelog_dir).exists()  # moved into the trial afterwards
    assert (trial / "agent" / "nodelog" / "calls.jsonl").is_file()
    assert row.probes and row.probes["nodelog"]["invocations"] == 2
    assert row.probes["nodelog"]["roots"] == 1 and row.probes["nodelog"]["root_stdout_bytes"] == 3
