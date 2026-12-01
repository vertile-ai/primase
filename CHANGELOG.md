# Changelog

## 0.3.0 – unreleased

Primase's headline is now explicit: **correctness gate first, then token savings.** This release
makes *tools* (browser CLIs, MCP servers, skills, prompts) first-class variants and adds a host
backend for tools that cannot run in a container.

- Harbor overlays copy the untouched task files instead of symlinking them. Harbor 0.25 rejects
  task inputs that resolve outside the task dir, so symlinked overlays failed with "Either
  datasets or tasks must be provided" before the agent started.
- Variant `require_commands`: the local backend's `validate` fails when a tool CLI is not on PATH,
  so a missing tool is caught before any paid trial.

### Measurement validity (design review follow-up)

- **Gate**: computed over (task, trial) cells present in both arms; errored trials are counted
  separately; outcomes are `hold` / `REGRESSION` / `unclear`. Lost tasks and unstable baseline
  tasks are listed.
- **Verdict**: a direction needs at least 6 paired tasks; the CI resamples tasks and trials;
  the bootstrap seed is stable across processes; aggregate Δ tokens, Δ cost and dropped-task
  counts are shown.
- **Usage**: a Claude Code trial with no final `result` event reports the sum of its per-message
  usage and is marked `usage_partial`; timed-out and partial trials are excluded from token
  deltas. Codex usage now reads the cumulative total and no longer double counts cached input.
- **`local` backend**: the agent runs in a temp workspace outside the trial dir and no longer
  receives the task / verifier paths; `claude-code` always runs with `--strict-mcp-config` and
  `--setting-sources project` (override: `agent.kwargs.setting_sources`); the agent's process
  group is killed after every trial; `concurrency > 1` is rejected.
- **Validation**: variant fields the backend ignores fail `validate`; `run` validates first.
- **Provenance**: `variant_hash` covers the content of `@file` prompts and `overlay_files`;
  `tool_versions` records `--version` of each `require_commands` entry. Arm order rotates per
  task and trial. The Cursor plugin emits `tool_calls_by_name`.
- **Cursor mid-run reconnects**: `cursor-agent` only reports usage in its final `result` event, and
  after a connection drop + resume that event covers only the resumed stream. The cursor-cli plugin
  now sets `CURSOR_EMIT_MODEL_CALL_USAGE=1` (local backend env; Harbor `--ae`), so the stream carries
  one `usage`/`model_call` line per model call. The parser sums those (deduplicated by
  `model_call_id`) and uses the sum when a `connection`/`retry` event was seen, when the sum exceeds
  `result.usage`, or when there is no `result`. A reconnect without per-call lines is marked
  `usage_partial` and excluded from token deltas. The local backend records the resolved
  `cursor-agent` version via `command.json`.
- New `TrialResult` fields: `usage_partial`, `usage_reconnect`, `usage_source`, `tool_versions`, and the
  reconciliation audit `usage_model_calls`, `usage_model_call_totals`, `usage_result_totals`
  (additive; schema stays 2.0; older `trials.csv` files still load). The report adds a "Usage
  reconciliation" section when per-call usage was reported, listing trials whose per-call sum and
  `result` usage differ.

### Probes (observe-only instrumentation)

- New top-level `probes:` list (`probes: [nodelog]` or `{name, options}`), a `Probe` interface and a
  registry (`primase.probes` entry-point group). Probes never change what the agent sees and never
  touch the verifier; an experiment without probes keeps its `config_hash`.
- Built-in `nodelog`: a `NODE_OPTIONS=--require` preload logging every Node.js process of the agent
  phase (argv, cwd, parent/child links, exit code, duration, stdout/stderr bytes + head/tail) to
  `agent/nodelog/`. Local backend: env injection with the existing `NODE_OPTIONS` kept. Harbor:
  `--ae` + a read-only `--mounts` of the staged script (no image rebuild); the image/task
  `NODE_OPTIONS` is resolved on the host and kept. Pier: rejected by `validate`.
- `TrialResult.probes` (per-probe summary), a report section shown only when probe data exists,
  and `primase probe [name] [paths...]`.

### Verdict-first reports

`summary.md` opens with a **Verdict** table per (suite, model, variant): pass rate baseline →
variant, gate, paired-task count, median Δ total tokens with bootstrap 95% CI, aggregate Δ
tokens, Δ prompt / output tokens, Δ turns, Δ agent time, Δ cost, and a verdict. Followed by
absolute medians per variant and a tool-usage breakdown. See
[docs/tools.md](docs/tools.md#how-the-verdict-is-decided) for the rules.

### Tool variants

New `VariantSpec` fields, applied in the per-trial task overlay (source tasks are never touched):
`instruction_prepend` / `instruction_append` (text or `@file`), `mcp_servers` (Harbor
`[[environment.mcp_servers]]`; local backend: `--mcp-config`), `overlay_files`
(`{dest: src}` copies, e.g. a skill or Dockerfile layer). See [docs/tools.md](docs/tools.md).

### `local` backend

`backend: local` runs the agent CLI on the host via `python -m primase.local_runner` and writes a
Harbor-shaped trial dir, so collection, resume, redaction and reports are unchanged. Agent plugins
gain `local_command()` (built in for `claude-code` and `cursor-cli`; any agent via
`agent.kwargs.local_command`). See [docs/backends.md](docs/backends.md#local-backend).

### Metrics

- Claude Code stream-json now yields turns (distinct assistant messages), tool calls, tool-result
  chars, shell calls/output, screenshots returned, CLI version, and `tool_calls_by_name`
  (`Bash:<program>` / MCP tool names). New `TrialResult` fields: `tool_calls_by_name`,
  `tool_result_images` (additive; schema stays 2.0).
- `trials.csv` JSON-encodes dict/list columns; `primase export` reloads them (`row_from_csv`).

### Fixes

- A variant that only set `agent.kwargs` / `agent.plugin` silently switched the agent to
  `cursor-cli` (the `AgentSpec.name` default). The experiment-level agent is now kept unless the
  variant sets `agent.name`.
- `toml_edit` treats `[[array.of.tables]]` headers as table boundaries, so table-key patches never
  land inside an array-of-tables block.
- Harbor overlays: task.toml overrides, network patch, MCP servers and instruction/file overlays
  are folded into a single overlay (`Backend.build_overlay`).

## 0.2.0 – 2026-11-15

General variant overrides, uniform agent plugins, N-arm reports, and publishable
reproducibility bundles.

### Variants are general overrides

A variant may override **agent** (name / kwargs / plugin), **model**, and
arbitrary **task.toml** fields, in addition to env / setup / prebuild /
require_paths / image_prefix. Comparing stock-vs-agentic runtimes, agent-config
A-vs-B, or agent X-vs-Y all use the same mechanism.

### Agent plugins

Every agent goes through `primase.agents` (`cursor-cli`, `claude-code`, `codex`,
`noop`, plus the `primase.agents` entry-point group). Core no longer branches on
product names. Cursor `included_models` / `allow_non_included_models` live under
`agent.plugin`; core budget keeps only generic caps (`stop_on_billed_cost`,
`max_reported_cost_usd`, `max_estimated_cost_usd`). See [docs/agents.md](docs/agents.md).

### N-arm reports

Every non-baseline variant is paired against the baseline (pass-rate REGRESSION
flag; token/time deltas on tasks both arms pass, medians). Summary tables include
a bootstrap 95% CI on the median of per-task delta%.

### Reproducibility + export

Each trial records primase version/git sha, Harbor/Pier version, agent
name+version, model id, config/variant/task hashes, docker image + digest,
network mode, timestamps, and paths to trajectory / agent log / verifier output
(`TrialResult` schema **2.0**).

New commands:

- `primase export <config> [-o bundle/]` — redacted, self-contained publishable bundle
  (manifest + trials + report + trajectories)
- `primase verify <bundle> [--config experiment.yaml]` — hash + optional config re-check

### Breaking / migration

- `budget.stop_on_credit_billing` → `budget.stop_on_billed_cost` (old key still accepted)
- `budget.included_models` → `agent.plugin.included_models` (old key still accepted)
- `TrialResult.schema_version` is now `"2.0"` (new provenance fields)
- Collectors live under `primase.agents.*`; `primase.collect.parse_*` remain as
  dict-shaped compatibility wrappers

Existing experiment YAMLs that only use env/dir/hooks keep working unchanged.

## 0.1.1 – 2026-11-13

Renamed the project from helicase to **primase**. The import, CLI, and
distribution name are now `primase`; the environment variable is `PRIMASE_NETWORK`
(formerly `HELICASE_NETWORK`). GitHub keeps a redirect from `vertile-ai/helicase`.

## 0.1.0 – 2026-11-13

Initial public release.

- Unified CLI (`primase plan|validate|run|collect|report|scan-secrets`) over Harbor and Pier.
- Harbor is the primary built-in backend; Pier is an optional extra (`primase[pier]`).
- Generic variants (env, setup/prebuild hooks, required paths, image prefix) with a named baseline.
- Versioned `TrialResult` schema and collectors for cursor-cli, Claude Code, and Codex usage.
- Budget guard, secret redaction / job-dir scrub, deterministic resumable trial IDs.
- Reports: pass-rate regression flag; token/time deltas only over both-pass tasks, using medians.
- `network: open|restricted` (default open), overridable with `PRIMASE_NETWORK`. Open mode
  forces the Harbor agent phase to `public` without changing a separate verifier policy.
