# Probes

A probe is **observe-only** trial instrumentation. It records what happened during the agent
phase and never changes the agent's inputs, the task, or the verifier.

```yaml
probes: [nodelog]            # shorthand
# or
probes:
  - name: nodelog
    options: {out_cap: 65536, max_bytes: 209715200, output: true, skip: "", node_options: auto}
```

An experiment with no probes keeps the same `config_hash` it had before probes existed.

## Lifecycle

| Stage | What happens |
|---|---|
| `validate` | unknown names, duplicates and bad options fail; backends without probe support (`pier`) fail; Harbor prints the base `NODE_OPTIONS` it will keep |
| run (local) | `Probe.local_env(out_dir, env)` is merged into the agent's env. `out_dir` is a scratch dir outside the trial, so the agent never sees the trial path. It is moved to `agent/<probe>/` afterwards |
| run (harbor) | `Probe.harbor(stage_dir, container_env)` returns `--ae K=V` (agent setup and run only, never the verifier) and read-only `--mounts`. Assets are staged content-addressed under `<jobs>/.probes/` |
| collect | every registered probe whose `agent/<artifact_dir>/` exists is summarised into `TrialResult.probes[<name>]` |
| report | `Probe.report(rows)` adds a section only when at least one row has data |

`--mounts` is a single Harbor flag, so `extra_args.harbor` must not also pass `--mounts` when
probes are on (`validate` catches this).

## `nodelog`

A `NODE_OPTIONS=--require …/nodelog.cjs` preload, inherited by every child Node process (npm, npx,
vitest, jest workers and so on). It skips worker threads and CLIs that ship their own node or
speak stream protocols, such as `cursor-agent`.

Output in `agent/nodelog/`:

- `calls.jsonl`: `start` and `end` records with argv, cwd, pid, parent id and depth, exit code,
  duration, and stdout/stderr byte counts.
- `out/<id>.txt`: head and tail (64 KiB each) of the process output, capped at 200 MiB per trial.

It only taps `process.stdout`/`stderr` writes. Output is unchanged, and so is pipe-reader
detection such as agentic-node's `/proc` check. Overhead is about 1–3 ms per Node process.

Options map to env vars: `out_cap` (`NODELOG_OUT_CAP`), `max_bytes` (`NODELOG_MAX_BYTES`), `output`
(`NODELOG_OUTPUT`, `false` keeps counts only), and `skip` (`NODELOG_SKIP`, a regex on argv).
`node_options` is Harbor only. `auto` (the default) keeps the container's `NODE_OPTIONS`, found via
task.toml `[environment.env]`, `docker image inspect` or `environment/Dockerfile` `ENV`. Any other
string is used as the base as given.

Locally, the existing `NODE_OPTIONS` (from the shell or a variant `env`) is always kept.

```bash
primase probe                         # list probes
primase probe nodelog jobs/<exp>/     # JSON summary of every agent/nodelog/ under the paths
```

Custom agents that run the agent command through their own `docker exec` bypass Harbor's agent env.
They need to forward `self.extra_env` themselves.

## Writing a probe

Subclass `primase.probes.base.Probe` and implement `local_env`, `harbor`, `collect`, and optionally
`validate_options` and `report`. Register it under `[project.entry-points."primase.probes"]`.
