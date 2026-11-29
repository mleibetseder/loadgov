# Deployment guide: install, configure, observe, enforce

How to put `loadgovd` on a Linux build host, let it watch, compare it with what protects the host today, and turn
on enforcement one flag at a time. Every command runs as root on the host. Protocol and field names:
[protocol.md](protocol.md). The settings, in one table: [README, "Configure for your site"](../README.md).

**The rules of this guide**

- One step at a time; the next step starts when the go criterion of the current one is met.
- Every `enforce` flag stays `false` until its step says otherwise. A step is one config line and one
  `systemctl reload loadgovd` (or `restart`; `loadgovd --check-config /etc/loadgov/loadgov.toml` checks the file first; settings
  that only apply at start are listed in [protocol.md, Daemon lifecycle](protocol.md#daemon-lifecycle)).
- Run heavy commands with `nice -n 10` and never while a heavy job holds `/run/lock/host-heavy-slot.lock`.
- Nothing is changed on a Home Assistant instance without its owner's approval.

For a hands-on checklist of the same first steps (daemon, REST, Home Assistant), see
[howto-setup.md](howto-setup.md). Once the daemon runs, projects adopt the light lane and the image train as
described in [adopting.md](adopting.md).

## 1. Install

Requirements: Linux with cgroup v2 and systemd, [`uv`](https://docs.astral.sh/uv/), root.

```bash
git clone <this repository> /opt/loadgov-src && cd /opt/loadgov-src
nice -n 10 packaging/install.sh --no-start        # /opt/loadgov venv, /usr/local/bin/loadctl, systemd units
```

`install.sh` is idempotent and never turns on an enforce flag. Re-running it always rebuilds the `loadgov`
package from the checkout (even at an unchanged version); to check, `grep` a recent change in
`/opt/loadgov/.venv/lib/python*/site-packages/loadgov`. It installs the daemon into `/opt/loadgov/.venv`
(pinned interpreter, not editable), links `loadctl`, installs `loadgovd.service` and `build-work.slice`, installs and enables `loadgov-image-runner.timer` (with its service; it starts
the runner of the image train every 10 minutes and does nothing while the image queue is empty, see `docs/protocol.md` "The image train"; the night window, its time zone and the beta interval are the `[image]` values, which the owner can override at run time with `loadctl set --image-window ... --owner --reason ...` and clear with `--image-clear`; the override lives in `state.json` and survives a restart and a reload), and
writes one `build-work-<project>.slice` for every project named in `/etc/loadgov/loadgov.toml`
(`[projects.*]` and `[memguard.projects.*]`) and for every `--project NAME` you pass. Slices are generated
because systemd cannot template slice units. If a `site/loadgov.toml` exists in the checkout and
`/etc/loadgov/loadgov.toml` does not, it is installed once and never overwritten. If the checkout carries a
`legacy/` folder, it is copied to `/opt/loadgov/legacy` as an optional fallback for the shims in `compat/`
(the shims themselves are installed to `/opt/loadgov/compat`, e.g. `RUSTC_WRAPPER=/opt/loadgov/compat/rustc-slot.sh`);
without it the shims degrade as described in their headers.

Create the state and log directories and the secrets file:

```bash
install -d -m 0755 /etc/loadgov /var/log/loadgov
install -m 0600 packaging/config/tokens.env.example /etc/loadgov/tokens.env   # fill in the token
```

## 2. Configure

Start from [`packaging/config/loadgov.toml.example`](../packaging/config/loadgov.toml.example): every block is
documented, and a missing file means the built-in defaults (all enforce flags off). Copy it to
`/etc/loadgov/loadgov.toml` and set at least:

- your **projects**: `[projects.<name>]` for every project that runs governed work (this is what makes
  `install.sh` write its slice), with `[projects.<name>.kinds.<kind>]` for thresholds that differ from the
  defaults;
- the **shadow logs**, so that the observe step has something to compare: `[compat] governor_log_path`,
  `alert_log_paths` and `[memguard] log_path`, each a new file (never a file another tool still writes);
- optional site rules: `[memguard.projects.<name>]`, `[memguard] deny_containers`, `[principal]`,
  `[compat] mirror_cgroups`, `[slots] compile_lock`.

Compile memory admission (`[compile] memory_admission = true`, default off): a compile waits for
`expected peak + the memory guard's low floor` of free RAM instead of starting into a full host and being
killed (at most `max_memory_wait_s`, default 900 s, then it starts anyway). It learns the peak per crate from finished `loadctl run --kind compile --label <crate>` jobs, so
turn it on after the host has built for a while (until then every crate counts `default_peak_mb`); the
guard floors do not change. With `[backstop] enabled` and per-project caps (`project_memory_max_mb`,
`[projects.<p>] memory_max_mb`) it also waits until the project's slice has room for the peak under its cap
(the tightest of the slice and its capped dash-prefix parents), so a compile is not OOM-killed inside its
slice; without a cap only free RAM counts. See `docs/protocol.md` (Slots, "Compile slice headroom").

Compile slot width (default 1, nothing changes): `[compile] day_width = 2` with `day_window = "07:00-23:00"`
and `timezone = "<zone>"` lets two compiles run at once inside that window, one outside it and always one
during a quiet night. A width that drops never stops a running compile; the next one waits for room. The
second compile locks its own file next to the compile lock (`<stem>-2.lock`, created on demand under
`/run/lock`); only `loadctl run` (and the `rustc-slot.sh` shim) takes it, a `--fd` shell client stays on the
first seat. The owner changes it at run time with `loadctl set --compile-day-width 2 --compile-day-window
07:00-23:00 --compile-timezone <zone> --owner --reason ...` or `--compile-day-clear` (kept in `state.json`).
Check: `loadctl status` shows `compile width 2: day ...` and the slot as `held 2 of 2 by ...`; each width
change is an audit line `compile_width`. Rollback: `day_width = 1` and reload (running compiles finish).
See `docs/protocol.md` (Slots, "Compile slot width").

Heavy slot width (default 1, nothing changes): `[heavy] day_width = 2` with `day_window = "07:00-23:00"` and
`timezone = "<zone>"` lets two gates or image builds run at once inside that window, one outside it and always
one during a quiet night. The second one starts only when free RAM and its project's slice cap cover its
learned peak (`[heavy] default_peak_mb`, 8192, until it has history) plus the memory guard's floor beside what
the running one may still add; it never starts on a timeout. It locks `host-heavy-slot-2.lock` next to the
legacy lock; only `loadctl run` takes it, so `heavy-slot.sh` and other `--fd` clients stay on the legacy lock
and are admitted by memory beside a running job. A script that takes the legacy lock with its own `flock` (no
shim) is never admitted, in any mode: once the job on the legacy lock ends while a job on
`host-heavy-slot-2.lock` still runs, that `flock` succeeds at once and starts a second heavy job beside it, also
during a quiet night and a back-off. A site with such raw lock users keeps `[heavy] day_width = 1` (then no job
ever sits on the second lock). The owner
changes it at run time with `loadctl set --heavy-day-width 2 --heavy-day-window 07:00-23:00 --heavy-timezone
<zone> --owner --reason ...` or `--heavy-day-clear` (kept in `state.json` as `heavy_day`). Check: `loadctl
status` shows `heavy width 2: day ...` and the slot as `held 2 of 2 by ...`; each width change is an audit
line `heavy_width`. Rollback: `day_width = 1` and reload (running jobs finish).

Image lane (default off, nothing changes): `[image] separate_slot = true` gives image builds a queue and one seat
of their own, so they stop waiting behind the nightly gates and gates stop waiting behind them. It has no lock
file of its own: an image build alone takes the legacy `host-heavy-slot.lock`, exactly as before, so a raw
lock user is excluded while it runs; beside a gate it takes `host-heavy-slot-2.lock` (a `-3` lock beside two
gates), and only after the strict memory admission of the second heavy seat (free RAM and slice room for its
learned peak plus the memory guard's floor beside what the running job may still add, no timeout, nothing
before the first memory sample). The same holds for a gate beside a running image build, and while the slot
back-off is active nothing starts beside a running job in either direction. The image window, beta interval
and `max_per_night` are unchanged, and nothing running is ever stopped. Limit: once the job on the legacy lock
ends while an image build still runs on the second lock, a script that takes the legacy lock with its own
`flock` (no shim, such as a CI plugin) is not held back; a site with such raw lock users keeps the switch off.
Turn it on in `[image]` and reload; check `loadctl status --json` for `slots.heavy.image_lane: true` and
`image.separate_slot: true`. Rollback: `separate_slot = false` and reload (running jobs finish). See
`docs/protocol.md` (Slots, "Image lane").

Slot back-off (always on, `[backoff]` tunes it): under memory pressure (below the memory guard's resume
level, its trend rule, or a guard pause), swap growth (free swap below `[memguard] swap_free_min_mb`, or more
than 512 MB within 5 min) or CPU pressure (CPU PSI avg60 above 40 % on a busy CPU) the heavy and compile slots
are 1 wide until 60 calm samples (5 min) in a row; nothing running is stopped. Check: the audit has
`slot_backoff` `start` and `end` lines, Home Assistant gets one `slot_backoff` warning per episode, and
`loadctl status` prints `warn  backoff since ...`. See `docs/protocol.md` (Slots, "Heavy slot width" and "Slot
back-off").

Defaults to know before you rely on them: the `[principal]` deny lists start empty (only `build-work*` cgroups are
refused an owner claim, so list your own dispatchers and loops), and with `LOADGOV_HEAVY_CRATES` unset the
`rustc-slot.sh` shim puts no crate behind the compile slot. `loadgovd --recover --force` works even when the
config is broken (it then cannot remove a configured pause marker).

Then start it in observe mode:

```bash
systemctl enable --now loadgovd
systemctl --no-pager status loadgovd | head -5
loadctl status --json | jq '{mode: .daemon.mode, gov: .governor.enforce, rest: .rest.state}'
```

**Survives thrash.** The unit reserves memory for the daemon (`MemoryMin=96M`, RSS is about 38 MB), raises its
CPU and IO weight, and keeps `OOMScoreAdjust=-900`. Check after an install or unit change:
`systemctl show loadgovd -p MemoryMin -p CPUWeight -p WatchdogUSec -p TimeoutStartUSec`. `MemoryMin` only
protects as far as the parent slices allow (cgroup v2 caps a child's protection at its parents'), so
`packaging/install.sh` installs `/etc/systemd/system/system.slice.d/50-loadgov-memorymin.conf` (`[Slice]
MemoryMin=96M`) before its `daemon-reload`. It leaves `system.slice` alone when it already has `MemoryMin` of
96M or more from another drop-in (it never lowers an admin's value), and refreshes its own file on a re-run.
Verify: read `memory.min` of `loadgovd.service` and each parent
(`cat /sys/fs/cgroup/system.slice/loadgovd.service/memory.min /sys/fs/cgroup/system.slice/memory.min`) and
check that the first one is not 0 and that no parent in the chain is 0 (a parent at 0 caps the protection
at 0). `loadctl status --json | jq .daemon.memory_protection_mb` shows the least value along the daemon's
cgroup path, and `loadctl status` prints a `warn  memory protection 0 MB` line when it is 0 (then set
`MemoryMin=` on the slice that is 0). Rollback: delete the drop-in file and `systemctl daemon-reload`.

**Go.** `mode` is `observe`, `governor.enforce` is `false`, `loadctl status` answers, `journalctl -u loadgovd -n 50`
shows no traceback, and nothing under `/sys/fs/cgroup` changed.

## 3. Observe

In observe mode the daemon samples the host, makes every decision a real run would make and records it as
`WOULD ...` audit lines (`/var/log/loadgov/audit.jsonl`) without writing a cgroup file, sending a signal, pausing a
container or taking a lock.

The audit log rotates by size (`[audit] max_mb`, `keep`; docs/protocol.md "Files written by the daemon"): older lines are in
`audit.jsonl.1` (newest) to `audit.jsonl.N`. For a window that spans a rotation, read them oldest first, e.g.
`cat audit.jsonl.2 audit.jsonl.1 audit.jsonl`.

If you already run loops that do the same work (a CPU governor, memory guards, an alert sampler), compare them for
at least three days, including a full build or test gate: for each decision class (limit changes, pauses and
resumes, alerts), line up the daemon's `WOULD` audit lines with the old loop's log over the same UTC window and read
the differences by hand. Two lines about 2 minutes apart count as the same decision, because the two loops sample at
different moments. The shadow logs configured above (`[compat] governor_log_path`, `alert_log_paths`,
`[memguard] log_path`) hold the daemon's decisions in the old loops' line formats to make that easier.

Route the work through the daemon while you observe, and check the headroom and slot decisions:

```bash
loadctl wait --kind impl --project <name> --timeout 600
loadctl run --kind gate --project <name> --label nightly -- <your build command>
loadctl slot status --json | jq 'map_values(.state)'
```

`loadctl run` always takes the real lock for a client (the one exception to "observe writes nothing", see
AGENTS.md rule 2), so existing lock users keep working. The shims in `compat/` put the same behaviour behind the
names of older scripts; their environment is in the README table.

## 4. Enforce, one flag at a time

Order, each with a day of watching and its rollback (set the flag back to `false`, `systemctl restart loadgovd`):

1. **`[governor] enforce = true`**: the daemon writes `cpu.max` of `build-work.slice` (and every
   `mirror_cgroups` entry). It only lowers the cap at start, so the host never gets more cores than before. The
   last cap stays when the daemon stops; it is never set to `max`.

   **Quiet nights** (optional, off by default; `docs/protocol.md` "Quiet nights"): `[quiet] enabled = true`
   with the owner's `window`, `timezone` and `max_cores` caps all build work at `max_cores` cores in total
   during the night. `build-work.slice` follows through the governor (agents cannot raise it); with
   `[quiet] docker = true` and this flag on, the daemon also runs `docker update --cpus` on the BuildKit
   builder containers (`buildx_buildkit_*`, the docker-container driver), which share half of the total, and
   gives build-work.slice the other half while one is busy. Builds of the default docker driver run inside
   dockerd and are not capped: give builds that must respect the night a docker-container builder. The owner
   changes the rule at run time with `loadctl set --quiet-window 23:00-07:00 --quiet-timezone <zone>
   --quiet-max-cores 2 --owner --reason ...`, `--quiet-enabled true|false`, or `--quiet-clear` back to the
   config (kept in `state.json`). Check during a night: `loadctl status` shows `quiet ..., active (until ...)`
   and `limits ... cores 2`; `docker inspect -f '{{.HostConfig.NanoCpus}}' <builder>` shows the share; after
   the night the builders get their earlier limit back (no limit before: the CPU count, as docker cannot
   unset `--cpus`). Rollback: `enabled = false` and reload; the builders are restored on the next tick
   (`quiet-docker.json` in the state directory lists what is still to be undone). Without docker the status
   warns once and only build-work.slice is capped.
   **Daytime limits** (optional, off by default; `docs/protocol.md` "Daytime limits"): `[day] enabled = true`
   with the owner's `window` (e.g. `"07:00-23:00"`), `timezone`, `max_cores` and `target_cpu_pct` gives the
   default profile those two values inside the window; every other profile field, the memory limits and quiet
   nights stay as they are. They are the owner baseline, not an override: agents may tighten below them, an
   owner override or ceiling still wins, and a profile the owner chose (`silent`, `drain`, `boost`) is never
   changed. At the window's end every agent override looser than the profile's own values is cancelled. The
   owner changes it at run time with `loadctl set --day-max-cores 6 --day-cpu-pct 85 --day-window
   07:00-23:00 --day-timezone <zone> --owner --reason ...`, `--day-enabled true|false`, or `--day-clear` back
   to the config (kept in `state.json`). Check in the window: `loadctl status` shows `day ..., active (until
   ...)` and `limits balanced: cores 6 ...`; the governor's cap climbs to it at its normal pace (0.5 core per
   90 s). Rollback: `enabled = false` and reload (the profile values apply on the next tick).
2. **`[memguard] enforce = true`**, then a day later **`[reaper] enforce = true`**: pause and resume work under
   memory pressure (cgroup freeze for agent-free scopes, `SIGSTOP` for the rest, `docker pause` for allowed
   containers; the agent process itself is never frozen). Paused work stays paused if the daemon dies;
   `loadgovd --recover --force` (daemon stopped) thaws everything. Turning `enforce` off releases paused work by
   the normal resume rule.
3. **`[slots] enforce = true`**, only when both slots are free (`loadctl slot status`): owner and drain holds and
   `cancel_holder` take the real locks.
4. **`[rest]` and `[ha]`**, the Home Assistant side ([ha/README.md](../ha/README.md)): set `[rest] bind` to the host's
   LAN address (required, never `0.0.0.0`), fill `[rest] allow` with the Home Assistant address, put the token
   and the webhook id into `tokens.env`, then `enabled = true`.
5. **`[strays] enforce = true`** (optional): detection (`[strays] enabled`, on by default) only reads `/proc` and
   lists orphaned CPU hogs in `loadctl stray` and on the phone. `enforce` only lets the owner's kill (`loadctl stray
   --kill PID --owner`, the phone's Kill button) send `SIGTERM`, then `SIGKILL` 30 s later; the daemon never
   kills a stray on its own. Watch `loadctl stray` for a few days first and add `exclude_cgroups` for anything
   that is a legitimate long runner.
6. **`[backstop]`** (optional, after at least seven days of history): a hard `memory.max` under
   `build-work.slice`, sized from the history with `loadctl history --all --csv | python3 tools/backstop_sizing.py -`.
   The daemon applies it with `systemctl set-property --runtime build-work.slice MemoryMax=… MemorySwapMax=…`
   (and starts the slice first when it is inactive after boot), because systemd overwrites a value written only
   to the cgroup file whenever it re-realizes the slice, for example when a light-lane scope with resource
   properties starts below it. Check after the restart: `loadctl status` shows `backstop … applied`, `systemctl
   show build-work.slice -p MemoryMax -p MemorySwapMax` shows the configured sizes and `loadctl status --json`
   has `backstop.via` `systemd` (`file` means the systemctl call failed; the note says why). When usage is
   already at or above `memory_max_mb`, the limit starts as a cap at usage + `cap_margin_mb` (default 512) and
   steps down to the target as usage falls (one `backstop_cap` warning). Rollback as above; the daemon also
   lifts the runtime properties (`MemoryMax=infinity MemorySwapMax=infinity`).

   **Per-project caps** (optional, off by default): the build-work limit alone lets one runaway project fill
   build-work.slice, and the kernel then OOM-kills other projects' jobs too. `[backstop] project_memory_max_mb`
   confines each project to its own `build-work-<project>.slice` (`MemoryMax`, with `MemoryHigh` at
   `project_memory_high_pct`, default 90 %, so it is throttled first); `[projects.<name>] memory_max_mb`
   overrides it per project, 0 = no cap. Size it from the per-project peaks in the history and keep it at
   least 1024 and at most `memory_max_mb`. Check: `loadctl status` shows a `backstop projects:` line, `systemctl
   show build-work-<project>.slice -p MemoryMax -p MemoryHigh` the sizes. A nested name (`a-b`) is also under
   its parent's (`a`) cap. Removing the keys (or the flag) lifts the caps with `MemoryMax=infinity
   MemoryHigh=infinity`.

   **Leaked tmpfs memory** (read-only, also with the flag off): files a job writes to a tmpfs such as `/tmp`
   stay charged to its slice after it ends, and a job killed by SIGKILL never runs its cleanup. The status shows
   the `shmem` share of build-work.slice and of each project slice, a `backstop_leak` warning names a slice
   that holds more than `leak_alert_mb` (1024) of shmem plus swapped-out pages with no process for `leak_alert_min` (5) minutes (page
   cache, `file_mb`, is reclaimable and does not count), and the leftover scan names big tmpfs directories
   with the jobs that likely wrote them (`backstop.leftovers`, the `job_end` audit line). The scan is bounded
   (a job end at most 8 directories and 2000 entries, a tick at most 16384 and 200000 (ceilings) and 40 ms, which binds, 4096 top-level entries
   per mount per step) and resumes on the next tick. The same scan groups the top-level directories of each tmpfs by name pattern; a `backstop_swap` warning (and `backstop.swap_leftovers` while it lasts) names the 5 largest groups (`11100 dirs tmp* in /tmp, 3100 MB, oldest 2026-11-26`), also for a slice that still runs processes, (top-level files too, "N dirs, M files"). The scan's caps: a tick opens at most 16384 directories, looks at 200000 entries and stops after 40 ms (the 40 ms binds); one scan at most 500000 entries and 600 s; at most 1000 distinct patterns; 4096 top-level entries per mount per step. A cut scan says `partial` in the alert, `backstop.leftovers_partial` and the groups. The alert waits for the scan of its own episode (up to 600 s + 30 s), never for an older one. The daemon never deletes them: check the named directory and remove it as its
   owner.

7. **`[ui]`, the per-host web UI** (optional; Queue, Runs, a run's jobs and live log). Read-only, no token, its own
   listener: protect it with a reverse proxy that does the sign-in, on the LAN only.
   1. Build the app (the build output is never committed): see `ui/README.md`. The UI sources are not part of
      every distribution of this tree. Without `ui/`, there is nothing to build and `[ui]` stays unavailable:
      the daemon answers its "not built" page, and `loadctl status` warns if `[ui]` is enabled.
   2. `sudo packaging/install.sh` copies a build found under `ui/dist/*/browser` to `/opt/loadgov/ui`; or copy
      the build there yourself (root-owned, `index.html` at the top), or point `[ui] dir` at it.
   3. In `/etc/loadgov/loadgov.toml` set `[ui] enabled = true`, `bind` (the host's LAN address, as for `[rest]`),
      `allow = ["<the proxy's address>"]` (required; never a whole network you do not trust) and, optionally,
      `tempo_url` for the "Fleet view: in tempo" link. `loadgovd --check-config` warns when no build is installed.
      `[ui]` is read at start: `systemctl restart loadgovd`.
   4. Configure the proxy to require sign-in and to forward everything (`/` and `/api/`) to `http://<bind>:<port>`
      (default port 7421), with the app at the root of its host name. Do not expose the port itself beyond the
      proxy. The daemon trusts the proxy's address and nothing else (`docs/protocol.md` "Web UI": audit-grade, not
      a security boundary); use `https://` at the proxy.
      The proxy is the only client, so it may hold `max_connections // 2` connections at once (8 of the default 16);
      the app's first page load fetches many files at once, so raise `[ui] rate_per_s` and `max_connections`
      if assets come back `429` or are dropped (ILM-39 sizes the burst).
   5. Check: `loadctl status` shows no `warn  ui` line, `curl -s http://<bind>:7421/api/config` from the proxy
      host returns the host id, and the same request from any other address returns `403`.
   Rollback: `enabled = false` and restart.

## Deploy pipeline: update the running daemon

loadgov has no beta environment: the daemon runs only on the host it protects, so every update is a deploy to
production. `packaging/deploy.sh` makes it a fixed pipeline with a post-check and an automatic rollback. Run it
as root from the checkout you deploy; `--project NAME` is the project the heavy-slot turns are booked on.

```bash
nice -n 10 packaging/deploy.sh --project <name> --dry-run   # the plan with every command; runs and writes nothing
nice -n 10 packaging/deploy.sh --project <name> --gate      # unit and lint gate, writes the evidence, stops
nice -n 10 packaging/deploy.sh --project <name>             # preflight, backup, install, post-check, rollback
```

| Flag | Meaning |
|---|---|
| `--ref REF` | the commit or ref to deploy (default `main`): the checkout must be clean and `HEAD` must be that commit |
| `--gate` | run the gate for `HEAD` and write its evidence; nothing is installed |
| `--direct` | run the gate or the install in this process instead of as its own heavy-slot turn; `--gate --direct` refuses (exit 4) while a heavy job holds `/run/lock/host-heavy-slot.lock` (a momentary non-blocking probe, never kept), unless it already runs inside a `loadctl run --kind gate` turn (`LOADGOV_JOB=loadgov-gate-*`) |
| `--config` | after a green post-check, also install `site/loadgov.toml` as `/etc/loadgov/loadgov.toml` (off by default) |
| `--dry-run` | print the plan with every command and exit 0 |

**Evidence of a green gate.** `--gate` runs `uv run --locked pytest tests/unit`, `uv run --locked ruff check`
and `uv run --locked ruff format --check` under `nice -n 10` in the checkout and writes
`/var/lib/loadgov/deploy/gates/<commit>.json`: the commit, its tree id (`git rev-parse HEAD^{tree}`), the time and
each step's exit code and last lines (the full logs are in `gates/<commit>.d/`). The gate refuses a checkout that
is not clean or not at `--ref` (before the slot wait and again inside the turn), and fails when a step changed
the checkout. The preflight accepts only an evidence
file for exactly the commit and tree being deployed, with all three steps at exit 0; a new commit needs a new
gate run.

**Stages.** By default the gate and the install each run as their own turn of the heavy slot (`loadctl run
--kind gate --label deploy-gate-<sha>` or `deploy-<sha>`), so they wait for the gates already queued. The restart
of `loadgovd` happens inside that turn; the turn's own job and slot are re-adopted like any other.

1. **Preflight** (refuses with exit 4 and changes nothing): the checkout is clean and at `--ref`; the gate evidence
   is green for that commit and tree; no image job is running (`loadctl image list --json`); `loadgovd` is
   active and `/opt/loadgov/.venv` exists. The heavy-slot state is printed and kept in the backup's `meta`.
2. **Backup dir** `/var/lib/loadgov/deploy/backups/<UTC time>-<commit>/` (mode 0700), made before the slot wait:
   `meta` and `bin/`, copies of `deploy.sh` and `deploy_check.py` from the gated checkout. The turn runs these
   copies, not whatever the checkout holds once the slot is free.
3. **Install**, inside the turn:
   1. The checkout is checked again: still clean, `HEAD` still the gated commit, its tree still the evidence's
      tree. Anything else (a pull or checkout during the wait) refuses with exit 9 and installs nothing.
   2. **The freeze.** The install does not read the checkout: `git archive --format=tar <commit>` (it reads the
      commit from the object store, not the work tree) is extracted into `<backup dir>/src/`, made with `mkdir`
      by this run (an existing `src/` refuses: the run never copies into a tree it did not make). The copy is
      verified before anything is installed: the evidence must be for `<commit>^{tree}`, and `deploy_check.py
      tree-verify` compares every file of `git ls-tree -r -z <commit>` with the copy (paths, exec bit, links and the
      git blob hash of each content; an extra, missing or changed file refuses, exit 9, installing nothing).
      The check fails closed: a directory, FIFO, link or any other non-regular entry where the commit has a file is
      a difference (it is never opened), and a verifier that crashes, exits non-zero or prints a finding refuses
      the same way (exit 9). An existing UI build (`ui/dist/`, which is not in git) is copied into the frozen
      tree after that check; it is the one thing read from the live checkout, so its content hash (sha256 over
      `sha256sum` of the sorted files) is written to `report.txt` (`freeze: ui/dist carried over from the checkout,
      sha256 <hash>`).
      `install.sh` and, with `--config`, `site/loadgov.toml` then come from this copy, so a pull, a checkout or an
      edit after the freeze changes nothing that is installed (the old "checkout changed during install.sh"
      rollback is gone). The turn removes `src/` when it ends, green or rolled back, with an `EXIT` trap that
      removes exactly `<backup dir>/src` and only when this run created it; the rest of the backup stays.
   3. The backup, taken now so that a rollback restores the state of this moment and not of the start of the wait:
      `state.json`, `loadgov.toml`, a copy of the whole `/opt/loadgov` tree as `opt/` (the venv with the installed
      package, the compat shims, the UI build and the legacy copies: everything `install.sh` replaces) and the
      unit files `install.sh` writes (`loadgovd.service`, `build-work.slice`, `build-work-*.slice`, the
      image-runner service and timer, the `system.slice` drop-in). The previous install is restored from this
      copy: it does not need the old source, `uv` or the network, and the package version (`0.0.1`) does not tell
      installs apart. Backups are never deleted; every run prints how many there are, remove old ones by hand.
   4. The post-check's "before" snapshot (`loadctl status --json`, `loadctl image list --json`, the daemon's
      `InvocationID`), then `nice -n 10 <backup dir>/src/packaging/install.sh` (log in the backup dir as
      `install.log`). Every helper call of the turn, the post-check included, runs the gated
      `<backup dir>/bin/deploy_check.py`; `--dry-run` prints those paths.
4. **Post-check**, after a settle time (15 s, `LOADGOV_DEPLOY_SETTLE_S`): `loadgovd` is active and has a new
   `InvocationID` (it restarted); its journal since that restart (`journalctl _SYSTEMD_INVOCATION_ID=<id>`) has no
   `ERROR`, `CRITICAL` or traceback line and none of the listed warnings (`FATAL_WARNINGS` in
   `deploy_check.py`: `ignoring unreadable …state.json` and `ignoring …state.json: it names profiles or
   parameters that are not configured`, with which the daemon resets profile, overrides, ceiling, hold and freeze,
   and `quiet: ignoring unreadable …`); any other `WARNING` line only goes into `report.txt`;
   `loadctl status --json` validates against the installed
   `loadgov/protocol.py` status schema; every slot holder and job unit of the snapshot is still there (work whose
   process ended in between is not counted); every queued image job is still queued in the same state (new
   submissions are allowed); the backstop is applied when it is enabled; `loadctl run --kind light --label
   deploy-smoke-<sha> -- true` exits 0 and leaves no `loadgov-light-deploy-smoke-<sha>-*` scope. A failed
   `install.sh` counts as a failed post-check.
5. **Rollback**, automatic on any failed check, with `INT` and `TERM` ignored until it ends (a Ctrl-C or kill
   cannot stop it halfway): `systemctl stop loadgovd`; `opt/` is copied to `/opt/loadgov.rollback-<time>` (a
   partial copy is removed and `/opt/loadgov` stays as it is), then `/opt/loadgov` is renamed to
   `/opt/loadgov.failed-<time>` and the copy to `/opt/loadgov` (two `mv -T` renames on one filesystem, so
   `/opt/loadgov` is missing only between them; if the second one fails, the new install is renamed back to
   `/opt/loadgov` and the rollback reports it as failed); the failed install is then moved into the backup
   as `failed-opt/` (if that move fails it stays as `/opt/loadgov.failed-<time>`); the saved unit files are
   reinstalled and `systemctl daemon-reload` runs; `state.json` is restored only when the new daemon changed its
   format (below), else the current one is kept. On every rollback each memguard pause the new daemon recorded
   that the old one will not load is printed (`!!! memguard: paused …`: thaw it by hand): one missing from the
   `state.json` the old daemon starts with, or one with fields the old daemon's memguard `Entry` lacks (read from
   the restored package), because the old daemon skips such entries without a word. `loadgov.toml` is restored
   when it differs; `systemctl start loadgovd` and the same
   post-check again. Exit 5 when the previous version passes it; exit 6 with `ROLLBACK FAILED` and the list of
   what failed when it does not (then fix it by hand from the backup dir, see "Panic and rollback" below).
   Unit files the new install added (for example a new project's slice) stay; they are harmless to the old daemon.
   A rollback caused by `quiet: ignoring unreadable …` means the record of the docker CPU limits still to undo
   after a quiet night (`quiet-docker.json` in the state directory) is lost, and the backup does not hold it:
   check each BuildKit builder's limit by hand (`docker inspect -f '{{.HostConfig.NanoCpus}}' <builder>`) and
   set it back with `docker update --cpus` where a quiet-night cap is still in place.

**State format change.** `packaging/deploy_check.py state-format` compares the key paths of the saved
`state.json` with the file the new daemon left: list items are merged (`jobs[].oom0`) and an object whose
values are all objects counts as a map of data keys (`slots.*`, `compile_peaks.*`), so new projects or crates
are not a format change. A field counts as new only where the saved file had a filled container without it (an
empty list or a `null` holder gives no evidence), plus any change of a top-level `v`, `version`, `schema`,
`schema_version` or `format` field, and an unreadable new file. With such a field the older daemon would drop
the saved holder and job bookkeeping (see the downgrade notes below), so the saved file is restored; the lines
are in the backup's `state-format.txt`.

**`--config`.** After a green post-check: `loadgovd --check-config site/loadgov.toml` (the new daemon; refused =
nothing copied, exit 8), then `install -m 0644` to `/etc/loadgov/loadgov.toml`, `systemctl reload loadgovd` and a
short check (active, journal, schema). If that fails, the saved config is put back and reloaded (exit 8); the
package stays. A setting that only applies at start needs a restart; a new project's slice needs another
`install.sh` run.

**Exit codes:** 0 green, 2 usage, 3 refused (see below), 4 preflight refused, 5 rolled back, 6 rollback failed,
7 gate red, 8 config stage failed, 9 nothing installed (the turn did not start, the checkout changed during the slot wait, or the frozen copy did not verify). Each backup dir holds
`report.txt`, `result` (`green`, `rolled-back`, `rollback-failed`, `config-restored`, `not-started`) and the check outputs.
`/var/lib/loadgov/deploy/deployed` holds the last commit that passed the post-check.

**Tests never reach the host.** Every command and path of the script comes from one switch,
`LOADGOV_DEPLOY_ROOT=<dir>`: with it, the commands are `<dir>/bin/<name>` and every path is under `<dir>`, and
the dir must hold a `.loadgov-deploy-sandbox` file. Without it, the script refuses (exit 3) when `PYTEST_*` is
set or a `pytest` process is among its ancestors. `tests/unit/test_deploy.py` runs it against such a sandbox.

**Home Assistant stays a runbook.** The integration in `custom_components/loadgov/` is not part of this
pipeline: the Supervisor restarts Home Assistant, so its update stays the manual, owner-approved runbook in
[ha/README.md, "Install"](../ha/README.md#install), with the owner's approval before anything changes there.

## 5. Panic and rollback

```bash
sed -i -E 's/^(enforce)[[:space:]]*=[[:space:]]*true/\1 = false/' /etc/loadgov/loadgov.toml
systemctl restart loadgovd
loadctl status --json | jq '.stopped'          # nothing should stay stopped
loadgovd --recover --force                      # only with the daemon stopped: thaws the whole registry
```

`systemctl disable --now loadgovd` removes the daemon; the last cpu cap stays in place, and the lock files and
client scopes are untouched.

Downgrading to a daemon older than the queue view: the new `key` and `job_kind` fields in `state.json` are unknown to it, so it drops the saved holder and job bookkeeping on start (client locks stay held by their clients).

Downgrading to a daemon older than the job endings (ILM-33): the saved running jobs carry the new `oom0` and `oom` fields, which the older daemon cannot load, so it drops them on start (their scopes keep running; the slot rule frees what they held).

## REST clients: tokens and scopes

Every REST caller has its own token and a scope. Home Assistant keeps the single `LOADGOV_REST_TOKEN` line: it is
client `default`, scope `owner`, and nothing changes for it. A service that only reads gets a named entry with
`scope=read`: a read token can call `GET` endpoints only, and every write path answers `403` `read_only`.

**Create a read token for a client** (neutral name `fleet`). Generate the token and keep it out of git and chat:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Add one line with that token to `/etc/loadgov/tokens.env` (mode 0600, owner root), next to the existing ones:

```
LOADGOV_REST_CLIENT=fleet <the-new-token> scope=read
```

Names are unique and `[a-z0-9-]{1,32}` (`default` belongs to the single-token line); a token is at least 43
characters and belongs to one client. Then reload the daemon (`systemctl reload loadgovd`, SIGHUP): it re-reads the
file, and a bad file is refused and logged while the working tokens stay. Check with the client's token:
`GET /v1/runs?limit=1` answers `200` and `POST /v1/set` answers `403` `read_only`. Give the token to the client
through its own secret store.

**Rotate it.** Generate a new token and add it as a second entry (`fleet-2`), reload, switch the client over, then
delete the old line and reload again: there is no gap. (Replacing the token in the one line works too, but the old
token stops at the reload, before the client has the new one.) The audit log's `client` field shows which names
still call.

**Remove a client** by deleting its line and reloading. A change of `scope` takes effect the same way.

## Multi-host readiness

loadgov runs one `loadgovd` per host, and each daemon decides only for its own host: its limits, slots, memory
guard and alerts never look at another machine. Every host has an id (`[host] id`, default the hostname; see
the README "Configure for your site"), and status, audit lines and alerts carry it. Adding a host is
configuration: install the package there and set its own `[host] id`, REST and `[ha]` options. The fleet view that collects
every host is read-only (docs/protocol.md, Fleet); see "Add a host to the fleet" below.

## Add a host to the fleet

The fleet view shows this host and every host listed under `[[fleet]]`; it only reads, each host's own `loadgovd`
decides for that host (docs/protocol.md, Fleet). Adding a host is configuration, no code change. The addresses
below are documentation addresses.

1. **Install loadgov on the new host** (sections 1 to 3 above). It runs in observe mode until you turn enforcement
   on.
2. **Set its `[host]` table** in `/etc/loadgov/loadgov.toml`: `id = "build-b"` (the id the viewers will use) and
   `mode = "govern"` for a host whose own daemon enforces, or `"monitor"` for one that is only watched (every
   enforce flag is forced off). Restart `loadgovd` for a new id.
3. **Enable its REST surface with a token** (`[rest] enabled = true`, `bind = "192.0.2.20"`, and `allow` containing
   the viewing host's address), and put a new `LOADGOV_REST_TOKEN` in its `/etc/loadgov/tokens.env` (mode 0600).
4. **Add it on the viewing host(s):** in the viewer's `loadgov.toml`

   ```toml
   [[fleet]]
   id = "build-b"
   url = "http://192.0.2.20:7420"
   token_env = "LOADGOV_TOKEN_BUILD_B"
   mode = "govern"
   ```

   and, in the viewer's `/etc/loadgov/tokens.env`, `LOADGOV_TOKEN_BUILD_B=<the new host's token>`. The token is never
   in the TOML. Check with `loadgovd --check-config`, then reload (`systemctl reload loadgovd` or SIGHUP; `[[fleet]]`
   is live on reload).
5. **Verify:** `loadctl fleet status` lists the host with its level, load per core, slots and image queue, and `ok`
   with an age. `DOWN` names the reason (`timeout`, `connection refused`, `HTTP 401` for a wrong token or a source
   address that is not in `allow`); `id mismatch` means the host reports a different `[host] id` than the registry `id`.

REST is plain HTTP with a bearer token: use `https://` behind a reverse proxy if the path is not trusted.

A future infrastructure role `loadgov` is meant to do steps 1 to 3 and the viewer entry from one inventory. It does
not exist yet; until then follow the steps above.
