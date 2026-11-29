---
name: loadgov
description: Use the host load governor before and during heavy work: wait for headroom, run builds in a governed slot, lower or raise CPU limits with a reason, and explain refusals. Use when the user says "fan is too loud", "throttle down", "can I start a build", "go up to 3 implementers until 07:00", "why is the host slow", or before gates, compiles and parallel implementers.
---

# loadgov

Tools: MCP `load_get_status`, `load_set_limits`, `load_wait_headroom`, `load_explain` (plus `load_reap_idle_daemons`, `load_freeze`, `load_unfreeze` when listed), or the `loadctl` CLI. Commands: `references/commands.md`.

## Before heavy work

1. Call `load_wait_headroom` (kind `impl`, `review`, `gate`, `compile` or `light`) or `loadctl wait --kind <kind> --project <p>`. Do not start the job until it passes. A `light` job (lint, shellcheck, `bash -n`, formatters in check mode, link and config checks, small unit tests; never a compile, image build, full suite, browser run or container) uses the light lane: no slot, no CPU or load check, only free memory and a free place (`max_light`, `max_light_per_project`); the hard CPU, memory and runtime limits (exit 76 on overrun; the count for the `light_overrun` alert resets when the daemon restarts) exist only for a job started with `loadctl run --kind light`; a bare command after `loadctl wait --kind light` or `load_wait_headroom` is unlimited and not counted, so start light jobs with `run`. Agent sessions (`claude`, `codex` ...) are not light work: a runtime kill would end them. Lights that pass the wait within one confirm window (`confirm_s`, default 60 s) before any registers can overshoot `max_light` by the number that passed together. A `review` uses its own lane: it ignores CPU, load and PSI and waits only for free memory and a free reviewer place (`max_reviewers`, 0 in drain).
2. Beta and release container image builds are never started directly: queue them with `loadctl image submit --project <p> --label <l> --channel beta|release [--key <KEY>] -- <cmd>`; they run one at a time in the owner's night window (a beta at most once per 48 h) and nothing waits for them. If the submit is refused, the reply names the next allowed time: report it, do not retry or work around it. `loadctl image list` shows the queue and planned starts, `loadctl image cancel <id> --project <p>` removes your own queued job. Only the owner can run one early (`loadctl image now`): never pass `--owner` yourself and never start `docker build` for these images outside the train (an out-of-window build raises the `image_out_of_window` alert). The submitted command builds through the project's docker-container buildx builder (`docker buildx build --builder <name>`, created once with `--driver docker-container`), never plain `docker build`: only a builder container is capped in quiet nights; the default docker driver stays uncapped.
3. Run builds, gates and compiles through `loadctl run --kind <kind> --project <p> --label <l> -- <cmd>`. It takes the heavy or compile slot, starts the job in its own scope under the project slice, and sets the job env from the active profile (`CARGO_BUILD_JOBS`, `VITEST_MAX_WORKERS`, `GATE_SHARD_BUDGET`). A bare command bypasses all three. Nesting the same slot is safe (a request from a descendant of the holder is granted re-entrantly); a different slot inside still waits.
4. A project whose checks are GitHub/Forgejo-Actions-compatible workflow files runs them with `loadctl workflow run <file> [--job <id>] [--key <KEY>]` (`--dry-run` shows the plan; `loadctl workflow validate <file>` names what is refused). Each job becomes one `loadctl run` in the lane its `runs-on` label names (`loadgov-light`, `loadgov-gate`, `loadgov-compile`; an image job is submitted to the image train, never run directly), so the rules above apply unchanged. Results: `loadctl runs show latest --log`. Details: `docs/workflows.md`.

## Changing limits

- Lower freely: `load_set_limits` with a `reason`. It expires after 2 h by default, 12 h at most.
- Raise only while no human restriction is active, always with a TTL (`ttl` or `until`) and a `reason`. Pass `agent_id` and `project`.
- The user's words set the TTL: "until 07:00" means `until: "07:00 Europe/Berlin"`.

## When the reply says `refused: true`

A human restricted the host, or the system did (`restrictedBy: "system"`, e.g. quiet hours: all build work shares a few cores until the time in the reason; work continues, only slower). Stop. Tell the user who and why (`restrictedBy`, the reason, and `load_explain` for the ceiling, overrides and expiry). Do not retry, do not split the request into smaller raises, do not work around it, and do not use `--owner`.

## Owner claims

`--owner` is for the human. Use it only when the user explicitly instructs it in this conversation and you run interactively (never inside build-work or a dispatcher loop). It is audited and sent to the user's phone. MCP has no owner tool.

## Never

Freeze, kill or pause other agents' work. Edit the daemon's config or state. Retry a refusal.

## Exit codes

A short timeout does not make `loadctl wait` quick on a calm host: a pass needs two samples `confirm_s` apart and a started confirmation always completes, so even `--timeout 1` blocks for about `confirm_s` (60 s; 30 s for a gate). `loadctl wait`: `0` ok, `1` `HEADROOM_TIMEOUT` (callers exit 75 and try later), `3` daemon not reachable (fall back to the legacy scripts), `5` daemon error. `loadctl set`: `4` refused or owner denied. A `load_wait_headroom` timeout is `result: timeout`: call again, or use `loadctl wait` for longer waits (one call waits at most 1800 s).
