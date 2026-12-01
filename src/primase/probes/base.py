"""Probe interface: observe-only instrumentation of a trial's agent phase.

A probe is enabled per experiment (``probes: [nodelog]``) and applied identically to every
variant, so it never becomes part of what is being compared. A probe must not change what the
agent sees: no output, no exit-code changes, no extra files in the workspace.

Lifecycle:

* **inject** — the backend asks the probe for the env (and, on Harbor, read-only mounts) the
  agent process needs. Only the agent phase is instrumented; setup scripts and the verifier
  are not.
* **collect** — after the trial, :meth:`Probe.collect` summarizes the probe's artifacts under
  ``<trial>/agent/<artifact_dir>/`` into a JSON-able dict stored in ``TrialResult.probes``.
* **report** — :meth:`Probe.report` renders markdown lines for the summary; called only when
  at least one row carries data for this probe.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..schema import TrialResult

#: Harbor mounts the trial's agent dir here inside the agent container.
HARBOR_AGENT_DIR = "/logs/agent"
#: Read-only mount point for probe assets inside a Harbor container.
HARBOR_PROBE_ROOT = "/opt/primase/probes"


@dataclass
class HarborInjection:
    """What one probe adds to ``harbor run``: agent env (``--ae``) and read-only mounts (``--mounts``)."""

    env: dict[str, str] = field(default_factory=dict)
    mounts: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class Probe(ABC):
    """Base class for probes. Subclasses set :attr:`name` and implement the three hooks."""

    name: str = "base"
    description: str = ""

    @property
    def artifact_dir(self) -> str:
        """Subdirectory of the trial's agent dir that holds this probe's files."""
        return self.name

    def validate_options(self, options: Mapping[str, Any]) -> list[str]:
        """Problems with the YAML ``options`` block (empty = valid)."""
        return [f"probe {self.name!r} takes no options (got {sorted(options)})"] if options else []

    @abstractmethod
    def local_env(self, out_dir: Path, env: Mapping[str, str], options: Mapping[str, Any]) -> dict[str, str]:
        """Env overrides for the agent process on the local backend.

        ``out_dir`` is a scratch dir outside the trial dir (the agent must not learn the trial
        path); the runner moves it to ``<trial>/agent/<artifact_dir>`` after the agent exits.
        ``env`` is the agent's env so far (e.g. to preserve an existing ``NODE_OPTIONS``).
        """

    @abstractmethod
    def harbor(self, stage_dir: Path, container_env: Mapping[str, str], options: Mapping[str, Any]) -> HarborInjection:
        """Injection for Harbor. ``stage_dir`` is a host dir for assets to mount; ``container_env`` is
        the agent container's env as far as it is known before the run (image + task.toml)."""

    @abstractmethod
    def collect(self, artifact_dir: Path) -> dict[str, Any] | None:
        """Summarize ``<trial>/agent/<artifact_dir>``; ``None`` when there is nothing to report."""

    def report(self, rows: list[TrialResult]) -> list[str]:
        """Markdown lines for the summary (rows already filtered to those with data for this probe)."""
        return []
