"""``nodelog`` probe: log every Node.js process the agent phase starts.

Mechanism: ``NODE_OPTIONS="--require <nodelog.cjs> <existing NODE_OPTIONS>"`` plus
``NODELOG_DIR``. Every Node process (npm, npx, test runners, their forked workers) inherits it.
The logger is observe-only (see ``assets/nodelog.cjs``): it never prints, never changes exit
codes, never patches ``fs``; measured overhead is ~1-2 ms per Node process.

Placement:

* local backend: logger loaded from the installed package; output goes to a scratch dir outside
  the trial dir (the agent never learns the trial path) and is moved to ``<trial>/agent/nodelog``.
* Harbor: the logger is staged under ``<jobs>/.probes/nodelog-<sha>/`` and bind-mounted read-only
  at ``/opt/primase/probes/nodelog``; ``--ae`` sets ``NODELOG_DIR=/logs/agent/nodelog`` (the trial's
  agent dir) and ``NODE_OPTIONS`` for the agent setup/run execs only, never for the verifier.
  ``--ae`` replaces the container's ``NODE_OPTIONS``, so the existing value (image ``ENV`` or
  ``[environment.env]``) is resolved up front and kept after the logger. Override with
  ``options.node_options: "<flags>"`` when it cannot be detected.

Artifacts: ``calls.jsonl`` (``start``/``end`` record per process) and ``out/<id>.txt`` (first and
last ``out_cap`` bytes of each process's stdout+stderr).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import statistics
import tempfile
from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
from typing import Any

from ..schema import TrialResult
from .base import HARBOR_AGENT_DIR, HARBOR_PROBE_ROOT, HarborInjection, Probe

ASSET = "nodelog.cjs"
CALLS = "calls.jsonl"
TOP_COMMANDS = 15
_EMPTY_COMMAND: dict[str, Any] = {
    "count": 0,
    "roots": 0,
    "nonzero_exit": 0,
    "unfinished": 0,
    "stdout_bytes": 0,
    "stderr_bytes": 0,
    "dur_ms": 0.0,
}

#: option name -> logger env var
_KNOBS = {
    "out_cap": "NODELOG_OUT_CAP",
    "max_bytes": "NODELOG_MAX_BYTES",
    "output": "NODELOG_OUTPUT",
    "skip": "NODELOG_SKIP",
}


def asset_bytes() -> bytes:
    return (files("primase.probes") / "assets" / ASSET).read_bytes()


def asset_path() -> Path:
    """On-disk path of the packaged logger (copied to a temp file if the package is not on disk)."""
    res = files("primase.probes") / "assets" / ASSET
    if isinstance(res, Path) and res.is_file():
        return res
    data = res.read_bytes()
    out = Path(tempfile.gettempdir()) / f"primase-nodelog-{hashlib.sha256(data).hexdigest()[:12]}.cjs"
    if not out.exists():
        out.write_bytes(data)
    return out


def _require_flag(path: str) -> str:
    return f'--require "{path}"' if any(c.isspace() for c in path) else f"--require {path}"


def prepend_node_options(flag: str, existing: str | None) -> str:
    """``flag`` first, then the existing NODE_OPTIONS unchanged (idempotent)."""
    existing = (existing or "").strip()
    if flag in existing:
        return existing
    return f"{flag} {existing}".strip()


def _knob_env(options: Mapping[str, Any]) -> dict[str, str]:
    env: dict[str, str] = {}
    for key, var in _KNOBS.items():
        if key not in options:
            continue
        v = options[key]
        env[var] = ("1" if v else "0") if isinstance(v, bool) else str(v)
    return env


class NodelogProbe(Probe):
    name = "nodelog"
    description = "every Node.js process of the agent phase: argv, exit code, duration, stdout/stderr bytes"

    def validate_options(self, options: Mapping[str, Any]) -> list[str]:
        problems: list[str] = []
        allowed = set(_KNOBS) | {"node_options"}
        for k in sorted(set(options) - allowed):
            problems.append(f"probe 'nodelog': unknown option {k!r} (allowed: {', '.join(sorted(allowed))})")
        for k in ("out_cap", "max_bytes"):
            if k in options and (isinstance(options[k], bool) or not isinstance(options[k], int) or options[k] < 0):
                problems.append(f"probe 'nodelog': {k} must be a non-negative integer")
        if "output" in options and not isinstance(options["output"], bool):
            problems.append("probe 'nodelog': output must be true/false")
        for k in ("skip", "node_options"):
            if k in options and not isinstance(options[k], str):
                problems.append(f"probe 'nodelog': {k} must be a string")
        return problems

    def local_env(self, out_dir: Path, env: Mapping[str, str], options: Mapping[str, Any]) -> dict[str, str]:
        flag = _require_flag(str(asset_path()))
        return {
            "NODELOG_DIR": str(out_dir),
            "NODE_OPTIONS": prepend_node_options(flag, env.get("NODE_OPTIONS")),
            **_knob_env(options),
        }

    def stage(self, stage_dir: Path) -> Path:
        """Copy the logger into a content-addressed host dir (idempotent); returns that dir."""
        data = asset_bytes()
        d = Path(stage_dir) / f"nodelog-{hashlib.sha256(data).hexdigest()[:12]}"
        target = d / ASSET
        if not (target.is_file() and target.read_bytes() == data):
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / f".{ASSET}.{os.getpid()}"
            tmp.write_bytes(data)
            tmp.replace(target)
        d.chmod(0o755)
        target.chmod(0o644)
        return d.resolve()

    def harbor(self, stage_dir: Path, container_env: Mapping[str, str], options: Mapping[str, Any]) -> HarborInjection:
        src = self.stage(stage_dir)
        mount_point = f"{HARBOR_PROBE_ROOT}/{self.name}"
        base_opt = options.get("node_options", "auto")
        base = container_env.get("NODE_OPTIONS", "") if base_opt == "auto" else str(base_opt)
        env = {
            "NODELOG_DIR": f"{HARBOR_AGENT_DIR}/{self.artifact_dir}",
            "NODE_OPTIONS": prepend_node_options(_require_flag(f"{mount_point}/{ASSET}"), base),
            **_knob_env(options),
        }
        return HarborInjection(
            env=env,
            mounts=[{"type": "bind", "source": str(src), "target": mount_point, "read_only": True}],
            notes=[f"nodelog: NODE_OPTIONS={env['NODE_OPTIONS']!r}"],
        )

    def collect(self, artifact_dir: Path) -> dict[str, Any] | None:
        calls = Path(artifact_dir) / CALLS
        if not calls.is_file():
            return None
        summary = summarize_calls(calls)
        out = Path(artifact_dir) / "out"
        summary["out_files"] = sum(1 for _ in out.iterdir()) if out.is_dir() else 0
        return summary

    def report(self, rows: list[TrialResult]) -> list[str]:
        arms: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for r in rows:
            data = (r.probes or {}).get(self.name)
            if isinstance(data, dict) and "invocations" in data:
                arms.setdefault((r.suite or "?", r.model or "?", r.variant or "?"), []).append(data)
        if not arms:
            return []

        def med(ds: list[dict[str, Any]], key: str) -> str:
            v = statistics.median(float(d.get(key) or 0) for d in ds)
            return f"{v:,.0f}" if v >= 10 or v == int(v) else f"{v:,.1f}"

        lines = [
            "## Node processes (nodelog probe, medians per trial)",
            "",
            "| suite | model | variant | trials | node procs | root | child | unfinished | exit≠0 | "
            "stdout+stderr KiB | root wall s |",
            "|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        cmds: dict[str, dict[str, int]] = {}
        for (suite, model, variant), ds in sorted(arms.items()):
            kib = statistics.median(((d.get("stdout_bytes") or 0) + (d.get("stderr_bytes") or 0)) / 1024 for d in ds)
            wall = statistics.median((d.get("root_wall_ms") or 0) / 1000 for d in ds)
            lines.append(
                f"| {suite} | {model} | {variant} | {len(ds)} | {med(ds, 'invocations')} | {med(ds, 'roots')} | "
                f"{med(ds, 'children')} | {med(ds, 'unfinished')} | {med(ds, 'nonzero_exit')} | "
                f"{kib:,.1f} | {wall:,.1f} |"
            )
            agg = cmds.setdefault(variant, {})
            for c in ds:
                for name, st in (c.get("by_command") or {}).items():
                    agg[name] = agg.get(name, 0) + int(st.get("count") or 0)
        lines += ["", "Top Node commands (processes, summed over trials):", ""]
        for variant, agg in sorted(cmds.items()):
            top = sorted(agg.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
            lines.append(f"- **{variant}**: " + (", ".join(f"`{k}` {n}" for k, n in top) or "–"))
        lines.append("")
        return lines


# --- summarizer (shared by collect and `primase probe nodelog`) ---------------------------------


def command_label(start: Mapping[str, Any]) -> str:
    """Stable label for what a process ran: ``npx vitest``, ``vitest:vitest.mjs``, ``node -e``, a script path."""
    argv = list(start.get("argv") or [])
    exec_argv = list(start.get("execArgv") or [])
    if len(argv) < 2:
        for flag in ("-e", "--eval", "-p", "--print"):
            if flag in exec_argv:
                return f"node {flag}"
        return "node --test" if "--test" in exec_argv else "node"
    script = str(argv[1]).replace("\\", "/")
    base = script.rsplit("/", 1)[-1]
    for ext in (".js", ".cjs", ".mjs"):
        if base.endswith(ext):
            base = base[: -len(ext)]
    if base in ("npm", "npx", "npm-cli", "npx-cli"):
        name = base.replace("-cli", "")
        sub = next((a for a in argv[2:] if not str(a).startswith("-")), None)
        return f"{name} {sub}" if sub else name
    if "node_modules/" in script:
        rest = script.rsplit("node_modules/", 1)[1]
        parts = rest.split("/")
        n = 2 if parts[0].startswith("@") and len(parts) > 2 else 1
        return f"{'/'.join(parts[:n])}:{'/'.join(parts[n:])}"
    cwd = str(start.get("cwd") or "").replace("\\", "/").rstrip("/")
    if cwd and script.startswith(cwd + "/"):
        return script[len(cwd) + 1 :]
    return script


def summarize_calls(calls: Path) -> dict[str, Any]:
    """Aggregate a ``calls.jsonl``: counts, root/child split, bytes, and a per-command breakdown."""
    starts: dict[str, dict[str, Any]] = {}
    ends: dict[str, dict[str, Any]] = {}
    for line in Path(calls).read_text(errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or "id" not in rec:
            continue
        if rec.get("ev") == "start":
            starts[str(rec["id"])] = rec
        elif rec.get("ev") == "end":
            ends[str(rec["id"])] = rec
    s: dict[str, Any] = {
        "invocations": len(starts),
        "roots": 0,
        "children": 0,
        "unfinished": 0,
        "nonzero_exit": 0,
        "truncated": 0,
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "root_stdout_bytes": 0,
        "root_stderr_bytes": 0,
        "root_wall_ms": 0.0,
    }
    by: dict[str, dict[str, Any]] = {}
    for pid, st in starts.items():
        en = ends.get(pid)
        parent = st.get("parent")
        is_root = not parent or str(parent) not in starts
        s["roots" if is_root else "children"] += 1
        c = by.setdefault(command_label(st), dict(_EMPTY_COMMAND))
        c["count"] += 1
        c["roots"] += int(is_root)
        if en is None:
            s["unfinished"] += 1
            c["unfinished"] += 1
            continue
        out_b, err_b = int(en.get("stdoutBytes") or 0), int(en.get("stderrBytes") or 0)
        dur = float(en.get("durMs") or 0)
        if en.get("exitCode"):
            s["nonzero_exit"] += 1
            c["nonzero_exit"] += 1
        s["truncated"] += int(bool(en.get("truncated")))
        s["stdout_bytes"] += out_b
        s["stderr_bytes"] += err_b
        c["stdout_bytes"] += out_b
        c["stderr_bytes"] += err_b
        c["dur_ms"] += dur
        if is_root:
            s["root_stdout_bytes"] += out_b
            s["root_stderr_bytes"] += err_b
            s["root_wall_ms"] += dur
    s["root_wall_ms"] = round(s["root_wall_ms"], 1)
    top = sorted(by.items(), key=lambda kv: (-kv[1]["count"], kv[0]))[:TOP_COMMANDS]
    s["by_command"] = {k: {**v, "dur_ms": round(v["dur_ms"], 1)} for k, v in top}
    s["commands"] = len(by)
    return s


def copy_asset(dest: Path) -> Path:
    """Write the packaged logger to ``dest`` (file path) — for using it outside primase."""
    dest = Path(dest).expanduser()
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(asset_path(), dest)
    return dest
