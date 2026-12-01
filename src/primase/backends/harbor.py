from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path

from ..registry import read_task_toml
from ..schema import TrialSpec
from ..toml_edit import get_table_key, set_table_key
from .base import Backend, RunContext, Validation

_DOCKERFILE_ENV = re.compile(r"^\s*ENV\s+(.+)$", re.IGNORECASE)


def _dockerfile_env(text: str) -> dict[str, str]:
    """Best-effort ``ENV`` values from a Dockerfile (``ENV K=V ...`` and legacy ``ENV K V``)."""
    env: dict[str, str] = {}
    joined = re.sub(r"\\\n", " ", text)
    for line in joined.splitlines():
        m = _DOCKERFILE_ENV.match(line)
        if not m:
            continue
        body = m.group(1).strip()
        try:
            parts = shlex.split(body)
        except ValueError:
            continue
        if parts and "=" in parts[0]:
            for part in parts:
                if "=" in part:
                    k, v = part.split("=", 1)
                    env[k] = v
        elif len(parts) >= 2:
            env[parts[0]] = " ".join(parts[1:])
    return env


def container_env(task_dir: Path) -> tuple[dict[str, str], str]:
    """The agent container's env as far as it is known before the run, and where it came from.

    Precedence like Docker Compose: ``[environment.env]`` in task.toml over the image's ``ENV``
    (``docker image inspect`` for ``docker_image``, else ``environment/Dockerfile``). Values with
    ``${...}`` templates are resolved by Harbor from the host and are skipped here.
    """
    env: dict[str, str] = {}
    sources: list[str] = []
    try:
        table = read_task_toml(task_dir).get("environment") or {}
    except Exception:  # noqa: BLE001
        table = {}
    image = table.get("docker_image")
    if image:
        try:
            out = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{json .Config.Env}}", str(image)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if out.returncode == 0:
                for item in json.loads(out.stdout or "null") or []:
                    k, _, v = str(item).partition("=")
                    env[k] = v
                sources.append(f"image {image}")
            else:
                sources.append(f"image {image} (not local: ENV unknown)")
        except (OSError, ValueError, subprocess.SubprocessError):
            sources.append(f"image {image} (docker unavailable: ENV unknown)")
    elif (task_dir / "environment" / "Dockerfile").is_file():
        env.update(_dockerfile_env((task_dir / "environment" / "Dockerfile").read_text(errors="replace")))
        sources.append("environment/Dockerfile")
    task_env = {k: str(v) for k, v in (table.get("env") or {}).items() if "${" not in str(v)}
    if task_env:
        env.update(task_env)
        sources.append("task.toml [environment.env]")
    return env, ", ".join(sources) or "none"


def _force_open_agent_network(task_toml: str) -> tuple[str, list[str]]:
    """Rewrite task.toml so the *agent* can reach the public internet.

    Verifier network_mode and a separate verifier environment are left as the
    task defined them. If the agent environment baseline is no-network, it is
    also opened so the container actually has a network at start.
    """
    notes: list[str] = []
    text = task_toml
    agent_mode = get_table_key(text, "agent", "network_mode")
    if agent_mode and agent_mode != "public":
        text = set_table_key(text, "agent", "network_mode", "public")
        notes.append(f"agent.network_mode {agent_mode} -> public")
    elif agent_mode is None:
        text = set_table_key(text, "agent", "network_mode", "public")
        notes.append("agent.network_mode set to public")
    env_mode = get_table_key(text, "environment", "network_mode")
    if env_mode and env_mode != "public":
        text = set_table_key(text, "environment", "network_mode", "public")
        notes.append(f"environment.network_mode {env_mode} -> public (agent env baseline)")
    return text, notes


class HarborBackend(Backend):
    """Harbor (`harbor run`). Primary built-in backend.

    When primase ``network=open`` (the default), a per-trial overlay of the task
    directory is used so ``[agent].network_mode`` is forced to ``public``. A
    separate verifier environment keeps the task's own grading network policy.
    Variant ``task_toml`` overrides are applied in the same overlay.
    """

    name = "harbor"
    supports_probes = True

    def validate(self, spec: TrialSpec, ctx: RunContext) -> Validation:
        v = super().validate(spec, ctx)
        if ctx.probes:
            if "--mounts" in ctx.extra_args or "--mounts-json" in ctx.extra_args:
                v.ok = False
                v.messages.append("probes add their own --mounts; drop --mounts from extra_args.harbor")
            env, source = container_env(ctx.task_dir)
            v.messages.append(f"probe base NODE_OPTIONS={env.get('NODE_OPTIONS', '')!r} (from {source})")
        return v

    def build_command(self, spec: TrialSpec, ctx: RunContext) -> list[str]:
        cmd = [
            str(self.binary),
            "run",
            "-e",
            ctx.env,
            "-p",
            str(ctx.task_dir),
            "-a",
            ctx.agent,
            "-m",
            ctx.model_harness_name,
            "-k",
            "1",
            "-n",
            "1",
            "--job-name",
            spec.job_name,
            "-o",
            str(ctx.jobs_dir),
            "-y",
            "-q",
        ]
        if ctx.network == "restricted":
            compose = ctx.harbor_restricted_compose
            if compose is None:
                raise ValueError(
                    "network=restricted requires harbor_restricted_compose in the experiment config "
                    "(a docker-compose override that isolates the agent network)"
                )
            cmd += ["--extra-docker-compose", str(compose if compose.is_absolute() else self.root / compose)]
        if ctx.agent_timeout_multiplier:
            cmd += ["--agent-timeout-multiplier", str(ctx.agent_timeout_multiplier)]
        cmd += self._agent_args(ctx, "--ak")
        cmd += self._agent_env_args(ctx, "--ae")
        cmd += self._probe_args(ctx)
        return cmd + list(ctx.extra_args)

    def _probe_args(self, ctx: RunContext) -> list[str]:
        """``--ae``/``--mounts`` for experiment probes (agent setup + run only; never the verifier)."""
        if not ctx.probes:
            return []
        from ..probes import harbor_args

        env, _source = container_env(ctx.task_dir)
        return harbor_args(ctx.probes, ctx.jobs_dir / ".probes", env)

    def build_overlay(self, spec: TrialSpec, ctx: RunContext) -> Path | None:
        # task_toml overrides, MCP servers, instruction/file overlays and the open-network patch
        # are folded into ONE overlay directory.
        need_network = ctx.network == "open"
        if not ctx.task_toml_overrides and not need_network and not ctx.has_content_overlay():
            return None

        def mutate(text: str) -> tuple[str, list[str]]:
            return _force_open_agent_network(text) if need_network else (text, [])

        return self._task_overlay(spec, ctx, ctx.task_toml_overrides, extra_mutate=mutate)
