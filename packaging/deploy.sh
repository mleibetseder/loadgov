#!/usr/bin/env bash
# Deploy this checkout to the host as a pipeline: preflight, backup, install, post-check, automatic rollback
# (ILM-21, docs/deployment.md "Deploy pipeline"). Run as root from the checkout you deploy.
#   packaging/deploy.sh --project NAME --gate        run the unit and lint gate, write its evidence, stop
#   packaging/deploy.sh --project NAME               deploy the checkout (it must be at --ref, default main)
#   packaging/deploy.sh --project NAME --dry-run     print the plan with every command, touch nothing
# The install turn installs from a frozen copy of the gated commit (git archive, tree-verified), not the checkout.
# Options: --ref REF (default main), --direct (no heavy-slot turn of its own), --config (also copy
# site/loadgov.toml to the config path, check it and reload). Backups are never deleted.
# Exit: 0 green; 2 usage; 3 refused (test context without a sandbox); 4 preflight refused; 5 failed and rolled
# back; 6 the rollback failed too; 7 gate red; 8 the --config stage failed and the old config is back;
# 9 nothing installed: the turn did not start or the checkout changed during the wait or the frozen copy did not verify. Other codes: loadctl run.
#
# LOADGOV_DEPLOY_ROOT=DIR (a directory holding .loadgov-deploy-sandbox) runs the whole pipeline against a
# sandbox: every command is DIR/bin/<name> and every path is under DIR. Under pytest the script refuses to
# run without one, so a unit test can never reach the real host.
set -euo pipefail

self="$(cd "$(dirname "$0")" && pwd -P)/$(basename "$0")"
here=$(dirname "$self")
helper=("python3" "-I" "$here/deploy_check.py")

die() { echo "deploy.sh: $*" >&2; exit "${2:-2}"; }
refuse() { echo "deploy.sh: refused: $1" >&2; exit 3; }

# --- arguments ---
ref=main project="" direct=0 dry=0 gate=0 config=0 turn="" backup="" sha="" repo_arg=""
while [ $# -gt 0 ]; do
  case "$1" in
    --ref) shift; ref=${1:?deploy.sh: --ref needs a ref} ;;
    --project) shift; project=${1:?deploy.sh: --project needs a name} ;;
    --direct) direct=1 ;;
    --dry-run) dry=1 ;;
    --gate) gate=1 ;;
    --config) config=1 ;;
    --_turn) shift; turn=${1:?} ;;     # internal: the part that runs inside the heavy-slot turn
    --_backup) shift; backup=${1:?} ;;
    --_sha) shift; sha=${1:?} ;;
    --_repo) shift; repo_arg=${1:?} ;;   # the turn runs from a copy of this script in the backup dir
    -h|--help) sed -n '2,17p' "$self" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument $1" ;;
  esac
  shift
done
[ -n "$project" ] || die "--project NAME is required (the project the heavy-slot turns are booked on)"

# --- the boundary: a sandbox, or the real host only outside a test run ---
under_pytest() {
  [ -n "${PYTEST_CURRENT_TEST:-}${PYTEST_VERSION:-}" ] && return 0
  local pid=$$ stat ppid arg prev
  while [ "$pid" -gt 1 ]; do
    prev=""
    while IFS= read -r -d '' arg; do
      case "${arg##*/}" in pytest|pytest-*|py.test) return 0 ;; esac
      [ "$prev" = -m ] && [ "$arg" = pytest ] && return 0
      prev=$arg
    done 2>/dev/null < "/proc/$pid/cmdline" || true
    stat=$(cat "/proc/$pid/stat" 2>/dev/null) || return 1
    read -r _ ppid _ <<< "${stat##*) }"
    pid=$ppid
  done
  return 1
}

root=${LOADGOV_DEPLOY_ROOT:-}
if [ -n "$root" ]; then
  [ -d "$root" ] && [ -f "$root/.loadgov-deploy-sandbox" ] || refuse "LOADGOV_DEPLOY_ROOT=$root is not a sandbox (no .loadgov-deploy-sandbox)"
  root=$(cd "$root" && pwd -P)
  [ "$root" != / ] || refuse "LOADGOV_DEPLOY_ROOT=/ is the host"
  repo=$root/repo
  systemctl=$root/bin/systemctl journalctl=$root/bin/journalctl loadctl=$root/bin/loadctl uv=$root/bin/uv
  loadgovd=$root/bin/loadgovd
  prefix=$root/opt/loadgov conf=$root/etc/loadgov/loadgov.toml unitdir=$root/etc/systemd/system
  statedir=$root/var/lib/loadgov proc=$root/proc heavylock=$root/run/lock/host-heavy-slot.lock
  settle=${LOADGOV_DEPLOY_SETTLE_S:-0}
else
  under_pytest && refuse "running under pytest without LOADGOV_DEPLOY_ROOT: a unit test never touches the host"
  repo=${repo_arg:-$(dirname "$here")}
  systemctl=systemctl journalctl=journalctl loadctl=loadctl uv=uv
  loadgovd=/opt/loadgov/.venv/bin/loadgovd
  prefix=/opt/loadgov conf=/etc/loadgov/loadgov.toml unitdir=/etc/systemd/system
  statedir=/var/lib/loadgov proc=/proc heavylock=/run/lock/host-heavy-slot.lock
  settle=${LOADGOV_DEPLOY_SETTLE_S:-15}
fi
state=$statedir/state.json
deploydir=$statedir/deploy
gates=$deploydir/gates
units=(loadgovd.service build-work.slice loadgov-image-runner.service loadgov-image-runner.timer)
dropin=system.slice.d/50-loadgov-memorymin.conf
smoke_label="" frozen="" frozen_made=0 install_sh=""

say() { echo "deploy: $*"; if [ -n "$backup" ] && [ -d "$backup" ]; then echo "$*" >> "$backup/report.txt"; fi; }
loud() {
  local line
  for line in "$@"; do
    echo "deploy: !!! $line" >&2
    if [ -n "$backup" ] && [ -d "$backup" ]; then echo "!!! $line" >> "$backup/report.txt"; fi
  done
}

resolve() { git -C "$repo" rev-parse --verify --quiet "$ref^{commit}"; }

# ============================== dry run: the plan, nothing runs ==============================
plan() {
  local s t b h
  s=$(resolve || echo "<$ref>")
  t=${s:0:7}
  b="$deploydir/backups/<UTC time>-${s:0:12}"
  h="python3 -I $b/bin/deploy_check.py"
  if [ "$direct" -eq 1 ]; then
    turn_cmd=""
  else
    turn_cmd="$loadctl run --kind gate --project $project --label"
  fi
  echo "deploy plan (dry run: nothing is run or written)"
  echo "  repo $repo, ref $ref = $s, project $project, mode $([ "$direct" -eq 1 ] && echo direct || echo heavy-slot turn)"
  if [ "$gate" -eq 1 ]; then
    echo "stage gate:"
    echo "  git -C $repo status --porcelain        (must be empty; HEAD must be $s)"
    if [ -n "$turn_cmd" ]; then
      echo "  $turn_cmd deploy-gate-$t -- $self --_turn gate --_sha $s --project $project"
    else
      echo "  flock --nonblock $heavylock true   (refuse while a heavy job holds it, unless inside a gate turn)"
    fi
    echo "  (cd $repo && nice -n 10 $uv run --locked pytest tests/unit)"
    echo "  (cd $repo && nice -n 10 $uv run --locked ruff check)"
    echo "  (cd $repo && nice -n 10 $uv run --locked ruff format --check)"
    echo "  ${helper[*]} gate-write $gates/$s.json --commit $s --tree <HEAD^{tree}> --step ..."
    return 0
  fi
  echo "stage 1 preflight:"
  echo "  git -C $repo status --porcelain        (must be empty; HEAD must be $s)"
  echo "  ${helper[*]} gate-check $gates/$s.json --commit $s --tree <HEAD^{tree}>"
  echo "  $loadctl image list --json | ${helper[*]} image-idle -"
  echo "  $loadctl status --json | ${helper[*]} slot-note -"
  echo "  $systemctl is-active --quiet loadgovd; test -d $prefix/.venv"
  echo "stage 2 backup dir $b:"
  echo "  install $self $here/deploy_check.py $b/bin/   (the turn runs these gated copies)"
  echo "stage 3 install:"
  [ -n "$turn_cmd" ] && echo "  $turn_cmd deploy-$t -- $b/bin/deploy.sh --_turn install --_repo $repo --_backup $b --_sha $s --project $project"
  echo "  in the turn: the checkout must still be clean at $s with the gated tree, else exit 9"
  echo "  freeze: mkdir $b/src (refuses when it exists); git -C $repo archive --format=tar $s | tar -x -C $b/src"
  echo "  git -C $repo ls-tree -r -z $s | $h tree-verify $b/src   (the copy must equal the gated tree, else exit 9)"
  echo "  cp -a $repo/ui/dist $b/src/ui/dist   (only an existing UI build: it is not in git)"
  echo "  cp -a $state $conf $b/;  cp -a $prefix $b/opt;  cp -a $unitdir/{$(IFS=,; echo "${units[*]}"),build-work-*.slice,$dropin} $b/units/"
  echo "  $loadctl status --json > $b/before.status.json; $loadctl image list --json > $b/before.image.json"
  echo "  $systemctl show loadgovd -p InvocationID --value > $b/before.invocation"
  echo "  nice -n 10 $b/src/packaging/install.sh   (the frozen copy: nothing after the freeze reads $repo)"
  echo "stage 4 post-check (after ${settle} s):"
  echo "  $systemctl is-active --quiet loadgovd; $systemctl show loadgovd -p InvocationID --value  (must differ)"
  echo "  $journalctl _SYSTEMD_INVOCATION_ID=<id> -o cat --no-pager | $h journal -"
  echo "  $loadctl status --json | $h schema - --site-packages $prefix/.venv/lib/python3*/site-packages"
  echo "  $h compare $b/before.status.json $b/before.image.json <status> <image> --proc-root $proc"
  echo "  $loadctl run --kind light --project $project --label deploy-smoke-$t -- true"
  echo "  $systemctl list-units --all --plain --no-legend 'loadgov-light-deploy-smoke-$t-*'   (must be empty)"
  if [ "$config" -eq 1 ]; then
    echo "stage 4b config:"
    echo "  $loadgovd --check-config $b/src/site/loadgov.toml; install -m 0644 $b/src/site/loadgov.toml $conf"
    echo "  $systemctl reload loadgovd; post-check (daemon, journal, schema)"
  fi
  echo "  at the end of the turn, green or not: rm -rf $b/src (only the copy this turn made, by that exact path)"
  echo "stage 5 rollback (only when stage 3 or 4 fails):"
  echo "  trap '' INT TERM; $systemctl stop loadgovd"
  echo "  cp -a $b/opt $prefix.rollback-<time>; mv -T $prefix $prefix.failed-<time>; mv -T $prefix.rollback-<time> $prefix"
  echo "  mv $prefix.failed-<time> $b/failed-opt; install -m 0644 $b/units/* $unitdir/"
  echo "  $systemctl daemon-reload"
  echo "  $h state-format $b/state.json $state   (changed: install -m 0644 $b/state.json $state)"
  echo "  $h paused-lost $state $b/state.after.json --site-packages <restored>   (pauses the old daemon will not load)"
  echo "  $systemctl start loadgovd; post-check again; exit 5 (or 6 when the rollback fails)"
  echo "done: echo $s > $deploydir/deployed; list $deploydir/backups (none deleted)"
}

if [ "$dry" -eq 1 ]; then
  plan
  exit 0
fi
[ -n "$root" ] || [ "$(id -u)" -eq 0 ] || die "run as root"

# ============================== preflight ==============================
checkout_errors() {  # prints one line per problem; the target commit is in $sha afterwards
  local head
  if [ -n "$(git -C "$repo" status --porcelain 2>&1)" ]; then
    echo "checkout: $repo is not clean (git status --porcelain)"
  fi
  sha=$(resolve) || { echo "checkout: unknown ref $ref"; return 0; }
  head=$(git -C "$repo" rev-parse HEAD)
  [ "$head" = "$sha" ] || echo "checkout: HEAD is $head, not $ref ($sha)"
}

preflight() {
  local errs=() line image status tree
  while IFS= read -r line; do errs+=("$line"); done < <(checkout_errors)
  sha=$(resolve) || sha=""
  if [ -n "$sha" ]; then
    tree=$(git -C "$repo" rev-parse "$sha^{tree}")
    while IFS= read -r line; do errs+=("$line"); done < <("${helper[@]}" gate-check "$gates/$sha.json" --commit "$sha" --tree "$tree" || true)
  fi
  if image=$("$loadctl" image list --json); then
    while IFS= read -r line; do errs+=("$line"); done < <(printf '%s' "$image" | "${helper[@]}" image-idle - || true)
  else
    errs+=("image: loadctl image list --json failed")
  fi
  if status=$("$loadctl" status --json); then
    slot=$(printf '%s' "$status" | "${helper[@]}" slot-note - || echo "heavy slot: unreadable")
    say "preflight: $slot"
  else
    errs+=("daemon: loadctl status --json failed")
  fi
  "$systemctl" is-active --quiet loadgovd || errs+=("daemon: loadgovd is not active before the deploy")
  [ -d "$prefix/.venv" ] || errs+=("install: no previous install at $prefix to roll back to")
  if [ "${#errs[@]}" -gt 0 ]; then
    for line in "${errs[@]}"; do echo "deploy: preflight refused: $line" >&2; done
    exit 4
  fi
  say "preflight: checkout clean at $sha, gate evidence green, no image job running, loadgovd active"
}

# ============================== backup ==============================
make_backup_dir() {  # before the slot wait: the dir, gated copies of this script and its helper, meta
  backup="$deploydir/backups/$(date -u +%Y%m%dT%H%M%SZ)-${sha:0:12}"
  install -d -m 0700 "$backup" "$backup/bin"
  install -m 0755 "$self" "$backup/bin/deploy.sh"
  install -m 0644 "$here/deploy_check.py" "$backup/bin/deploy_check.py"
  {
    echo "target=$sha"
    echo "ref=$ref"
    echo "previous=$(cat "$deploydir/deployed" 2>/dev/null || echo unknown)"
    echo "at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "slot=${slot:-}"
  } > "$backup/meta"
  say "backup dir: $backup"
}

backup_files() {  # inside the turn, just before install.sh: what a rollback restores
  local u f
  install -d -m 0700 "$backup/units/system.slice.d"
  if [ -f "$state" ]; then cp -a "$state" "$backup/state.json"; fi
  if [ -f "$conf" ]; then cp -a "$conf" "$backup/loadgov.toml"; fi
  cp -a "$prefix" "$backup/opt"
  for u in "${units[@]}" "$dropin"; do
    if [ -f "$unitdir/$u" ]; then cp -a "$unitdir/$u" "$backup/units/$u"; fi
  done
  for f in "$unitdir"/build-work-*.slice; do
    if [ -f "$f" ]; then cp -a "$f" "$backup/units/"; fi
  done
  say "backup: state.json, loadgov.toml, $prefix as opt/ and the unit files in $backup"
}

# ============================== post-check ==============================
site_packages() {
  local d
  for d in "$prefix"/.venv/lib/python3*/site-packages; do
    if [ -f "$d/loadgov/protocol.py" ]; then echo "$d"; return 0; fi
  done
  echo "$prefix/.venv/lib/python3/site-packages"
}

postcheck() {  # $1: output dir; prints nothing; fills the global array fails
  local out=$1 inv line left
  fails=()
  install -d -m 0700 "$out"
  if [ "$settle" -gt 0 ]; then sleep "$settle"; fi
  "$systemctl" is-active --quiet loadgovd || fails+=("daemon: loadgovd is not active")
  inv=$("$systemctl" show loadgovd -p InvocationID --value 2>/dev/null || true)
  echo "$inv" > "$out/invocation"
  if [ -z "$inv" ] || [ "$inv" = "$(cat "$backup/before.invocation")" ]; then
    fails+=("daemon: loadgovd was not restarted (invocation ${inv:-none})")
  fi
  if [ -n "$inv" ] && "$journalctl" "_SYSTEMD_INVOCATION_ID=$inv" -o cat --no-pager > "$out/journal.txt" 2>&1; then
    while IFS= read -r line; do
      case "$line" in note:*) say "${line#note: }" ;; *) fails+=("$line") ;; esac
    done < <("${helper[@]}" journal "$out/journal.txt" || true)
  else
    fails+=("journal: journalctl failed for invocation ${inv:-none}")
  fi
  if "$loadctl" status --json > "$out/status.json" && "$loadctl" image list --json > "$out/image.json"; then
    while IFS= read -r line; do fails+=("$line"); done < <(
      "${helper[@]}" schema "$out/status.json" --site-packages "$(site_packages)" 2>&1 || true
      "${helper[@]}" compare "$backup/before.status.json" "$backup/before.image.json" \
        "$out/status.json" "$out/image.json" --proc-root "$proc" 2>&1 || true
    )
  else
    fails+=("schema: loadctl status --json or image list --json failed")
  fi
  if ! "$loadctl" run --kind light --project "$project" --label "$smoke_label" -- true > "$out/smoke.txt" 2>&1; then
    fails+=("smoke: loadctl run --kind light -- true failed ($(tail -n 1 "$out/smoke.txt"))")
  fi
  left=$("$systemctl" list-units --all --plain --no-legend "loadgov-light-$smoke_label-*" 2>/dev/null || true)
  [ -z "$left" ] || fails+=("smoke: a scope was left behind: $left")
}

# ============================== rollback ==============================
rollback() {
  local rb=() line ts aside fresh
  trap '' INT TERM  # a Ctrl-C or kill must not stop it halfway (for example with no $prefix at all)
  loud "ROLLBACK to the backup in $backup"
  "$systemctl" stop loadgovd || rb+=("systemctl stop loadgovd failed")
  if [ -f "$state" ]; then cp -a "$state" "$backup/state.after.json"; fi
  # Copy the backup next to $prefix first, then two renames on one filesystem: $prefix is missing only between.
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  aside="$prefix.failed-$ts" fresh="$prefix.rollback-$ts"
  # mv -T: never move a tree *into* an existing directory of that name.
  if [ -e "$fresh" ]; then  # never copy into, or remove, a tree this rollback did not make
    rb+=("$fresh already exists; $prefix left as it is")
  elif ! cp -a "$backup/opt" "$fresh"; then
    rm -rf "$fresh"  # only the partial copy this rollback just made
    rb+=("could not copy $backup/opt to $fresh; $prefix left as it is")
  elif [ -e "$prefix" ] && ! mv -T "$prefix" "$aside"; then
    rb+=("could not rename $prefix to $aside; the restored copy waits in $fresh")
  elif ! mv -T "$fresh" "$prefix"; then
    if [ -e "$aside" ] && [ ! -e "$prefix" ] && mv -T "$aside" "$prefix"; then
      rb+=("could not rename $fresh to $prefix; renamed the new install back to $prefix (the restored copy waits in $fresh)")
    else
      rb+=("could not rename $fresh to $prefix; the new install is in $aside, the restored copy in $fresh")
    fi
  elif [ -e "$aside" ]; then
    mv "$aside" "$backup/failed-opt" || say "rollback: the failed install stays in $aside"
  fi
  for line in "$backup"/units/*; do
    if [ -f "$line" ]; then install -m 0644 "$line" "$unitdir/" || rb+=("could not restore $line"); fi
  done
  if [ -f "$backup/units/$dropin" ]; then
    install -m 0644 "$backup/units/$dropin" "$unitdir/$dropin" || rb+=("could not restore $dropin")
  fi
  "$systemctl" daemon-reload || rb+=("systemctl daemon-reload failed")
  if [ -f "$backup/state.json" ] && [ -f "$backup/state.after.json" ]; then
    if "${helper[@]}" state-format "$backup/state.json" "$backup/state.after.json" > "$backup/state-format.txt"; then
      say "rollback: state.json format unchanged; kept the current one"
    elif [ "$?" -eq 1 ]; then
      install -m 0644 "$backup/state.json" "$state" || rb+=("could not restore state.json")
      say "rollback: state.json format changed ($(paste -sd ';' "$backup/state-format.txt")); restored the backup"
    else
      say "rollback: the saved state.json is unreadable; kept the current one"
    fi
  fi
  # Every rollback: pauses the new daemon made that the old one will not load (missing from the file it reads,
  # or with fields its memguard Entry does not have: memguard.restore skips those without a word).
  if [ -f "$backup/state.after.json" ] && [ -f "$state" ]; then
    while IFS= read -r line; do loud "$line"; done < <(
      "${helper[@]}" paused-lost "$state" "$backup/state.after.json" --site-packages "$(site_packages)" 2>&1 || true)
  fi
  if [ -f "$backup/loadgov.toml" ] && ! cmp -s "$backup/loadgov.toml" "$conf"; then
    install -m 0644 "$backup/loadgov.toml" "$conf" || rb+=("could not restore $conf")
    say "rollback: restored $conf"
  fi
  "$systemctl" start loadgovd || rb+=("systemctl start loadgovd failed")
  postcheck "$backup/rollback"
  rb+=("${fails[@]+"${fails[@]}"}")
  if [ "${#rb[@]}" -gt 0 ]; then
    loud "ROLLBACK FAILED: the host may run a broken loadgovd. Fix by hand from $backup:" "${rb[@]}"
    echo rollback-failed > "$backup/result"
    return 6
  fi
  loud "rolled back: the previous version runs again and passed the post-check"
  echo rolled-back > "$backup/result"
  return 5
}

# ============================== the parts inside the heavy-slot turn ==============================
turn_checkout_errors() {  # inside the turn: still the gated commit and tree, nothing changed during the wait
  local tree
  checkout_errors
  tree=$(git -C "$repo" rev-parse "HEAD^{tree}")
  "${helper[@]}" gate-check "$gates/$sha.json" --commit "$sha" --tree "$tree" || true
}

freeze_findings() {  # $1 name, $2 exit code, $3 output of a helper check: it passes only with exit 0 and no output
  local line
  if [ -n "$3" ]; then
    while IFS= read -r line; do freeze_errs+=("frozen: ${line#frozen: }"); done <<< "$3"
  fi
  if [ "$2" -ne 0 ] && [ -z "$3" ]; then freeze_errs+=("frozen: $1 failed (exit $2) and reported nothing"); fi
}

freeze() {  # fills freeze_errs; the copy comes from git archive: it reads the object store, never the work tree
  local tree out rc
  freeze_errs=()
  frozen="$backup/src"
  tree=$(git -C "$repo" rev-parse "$sha^{tree}") || { freeze_errs+=("frozen: no tree for $sha"); return 0; }
  out=$("${helper[@]}" gate-check "$gates/$sha.json" --commit "$sha" --tree "$tree") && rc=0 || rc=$?
  freeze_findings "gate-check" "$rc" "$out"
  if [ -e "$frozen" ] || [ -L "$frozen" ]; then  # never copy into, or remove, a tree this run did not make
    freeze_errs+=("frozen: $frozen already exists; not copying into a tree this run did not make")
    return 0
  fi
  [ "${#freeze_errs[@]}" -eq 0 ] || return 0
  mkdir -m 0700 "$frozen" || { freeze_errs+=("frozen: could not create $frozen"); return 0; }
  frozen_made=1  # from here on cleanup_frozen may remove $frozen, and only that path
  if ! git -C "$repo" archive --format=tar "$sha" | tar -x -C "$frozen"; then
    freeze_errs+=("frozen: git archive $sha failed")
    return 0
  fi
  # Fail closed: a crash, a non-zero exit or any output of the verifier refuses (pipefail covers git ls-tree too).
  out=$(git -C "$repo" ls-tree -r -z "$sha" | "${helper[@]}" tree-verify "$frozen") && rc=0 || rc=$?
  freeze_findings "tree-verify" "$rc" "$out"
  [ "${#freeze_errs[@]}" -eq 0 ] || return 0
  # The UI build is not in git (ui/README.md): carry an existing one over, so the install matches what it did before.
  # It is the one thing read from the live checkout, so its content hash goes into report.txt.
  if [ -d "$repo/ui/dist" ] && [ ! -e "$frozen/ui/dist" ]; then
    install -d -m 0755 "$frozen/ui"
    if cp -a "$repo/ui/dist" "$frozen/ui/dist" \
      && out=$(cd "$frozen/ui/dist" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum | sha256sum) \
      && [ -n "$out" ]; then
      say "freeze: ui/dist carried over from the checkout, sha256 ${out%% *}"
    else
      freeze_errs+=("frozen: could not copy or hash $repo/ui/dist")
    fi
  fi
  install_sh=$frozen/packaging/install.sh
  [ -f "$install_sh" ] || freeze_errs+=("frozen: packaging/install.sh is not in $sha")
}

# shellcheck disable=SC2329  # called by the EXIT trap
cleanup_frozen() {  # EXIT trap of the install turn: only the copy freeze made, by its exact path, never a wildcard
  if [ "$frozen_made" -eq 1 ] && [ "$frozen" = "$backup/src" ] && [ -d "$frozen" ] && [ ! -L "$frozen" ]; then
    rm -rf -- "$frozen" || say "cleanup: could not remove $frozen"
  fi
}

turn_install() {
  local rc=0 line errs=()
  smoke_label="deploy-smoke-${sha:0:7}"
  trap cleanup_frozen EXIT
  while IFS= read -r line; do errs+=("$line"); done < <(turn_checkout_errors)
  [ -d "$prefix/.venv" ] || errs+=("install: no previous install at $prefix to roll back to")
  if [ "${#errs[@]}" -eq 0 ]; then
    freeze  # not in a subshell: it sets $frozen, $frozen_made and $install_sh
    errs+=("${freeze_errs[@]+"${freeze_errs[@]}"}")
  fi
  if [ "${#errs[@]}" -gt 0 ]; then
    loud "install refused inside the turn, nothing was installed:" "${errs[@]}"
    echo not-started > "$backup/result"
    return 9
  fi
  backup_files
  if ! "$loadctl" status --json > "$backup/before.status.json" \
    || ! "$loadctl" image list --json > "$backup/before.image.json" \
    || ! "$systemctl" show loadgovd -p InvocationID --value > "$backup/before.invocation"; then
    loud "install: could not take the before snapshot; nothing was installed"
    echo not-started > "$backup/result"
    return 9
  fi
  echo started > "$backup/result"
  say "install: nice -n 10 $install_sh, the frozen copy of $sha (log $backup/install.log)"
  nice -n 10 "$install_sh" > "$backup/install.log" 2>&1 || rc=$?
  if [ "$rc" -ne 0 ]; then
    fails=("install: install.sh exited $rc ($(tail -n 1 "$backup/install.log"))")
  else
    postcheck "$backup/after"
  fi
  # install.sh ran from the frozen copy: a change to the checkout after the freeze has no effect on it.
  if [ "${#fails[@]}" -gt 0 ]; then
    loud "post-check FAILED:" "${fails[@]}"
    rollback || return $?
  fi
  say "post-check: green (daemon restarted, journal clean, status valid, holders and jobs re-adopted, image queue unchanged, backstop, smoke)"
  echo "$sha" > "$deploydir/deployed"
  if [ "$config" -eq 1 ]; then
    stage_config || return $?
  fi
  echo green > "$backup/result"
}

stage_config() {
  local src=$frozen/site/loadgov.toml line errs=() inv
  [ -f "$src" ] || { loud "config: no $src"; echo config-restored > "$backup/result"; return 8; }
  if ! "$loadgovd" --check-config "$src" > "$backup/check-config.txt" 2>&1; then
    loud "config: check-config refused $src; nothing copied:" "$(cat "$backup/check-config.txt")"
    echo config-restored > "$backup/result"
    return 8
  fi
  if cmp -s "$src" "$conf"; then say "config: $conf already matches; no reload"; return 0; fi
  install -m 0644 "$src" "$conf"
  "$systemctl" reload loadgovd || errs+=("config: systemctl reload loadgovd failed")
  if [ "$settle" -gt 0 ]; then sleep "$settle"; fi
  "$systemctl" is-active --quiet loadgovd || errs+=("config: loadgovd is not active after the reload")
  inv=$(cat "$backup/after/invocation")
  "$journalctl" "_SYSTEMD_INVOCATION_ID=$inv" -o cat --no-pager > "$backup/config-journal.txt" 2>&1 || true
  while IFS= read -r line; do
    case "$line" in note:*) say "config ${line#note: }" ;; *) errs+=("config $line") ;; esac
  done < <("${helper[@]}" journal "$backup/config-journal.txt" || true)
  if "$loadctl" status --json > "$backup/config-status.json"; then
    while IFS= read -r line; do errs+=("config $line"); done < <("${helper[@]}" schema "$backup/config-status.json" --site-packages "$(site_packages)" 2>&1 || true)
  else
    errs+=("config: loadctl status --json failed")
  fi
  if [ "${#errs[@]}" -gt 0 ]; then
    loud "config stage FAILED; putting the old config back:" "${errs[@]}"
    if [ -f "$backup/loadgov.toml" ]; then install -m 0644 "$backup/loadgov.toml" "$conf"; fi
    "$systemctl" reload loadgovd || loud "config: the reload with the old config failed too"
    echo config-restored > "$backup/result"
    return 8
  fi
  say "config: $src installed as $conf and reloaded"
}

turn_gate() {
  local tree out rc errs=() steps=() name
  while IFS= read -r name; do errs+=("$name"); done < <(checkout_errors)
  if [ "${#errs[@]}" -gt 0 ]; then
    printf 'deploy: gate refused inside the turn: %s\n' "${errs[@]}" >&2
    return 7
  fi
  tree=$(git -C "$repo" rev-parse "$sha^{tree}")
  out="$gates/$sha.d"
  install -d -m 0755 "$out"
  for name in pytest ruff-check ruff-format; do
    rc=0
    case $name in
      pytest) (cd "$repo" && nice -n 10 "$uv" run --locked pytest tests/unit) > "$out/$name.log" 2>&1 || rc=$? ;;
      ruff-check) (cd "$repo" && nice -n 10 "$uv" run --locked ruff check) > "$out/$name.log" 2>&1 || rc=$? ;;
      ruff-format) (cd "$repo" && nice -n 10 "$uv" run --locked ruff format --check) > "$out/$name.log" 2>&1 || rc=$? ;;
    esac
    echo "gate: $name exited $rc; $(tail -n 1 "$out/$name.log")"
    steps+=(--step "$name" "$rc" "$out/$name.log")
  done
  while IFS= read -r name; do errs+=("$name"); done < <(checkout_errors)
  if [ "${#errs[@]}" -gt 0 ]; then
    printf 'deploy: gate changed the checkout: %s\n' "${errs[@]}" >&2
    return 7
  fi
  "${helper[@]}" gate-write "$gates/$sha.json" --commit "$sha" --tree "$tree" "${steps[@]}" || return 7
}

# ============================== main ==============================
fails=() freeze_errs=()
case "$turn" in
  install) turn_install; exit $? ;;
  gate) turn_gate; exit $? ;;
  "") ;;
  *) die "unknown turn $turn" ;;
esac

if [ "$gate" -eq 1 ]; then
  errs=()
  while IFS= read -r line; do errs+=("$line"); done < <(checkout_errors)
  if [ "${#errs[@]}" -gt 0 ]; then
    printf 'deploy: gate refused: %s\n' "${errs[@]}" >&2
    exit 4
  fi
  sha=$(resolve)
  if [ "$direct" -eq 1 ] && [ -e "$heavylock" ]; then
    case "${LOADGOV_JOB:-}" in
      loadgov-gate-*) ;;  # already inside a heavy-slot turn of its own
      *) # a momentary probe: take the lock non-blocking and drop it at once, never keep it
        if ! flock --nonblock "$heavylock" true; then
          echo "deploy: gate refused: a heavy job holds $heavylock; wait, or run without --direct" >&2
          exit 4
        fi ;;
    esac
  fi
  install -d -m 0755 "$gates"
  inner=("$self" --_turn gate --_sha "$sha" --ref "$sha" --project "$project")
  rc=0
  if [ "$direct" -eq 1 ]; then
    "${inner[@]}" || rc=$?
  else
    "$loadctl" run --kind gate --project "$project" --label "deploy-gate-${sha:0:7}" -- "${inner[@]}" || rc=$?
  fi
  exit "$rc"
fi

preflight
make_backup_dir
inner=("$backup/bin/deploy.sh" --_turn install --_repo "$repo" --_backup "$backup" --_sha "$sha" --ref "$sha"
  --project "$project")
[ "$config" -eq 1 ] && inner+=(--config)
rc=0
if [ "$direct" -eq 1 ]; then
  "${inner[@]}" || rc=$?
else
  say "install: as its own heavy-slot turn (loadctl run --kind gate --label deploy-${sha:0:7})"
  "$loadctl" run --kind gate --project "$project" --label "deploy-${sha:0:7}" -- "${inner[@]}" || rc=$?
fi
result=$(cat "$backup/result" 2>/dev/null || true)
case "$result" in
  ""|not-started)
    echo "deploy: the install turn did not start (exit $rc); nothing was installed. Backup: $backup" >&2
    exit 9 ;;
  started)
    loud "the install turn ended without a result (exit $rc): install.sh may have run and the rollback may not." \
      "Check $backup (report.txt, install.log) and roll back by hand"
    exit 6 ;;
esac
n=$(find "$deploydir/backups" -mindepth 1 -maxdepth 1 -type d | wc -l)
echo "deploy: result ${result:-unknown} (exit $rc); $n backup(s) under $deploydir/backups, none deleted"
exit "$rc"
