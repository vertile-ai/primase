"""Pluggable probe registry (observe-only trial instrumentation).

Built-in: ``nodelog`` (every Node.js process of the agent phase). Third-party packages register
via the ``primase.probes`` entry-point group::

    [project.entry-points."primase.probes"]
    my-probe = "mypkg.probe:MyProbe"

Experiment YAML::

    probes: [nodelog]
    # or, with options
    probes:
      - name: nodelog
        options: {out_cap: 65536, node_options: auto}
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

from ..schema import TrialResult
from .base import HARBOR_AGENT_DIR, HARBOR_PROBE_ROOT, HarborInjection, Probe
from .nodelog import NodelogProbe, prepend_node_options, summarize_calls

_REGISTRY: dict[str, Probe] | None = None


def _builtins() -> dict[str, Probe]:
    return {"nodelog": NodelogProbe()}


def _entry_point_probes() -> dict[str, Probe]:
    found: dict[str, Probe] = {}
    try:
        eps = entry_points(group="primase.probes")
    except Exception:  # noqa: BLE001
        return found
    for ep in eps:
        try:
            obj = ep.load()
            probe = obj() if isinstance(obj, type) else obj
            found[probe.name] = probe
        except Exception:  # noqa: BLE001
            continue
    return found


def get_registry() -> dict[str, Probe]:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = {**_builtins(), **_entry_point_probes()}
    return _REGISTRY


def register_probe(probe: Probe) -> None:
    """Programmatic registration (tests, in-process plugins)."""
    get_registry()[probe.name] = probe


def reset_registry() -> None:
    global _REGISTRY
    _REGISTRY = None


def list_probes() -> list[str]:
    return sorted(get_registry())


def get_probe(name: str) -> Probe:
    try:
        return get_registry()[name]
    except KeyError:
        raise KeyError(f"unknown probe {name!r} (known: {', '.join(list_probes())})") from None


def _specs(probes: list[dict[str, Any]]) -> list[tuple[Probe, dict[str, Any]]]:
    return [(get_probe(p["name"]), dict(p.get("options") or {})) for p in probes]


# --- backend helpers ----------------------------------------------------------------------------


def local_env(probes: list[dict[str, Any]], env: Mapping[str, str], scratch: Path) -> dict[str, str]:
    """Agent env with every probe's overrides applied in order (later probes see earlier ones)."""
    out = dict(env)
    for probe, options in _specs(probes):
        d = scratch / probe.artifact_dir
        d.mkdir(parents=True, exist_ok=True)
        out.update(probe.local_env(d, out, options))
    return out


def local_finalize(probes: list[dict[str, Any]], scratch: Path, agent_dir: Path) -> None:
    """Move each probe's scratch output into ``<trial>/agent/<artifact_dir>`` and drop the scratch dir."""
    for probe, _options in _specs(probes):
        src = scratch / probe.artifact_dir
        if src.is_dir():
            dest = agent_dir / probe.artifact_dir
            if dest.exists():
                shutil.rmtree(dest)
            shutil.move(str(src), str(dest))
    shutil.rmtree(scratch, ignore_errors=True)


def harbor_args(probes: list[dict[str, Any]], stage_dir: Path, container_env: Mapping[str, str]) -> list[str]:
    """``--ae K=V`` and one ``--mounts <json>`` for all probes (Harbor takes a single --mounts array)."""
    env: dict[str, str] = {}
    mounts: list[dict[str, Any]] = []
    known = dict(container_env)
    for probe, options in _specs(probes):
        inj = probe.harbor(stage_dir, known, options)
        env.update(inj.env)
        known.update(inj.env)
        mounts.extend(inj.mounts)
    args: list[str] = []
    for k, v in env.items():
        args += ["--ae", f"{k}={v}"]
    if mounts:
        args += ["--mounts", json.dumps(mounts, separators=(",", ":"))]
    return args


def validate_probes(probes: list[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    for p in probes:
        name = p.get("name", "")
        if name in seen:
            problems.append(f"probe {name!r} listed twice")
        seen.add(name)
        try:
            probe = get_probe(name)
        except KeyError as e:
            problems.append(str(e.args[0]))
            continue
        problems += probe.validate_options(dict(p.get("options") or {}))
    return problems


# --- collection & reporting ---------------------------------------------------------------------


def collect_probes(agent_dir: Path) -> dict[str, Any] | None:
    """Summaries of every registered probe that left artifacts under ``agent_dir`` (``None`` if none)."""
    out: dict[str, Any] = {}
    for name, probe in sorted(get_registry().items()):
        d = Path(agent_dir) / probe.artifact_dir
        if not d.is_dir():
            continue
        try:
            data = probe.collect(d)
        except Exception as e:  # noqa: BLE001
            data = {"error": f"{type(e).__name__}: {e}"[:300]}
        if data is not None:
            out[name] = data
    return out or None


def report_lines(rows: list[TrialResult]) -> list[str]:
    """Markdown sections for every probe with data in ``rows`` (empty when no row has probe data)."""
    lines: list[str] = []
    names = sorted({n for r in rows for n in (r.probes or {})})
    for name in names:
        try:
            probe = get_probe(name)
        except KeyError:
            continue
        with_data = [r for r in rows if r.probes and name in r.probes]
        lines += probe.report(with_data)
    return lines


__all__ = [
    "HARBOR_AGENT_DIR",
    "HARBOR_PROBE_ROOT",
    "HarborInjection",
    "NodelogProbe",
    "Probe",
    "collect_probes",
    "get_probe",
    "get_registry",
    "harbor_args",
    "list_probes",
    "local_env",
    "local_finalize",
    "prepend_node_options",
    "register_probe",
    "report_lines",
    "reset_registry",
    "summarize_calls",
    "validate_probes",
]
