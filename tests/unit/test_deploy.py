"""packaging/deploy.sh and packaging/deploy_check.py (ILM-21), run as real bash against a sandbox.

Every run sets LOADGOV_DEPLOY_ROOT to a tmp tree holding fake systemctl, journalctl, loadctl, uv, install.sh
and loadgovd (each records its argv), a git checkout, /opt, /etc and /var/lib copies. Nothing outside tmp is
touched; the script itself refuses to run under pytest without the sandbox (tested below).
"""

from __future__ import annotations

import copy
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from loadgov.protocol import STATUS_SCHEMA, validate_status

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "packaging" / "deploy.sh"
_spec = importlib.util.spec_from_file_location("deploy_check", REPO / "packaging" / "deploy_check.py")
dc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dc)


# --- a status that passes the real schema ----------------------------------------------------------------


def _value(path: str, types: tuple):
    if str in types and (path == "level" or path.startswith("levels.")):
        return "OK"
    t = types[0]
    return {int: 0, float: 0.0, str: "x", bool: False, list: [], dict: {}, type(None): None}[t]


def _put(d: dict, path: str, v) -> None:
    *parents, last = path.split(".")
    for p in parents:
        d = d.setdefault(p, {})
    if last not in d or not isinstance(d[last], dict | list):
        d[last] = v


def item(base: str, **fields) -> dict:
    out: dict = {}
    for path, types in STATUS_SCHEMA.items():
        if path.startswith(base + "[]."):
            _put(out, path[len(base) + 3 :], _value(path, types))
    out.update(fields)
    return out


def make_status(holder=None, jobs=(), backstop_enabled=False, backstop_applied=False) -> dict:
    st: dict = {}
    for path, types in sorted(STATUS_SCHEMA.items(), key=lambda kv: kv[0].count(".")):
        if "[]" not in path and "{}" not in path:
            _put(st, path, _value(path, types))
    st["slots"]["heavy"]["holder"] = holder
    st["slots"]["heavy"]["state"] = "held" if holder else "free"
    st["jobs"] = [item("jobs", unit=u, pid=p) for u, p in jobs]
    st["backstop"]["enabled"] = backstop_enabled
    st["backstop"]["applied"] = backstop_applied
    return st


def make_image(queue=(), running=0) -> dict:
    return {
        "queued": len(queue),
        "running": running,
        "queue": [{"id": i, "state": s, "label": "l"} for i, s in queue],
    }


def test_generated_status_is_valid():
    assert validate_status(make_status("p deploy pid=1 since=t", [("u.scope", 1)], True, True)) == []


# --- the sandbox -----------------------------------------------------------------------------------------

FAKE_SYSTEMCTL = r"""#!/bin/bash
F=$LOADGOV_DEPLOY_ROOT/fake
echo "systemctl $*" >> "$F/log"
case "$1" in
  is-active) [ "$(cat "$F/active")" = active ] ;;
  show) cat "$F/invocation" ;;
  stop) if [ -f "$F/kill_on_stop" ]; then kill -INT "$PPID"; kill -TERM "$PPID"; sleep 0.2; fi
        echo inactive > "$F/active" ;;
  start) if [ -f "$F/start_fails" ]; then exit 1; fi
         echo active > "$F/active"; echo inv-rollback > "$F/invocation" ;;
  list-units) cat "$F/list-units" 2>/dev/null || true ;;
  reload) exit "$(cat "$F/reload_rc" 2>/dev/null || echo 0)" ;;
  *) exit 0 ;;
esac
"""
FAKE_JOURNALCTL = r"""#!/bin/bash
F=$LOADGOV_DEPLOY_ROOT/fake
echo "journalctl $*" >> "$F/log"
cat "$F/journal-${1#_SYSTEMD_INVOCATION_ID=}" 2>/dev/null || true
"""
FAKE_LOADCTL = r"""#!/bin/bash
F=$LOADGOV_DEPLOY_ROOT/fake
echo "loadctl $*" >> "$F/log"
inv=$(cat "$F/invocation")
case "$1" in
  status) cat "$F/status-$inv.json" 2>/dev/null || cat "$F/status.json" ;;
  image) cat "$F/image-$inv.json" 2>/dev/null || cat "$F/image.json" ;;
  run) label=""
       while [ "$1" != -- ]; do [ "$1" = --label ] && label=$2; shift; done; shift
       case "$label" in deploy-smoke-*) exit "$(cat "$F/smoke_rc-$inv" 2>/dev/null || echo 0)" ;; esac
       if [ -f "$F/during_wait" ]; then bash "$F/during_wait"; rm "$F/during_wait"; fi  # the slot wait
       exec "$@" ;;
esac
"""
FAKE_INSTALL = r"""#!/bin/bash
F=$LOADGOV_DEPLOY_ROOT/fake
echo "install.sh $*" >> "$F/log"
src=$(cd "$(dirname "$0")/.." && pwd -P)  # as the real install.sh derives its $src
echo "install-src $src" >> "$F/log"
cp "$src/README" "$F/installed_readme"
echo new > "$LOADGOV_DEPLOY_ROOT/opt/loadgov/.venv/VERSION"
echo "new unit" > "$LOADGOV_DEPLOY_ROOT/etc/systemd/system/loadgovd.service"
if [ -f "$F/new_state.json" ]; then cp "$F/new_state.json" "$LOADGOV_DEPLOY_ROOT/var/lib/loadgov/state.json"; fi
if [ -f "$F/during_install" ]; then bash "$F/during_install"; fi
[ -f "$F/no_restart" ] || echo inv-new > "$F/invocation"
echo "installed"
exit "$(cat "$F/install_rc" 2>/dev/null || echo 0)"
"""
FAKE_UV = r"""#!/bin/bash
F=$LOADGOV_DEPLOY_ROOT/fake
echo "uv $*" >> "$F/log"
case "$*" in *pytest*) echo "3 passed in 0.1s"; exit "$(cat "$F/pytest_rc" 2>/dev/null || echo 0)" ;; esac
echo "All checks passed!"
"""
FAKE_LOADGOVD = r"""#!/bin/bash
F=$LOADGOV_DEPLOY_ROOT/fake
echo "loadgovd $*" >> "$F/log"
exit "$(cat "$F/check_rc" 2>/dev/null || echo 0)"
"""

STATE = {
    "profile": "balanced",
    "jobs": [{"kind": "gate", "unit": "u.scope", "pid": 1}],
    "slots": {"heavy": {"hold": None}},
    "memguard": {"paused": []},
}


def script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class Box:
    def __init__(self, root: Path):
        self.root = root
        self.fake = root / "fake"
        self.repo = root / "repo"
        self.prefix = root / "opt" / "loadgov"
        self.state = root / "var" / "lib" / "loadgov" / "state.json"
        self.conf = root / "etc" / "loadgov" / "loadgov.toml"
        self.deploy = root / "var" / "lib" / "loadgov" / "deploy"

    def put(self, name: str, value) -> None:
        text = value if isinstance(value, str) else json.dumps(value)
        (self.fake / name).write_text(text)

    def run(
        self, *args: str, root: bool = True, extra: dict | None = None, timeout: float = 300
    ) -> subprocess.CompletedProcess:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "LANG": "C"}
        if root:
            env["LOADGOV_DEPLOY_ROOT"] = str(self.root)
        env.update(extra or {})
        return subprocess.run(
            ["bash", str(SCRIPT), "--project", "proj-a", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def log(self) -> str:
        return (self.fake / "log").read_text()

    @property
    def sha(self) -> str:
        return git(self.repo, "rev-parse", "HEAD")

    def gate_green(self) -> None:
        assert self.run("--gate", "--direct").returncode == 0

    def backups(self) -> list[Path]:
        return sorted((self.deploy / "backups").iterdir())


@pytest.fixture
def box(tmp_path) -> Box:
    root = tmp_path / "sb"
    b = Box(root)
    (root / ".loadgov-deploy-sandbox").parent.mkdir(parents=True)
    (root / ".loadgov-deploy-sandbox").write_text("")
    for name, text in [
        ("systemctl", FAKE_SYSTEMCTL),
        ("journalctl", FAKE_JOURNALCTL),
        ("loadctl", FAKE_LOADCTL),
        ("uv", FAKE_UV),
        ("loadgovd", FAKE_LOADGOVD),
    ]:
        script(root / "bin" / name, text)
    b.fake.mkdir()
    b.put("log", "")
    b.put("active", "active")
    b.put("invocation", "inv-old")
    holder = "proj-a deploy-x pid=1 since=2026-01-01T00:00:00Z"
    status = make_status(holder, [("u.scope", 1)], backstop_enabled=True, backstop_applied=True)
    b.put("status.json", status)
    b.put("image.json", make_image([(12, "queued")]))
    b.put("journal-inv-new", "INFO loadgovd 0.0.1 ready\n")
    b.put("journal-inv-rollback", "INFO loadgovd 0.0.1 ready\n")
    (root / "proc" / "1").mkdir(parents=True)
    site = b.prefix / ".venv" / "lib" / "python3.14" / "site-packages" / "loadgov"
    site.mkdir(parents=True)
    shutil.copy(REPO / "src" / "loadgov" / "protocol.py", site / "protocol.py")
    (site / "__init__.py").write_text("")
    (b.prefix / ".venv" / "VERSION").write_text("old\n")
    units = root / "etc" / "systemd" / "system"
    units.mkdir(parents=True)
    (units / "loadgovd.service").write_text("old unit\n")
    (units / "build-work-proj-a.slice").write_text("[Slice]\n")
    b.conf.parent.mkdir(parents=True)
    b.conf.write_text("# old config\n")
    b.state.parent.mkdir(parents=True)
    b.state.write_text(json.dumps(STATE))
    b.repo.mkdir()
    git(b.repo, "init", "-q", "-b", "main")
    git(b.repo, "config", "user.email", "tester")  # some value, no address: the export scan stays clean
    git(b.repo, "config", "user.name", "t")
    (b.repo / "site").mkdir()
    (b.repo / "site" / "loadgov.toml").write_text("# new config\n")
    (b.repo / "README").write_text("x\n")
    script(b.repo / "packaging" / "install.sh", FAKE_INSTALL)  # the install turn runs this one, frozen
    git(b.repo, "add", "-A")
    git(b.repo, "commit", "-q", "-m", "c1")
    return b


def tree_snapshot(root: Path) -> dict:
    return {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}


# --- the boundary ----------------------------------------------------------------------------------------


def test_refuses_without_a_sandbox_under_pytest(box):
    r = box.run(root=False)  # env without PYTEST_* markers: the pytest ancestor is found in /proc
    assert r.returncode == 3 and "pytest" in r.stderr
    assert box.log() == ""
    r = box.run(root=False, extra={"PYTEST_CURRENT_TEST": "x"})
    assert r.returncode == 3


def test_refuses_a_root_without_the_sandbox_marker(box):
    (box.root / ".loadgov-deploy-sandbox").unlink()
    r = box.run()
    assert r.returncode == 3 and "not a sandbox" in r.stderr
    assert box.log() == ""


# --- dry run ---------------------------------------------------------------------------------------------


def test_dry_run_lists_every_stage_and_changes_nothing(box):
    before = tree_snapshot(box.root)
    r = box.run("--dry-run", "--config")
    assert r.returncode == 0, r.stderr
    for stage in ("preflight", "backup", "install", "post-check", "config", "rollback"):
        assert f" {stage}" in r.stdout
    assert box.sha in r.stdout and "install.sh" in r.stdout and "loadctl run --kind gate" in r.stdout
    assert tree_snapshot(box.root) == before  # the fake log is empty too: no command ran


# --- preflight refusals ----------------------------------------------------------------------------------


def test_preflight_refuses_a_dirty_tree(box):
    box.gate_green()
    (box.repo / "README").write_text("changed\n")
    r = box.run()
    assert r.returncode == 4 and "not clean" in r.stderr
    assert "install.sh" not in box.log() and not (box.deploy / "backups").exists()


def test_preflight_refuses_a_checkout_off_the_ref(box):
    box.gate_green()
    git(box.repo, "checkout", "-q", "-b", "other")
    (box.repo / "README").write_text("other\n")
    git(box.repo, "commit", "-q", "-am", "c2")
    r = box.run()
    assert r.returncode == 4 and "not main" in r.stderr


def test_preflight_refuses_missing_gate_evidence(box):
    r = box.run()
    assert r.returncode == 4 and "no evidence" in r.stderr
    assert "install.sh" not in box.log()


def test_preflight_refuses_red_gate_evidence(box):
    box.put("pytest_rc", "1")
    assert box.run("--gate", "--direct").returncode == 7
    r = box.run()
    assert r.returncode == 4 and "step pytest exited 1" in r.stderr


def test_preflight_refuses_evidence_of_another_commit(box):
    box.gate_green()
    (box.repo / "README").write_text("y\n")
    git(box.repo, "commit", "-q", "-am", "c2")
    r = box.run()
    assert r.returncode == 4 and "no evidence" in r.stderr


def test_preflight_refuses_a_running_image_job(box):
    box.gate_green()
    box.put("image.json", make_image([(12, "running")], running=1))
    r = box.run()
    assert r.returncode == 4 and "image job(s) running" in r.stderr
    assert "install.sh" not in box.log()


def test_preflight_refuses_an_inactive_daemon(box):
    box.gate_green()
    box.put("active", "inactive")
    r = box.run()
    assert r.returncode == 4 and "not active before" in r.stderr


# --- gate ------------------------------------------------------------------------------------------------


def test_gate_writes_evidence_for_the_commit_and_tree(box):
    r = box.run("--gate")  # as its own heavy-slot turn
    assert r.returncode == 0, r.stderr
    ev = json.loads((box.deploy / "gates" / f"{box.sha}.json").read_text())
    assert ev["commit"] == box.sha and ev["tree"] == git(box.repo, "rev-parse", "HEAD^{tree}")
    assert [s["name"] for s in ev["steps"]] == ["pytest", "ruff-check", "ruff-format"] and ev["green"]
    assert ev["steps"][0]["tail"] == ["3 passed in 0.1s"]
    assert f"loadctl run --kind gate --project proj-a --label deploy-gate-{box.sha[:7]}" in box.log()
    assert "uv run --locked pytest tests/unit" in box.log()


# --- green run -------------------------------------------------------------------------------------------


def test_green_run_installs_in_its_own_turn_and_keeps_the_backup(box):
    box.gate_green()
    r = box.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "result green" in r.stdout
    log = box.log()
    assert f"loadctl run --kind gate --project proj-a --label deploy-{box.sha[:7]}" in log
    assert "install.sh" in log and "loadctl run --kind light --project proj-a" in log
    assert "systemctl stop" not in log
    (bk,) = box.backups()
    assert (bk / "opt" / ".venv" / "VERSION").read_text() == "old\n"
    assert (bk / "state.json").exists() and (bk / "loadgov.toml").read_text() == "# old config\n"
    assert (bk / "units" / "loadgovd.service").read_text() == "old unit\n"
    assert (bk / "units" / "build-work-proj-a.slice").exists()
    assert (bk / "result").read_text().strip() == "green"
    assert (box.deploy / "deployed").read_text().strip() == box.sha
    assert (box.prefix / ".venv" / "VERSION").read_text() == "new\n"
    assert box.conf.read_text() == "# old config\n"  # --config is off by default


def test_direct_mode_takes_no_turn(box):
    box.gate_green()
    r = box.run("--direct")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"--label deploy-{box.sha[:7]} --" not in box.log()


def test_config_stage_checks_copies_and_reloads(box):
    box.gate_green()
    r = box.run("--config")
    assert r.returncode == 0, r.stdout + r.stderr
    log = box.log()
    (bk,) = box.backups()  # the config comes from the frozen copy, not the checkout
    assert f"loadgovd --check-config {bk}/src/site/loadgov.toml" in log and "systemctl reload loadgovd" in log
    assert box.conf.read_text() == "# new config\n"


def test_config_stage_refused_by_check_config_copies_nothing(box):
    box.gate_green()
    box.put("check_rc", "1")
    r = box.run("--config")
    assert r.returncode == 8
    assert box.conf.read_text() == "# old config\n" and "systemctl reload" not in box.log()


# --- failed post-checks roll back ------------------------------------------------------------------------


def _fail_status(box, **kw):
    box.put("status-inv-new.json", make_status(**kw))


FAILURES = {
    "install": lambda b: b.put("install_rc", "1"),
    "daemon": lambda b: _no_restart(b),
    "journal": lambda b: b.put("journal-inv-new", "INFO ready\nERROR dispatch failed\n"),
    "state-warning": lambda b: b.put(
        "journal-inv-new", "WARNING ignoring unreadable /var/lib/loadgov/state.json: Expecting value\n"
    ),
    "traceback": lambda b: b.put("journal-inv-new", "Traceback (most recent call last):\n"),
    "schema": lambda b: b.put("status-inv-new.json", {"v": 1}),
    "holders": lambda b: _fail_status(
        b, holder=None, jobs=[("u.scope", 1)], backstop_enabled=True, backstop_applied=True
    ),
    "jobs": lambda b: _fail_status(
        b,
        holder="proj-a deploy-x pid=1 since=2026-01-01T00:00:00Z",
        backstop_enabled=True,
        backstop_applied=True,
    ),
    "image": lambda b: b.put("image-inv-new.json", make_image([])),
    "backstop": lambda b: _fail_status(
        b,
        holder="proj-a deploy-x pid=1 since=2026-01-01T00:00:00Z",
        jobs=[("u.scope", 1)],
        backstop_enabled=True,
    ),
    "smoke": lambda b: b.put("smoke_rc-inv-new", "1"),
    "scope": lambda b: b.put("list-units", "loadgov-light-deploy-smoke-x-1.scope loaded active running\n"),
}


def _no_restart(b):
    b.put("no_restart", "")


@pytest.mark.parametrize("check", sorted(FAILURES))
def test_failed_post_check_rolls_back(box, check):
    box.gate_green()
    FAILURES[check](box)
    if check == "scope":  # the leftover scope must not fail the rollback's own post-check
        script(
            box.root / "bin" / "systemctl",
            FAKE_SYSTEMCTL.replace(
                "list-units) cat", 'list-units) [ "$(cat "$F/invocation")" = inv-rollback ] || cat'
            ),
        )
    r = box.run()
    assert r.returncode == 5, r.stdout + r.stderr
    assert "ROLLBACK" in r.stderr and "rolled back" in r.stderr
    log = box.log()
    assert "systemctl stop loadgovd" in log and "systemctl start loadgovd" in log
    assert (box.prefix / ".venv" / "VERSION").read_text() == "old\n"
    assert (box.root / "etc" / "systemd" / "system" / "loadgovd.service").read_text() == "old unit\n"
    (bk,) = box.backups()
    assert (bk / "failed-opt" / ".venv" / "VERSION").read_text() == "new\n"  # kept, never deleted
    assert (bk / "result").read_text().strip() == "rolled-back"
    assert not (box.deploy / "deployed").exists()


def test_failed_rollback_reports_loudly(box):
    box.gate_green()
    box.put("journal-inv-new", "ERROR dispatch failed\n")
    box.put("journal-inv-rollback", "ERROR still broken\n")
    r = box.run()
    assert r.returncode == 6, r.stdout + r.stderr
    assert "ROLLBACK FAILED" in r.stderr and "ERROR still broken" in r.stderr
    (bk,) = box.backups()
    assert (bk / "result").read_text().strip() == "rollback-failed"
    assert "ROLLBACK FAILED" in (bk / "report.txt").read_text()


def test_rollback_whose_start_fails_reports_loudly(box):
    box.gate_green()
    box.put("install_rc", "1")
    box.put("start_fails", "")
    r = box.run()
    assert r.returncode == 6 and "systemctl start loadgovd failed" in r.stderr


def test_rollback_restores_state_json_only_on_a_format_change(box):
    box.gate_green()
    box.put("install_rc", "1")
    new = copy.deepcopy(STATE)
    new["profile"] = "silent"  # a value change only: kept
    box.put("new_state.json", new)
    assert box.run().returncode == 5
    assert json.loads(box.state.read_text())["profile"] == "silent"


def test_rollback_restores_state_json_on_a_new_field(box):
    box.gate_green()
    box.put("install_rc", "1")
    new = copy.deepcopy(STATE)
    new["profile"] = "silent"
    new["jobs"][0]["oom0"] = 0  # a field the old daemon does not know
    box.put("new_state.json", new)
    r = box.run()
    assert r.returncode == 5
    assert json.loads(box.state.read_text()) == STATE
    assert "format changed" in r.stdout and "jobs[].oom0" in r.stdout


def test_rollback_reports_pauses_the_restored_state_does_not_know(box):
    box.gate_green()
    box.put("install_rc", "1")
    new = copy.deepcopy(STATE)
    new["jobs"][0]["oom0"] = 0  # a format change, so the saved file is restored
    new["memguard"] = {"paused": [{"how": "docker", "key": "c1", "what": "builder", "reason": "ram"}]}
    box.put("new_state.json", new)
    r = box.run()
    assert r.returncode == 5
    assert (
        "!!! memguard: paused docker builder (key c1, ram) is not in a form the old daemon loads" in r.stderr
    )


def test_every_rollback_reports_pauses_with_fields_the_old_daemon_lacks(box):
    box.gate_green()
    box.put("install_rc", "1")
    eng = box.prefix / ".venv" / "lib" / "python3.14" / "site-packages" / "loadgov" / "engines"
    eng.mkdir()
    (eng / "memguard.py").write_text(
        "class Entry:\n    how: str\n    key: str\n    what: str\n    reason: str\n"
    )
    new = copy.deepcopy(STATE)  # no format change: the current state.json is kept
    new["memguard"] = {
        "paused": [{"how": "docker", "key": "c2", "what": "w", "reason": "ram", "term_at": None}]
    }
    box.put("new_state.json", new)
    r = box.run()
    assert r.returncode == 5, r.stdout + r.stderr
    assert "format unchanged; kept" in r.stdout
    assert "!!! memguard: paused docker w (key c2, ram) is not in a form the old daemon loads" in r.stderr


# --- the checkout and the state while the turn waits for the slot ---------------------------------------


def test_a_commit_during_the_slot_wait_is_never_installed(box):
    box.gate_green()
    box.put("during_wait", f"cd {box.repo} && echo pulled > README && git commit -q -am pulled\n")
    r = box.run()
    assert r.returncode == 9, r.stdout + r.stderr
    assert "install refused inside the turn" in r.stderr and "HEAD is" in r.stderr
    assert "evidence is for tree" in r.stderr  # the new tree is not the gated one
    assert "install.sh" not in box.log()
    assert not (box.deploy / "deployed").exists()
    (bk,) = box.backups()
    assert (bk / "result").read_text().strip() == "not-started"
    assert (box.prefix / ".venv" / "VERSION").read_text() == "old\n"


def test_a_dirty_checkout_during_the_slot_wait_is_never_installed(box):
    box.gate_green()
    box.put("during_wait", f"echo edited > {box.repo}/README\n")
    r = box.run()
    assert r.returncode == 9 and "not clean" in r.stderr
    assert "install.sh" not in box.log()


def test_the_turn_runs_the_gated_copy_of_the_script(box):
    box.gate_green()
    assert box.run().returncode == 0
    (bk,) = box.backups()
    assert f"-- {bk}/bin/deploy.sh --_turn install" in box.log()
    assert (bk / "bin" / "deploy.sh").read_bytes() == SCRIPT.read_bytes()


def test_state_and_config_are_backed_up_inside_the_turn(box):
    box.gate_green()
    box.put(
        "during_wait",
        f"echo '# edited by the owner' > {box.conf}\necho '{{\"profile\": \"silent\"}}' > {box.state}\n",
    )
    assert box.run().returncode == 0
    (bk,) = box.backups()
    assert (bk / "loadgov.toml").read_text() == "# edited by the owner\n"
    assert json.loads((bk / "state.json").read_text()) == {"profile": "silent"}


# --- the frozen copy (ILM-57) ----------------------------------------------------------------------------


def _shadow_path(box) -> dict:
    return {"PATH": f"{box.root / 'shadow'}:{os.environ['PATH']}"}


def test_install_sh_runs_from_the_frozen_copy_and_the_copy_is_cleaned(box):
    box.gate_green()
    r = box.run()
    assert r.returncode == 0, r.stdout + r.stderr
    (bk,) = box.backups()
    log = box.log()
    assert f"install-src {bk}/src" in log  # not the checkout
    assert f"install-src {box.repo}" not in log
    assert f"the frozen copy of {box.sha}" in r.stdout
    assert not (bk / "src").exists()  # cleaned at the end of the turn
    assert (bk / "bin" / "deploy.sh").exists() and (bk / "result").read_text().strip() == "green"


def test_a_checkout_change_after_the_freeze_has_no_effect_on_the_install(box):
    box.gate_green()
    gated = box.sha
    box.put("during_install", f"echo edited > {box.repo}/README\ncd {box.repo} && git commit -q -am later\n")
    r = box.run()
    assert r.returncode == 0, r.stdout + r.stderr  # nothing rolls back: the install never read the checkout
    assert box.sha != gated  # the checkout did move on
    assert (box.fake / "installed_readme").read_text() == "x\n"  # the gated content, not "edited"
    assert (box.prefix / ".venv" / "VERSION").read_text() == "new\n"
    assert (box.deploy / "deployed").read_text().strip() == gated


def test_a_tree_mismatch_refuses_to_install_and_removes_its_copy(box):
    box.gate_green()
    script(  # a tar that leaves a changed file behind, as a bad archive or a racing writer would
        box.root / "shadow" / "tar",
        '#!/bin/bash\n/usr/bin/tar "$@" || exit $?\n'
        'for f in "$LOADGOV_DEPLOY_ROOT"/var/lib/loadgov/deploy/backups/*/src/README; do echo tampered > "$f"; done\n',
    )
    r = box.run(extra=_shadow_path(box))
    assert r.returncode == 9, r.stdout + r.stderr
    assert "frozen: README differs from the commit" in r.stderr
    assert "install.sh" not in box.log()
    (bk,) = box.backups()
    assert (bk / "result").read_text().strip() == "not-started" and not (bk / "src").exists()
    assert (box.prefix / ".venv" / "VERSION").read_text() == "old\n"


def _tar_then(box, shell: str) -> None:
    """A tar shadow that extracts for real, then runs SHELL inside the extracted dir (cwd = the frozen copy)."""
    script(
        box.root / "shadow" / "tar",
        '#!/bin/bash\n/usr/bin/tar "$@" || exit $?\n'
        'cd "$LOADGOV_DEPLOY_ROOT"/var/lib/loadgov/deploy/backups/*/src || exit 1\n' + shell + "\n",
    )


def _refused_nothing_installed(box, r) -> Path:
    assert r.returncode == 9, r.stdout + r.stderr
    assert "install refused inside the turn, nothing was installed" in r.stderr
    assert "install.sh" not in box.log()
    (bk,) = box.backups()
    assert (bk / "result").read_text().strip() == "not-started" and not (bk / "src").exists()
    assert (box.prefix / ".venv" / "VERSION").read_text() == "old\n"
    return bk


def test_an_executable_replaced_by_a_directory_refuses_to_install(box):
    box.gate_green()
    _tar_then(box, "rm packaging/install.sh && mkdir packaging/install.sh")
    r = box.run(extra=_shadow_path(box))
    _refused_nothing_installed(box, r)
    assert "frozen: packaging/install.sh has the wrong kind" in r.stderr


def test_a_fifo_in_place_of_a_file_refuses_without_hanging(box):
    box.gate_green()
    _tar_then(box, "rm README && mkfifo README")
    r = box.run(extra=_shadow_path(box), timeout=60)
    _refused_nothing_installed(box, r)
    assert "frozen: README has the wrong kind" in r.stderr


def test_a_failing_tree_verify_helper_refuses_even_with_no_output(box):
    box.gate_green()
    script(  # the helper crashes (exit 2, nothing on stdout) only for tree-verify
        box.root / "shadow" / "python3",
        f'#!/bin/bash\ncase "$*" in *tree-verify*) cat >/dev/null; exit 2 ;; esac\nexec {shutil.which("python3")} "$@"\n',
    )
    r = box.run(extra=_shadow_path(box))
    _refused_nothing_installed(box, r)
    assert "frozen: tree-verify failed (exit 2)" in r.stderr


def test_a_failing_git_archive_refuses_and_removes_its_copy(box):
    box.gate_green()
    script(
        box.root / "shadow" / "git",
        f'#!/bin/bash\ncase "$*" in *" archive "*) exit 1 ;; esac\nexec {shutil.which("git")} "$@"\n',
    )
    r = box.run(extra=_shadow_path(box))
    _refused_nothing_installed(box, r)
    assert "frozen: git archive" in r.stderr


def test_the_ui_build_carried_over_is_recorded_by_hash(box):
    (box.repo / ".gitignore").write_text("dist/\n")
    git(box.repo, "add", "-A")
    git(box.repo, "commit", "-q", "-m", "ignore dist")
    box.gate_green()
    page = box.repo / "ui" / "dist" / "app" / "browser" / "index.html"
    page.parent.mkdir(parents=True)
    page.write_text("<html>\n")
    r = box.run()
    assert r.returncode == 0, r.stdout + r.stderr
    (bk,) = box.backups()
    inner = hashlib.sha256(b"<html>\n").hexdigest()
    want = hashlib.sha256(f"{inner}  ./app/browser/index.html\n".encode()).hexdigest()
    assert f"ui/dist carried over from the checkout, sha256 {want}" in (bk / "report.txt").read_text()


def test_cleanup_never_removes_a_directory_it_did_not_make(box):
    box.gate_green()
    script(box.root / "shadow" / "date", "#!/bin/sh\necho 20991231T235959Z\n")  # a fixed backup dir name
    other = box.deploy / "backups" / f"20991231T235959Z-{box.sha[:12]}" / "src"
    other.mkdir(parents=True)
    (other / "keep").write_text("not ours\n")
    sibling = other.parent / "bin-note"
    sibling.write_text("not ours either\n")
    r = box.run(extra=_shadow_path(box))
    assert r.returncode == 9, r.stdout + r.stderr
    assert "already exists; not copying into a tree this run did not make" in r.stderr
    assert (other / "keep").read_text() == "not ours\n" and sibling.exists()
    assert "install.sh" not in box.log()


def test_cleanup_removes_only_the_copy_after_a_rollback_too(box):
    box.gate_green()
    box.put("install_rc", "1")
    r = box.run()
    assert r.returncode == 5, r.stdout + r.stderr
    (bk,) = box.backups()
    assert not (bk / "src").exists()
    assert (bk / "opt" / ".venv" / "VERSION").exists() and (bk / "failed-opt").is_dir()  # the rest is kept


def test_the_post_check_runs_the_gated_helper_not_the_checkouts(box):
    box.gate_green()
    script(
        box.root / "shadow" / "python3",
        f'#!/bin/bash\necho "python3 $*" >> "$LOADGOV_DEPLOY_ROOT/fake/log"\nexec {shutil.which("python3")} "$@"\n',
    )
    r = box.run(extra=_shadow_path(box))
    assert r.returncode == 0, r.stdout + r.stderr
    (bk,) = box.backups()
    calls = [ln for ln in box.log().splitlines() if ln.startswith("python3 ")]
    after_freeze = calls[calls.index(next(c for c in calls if "tree-verify" in c)) :]
    assert any(" journal " in c for c in after_freeze) and any(" schema " in c for c in after_freeze)
    assert all(c.startswith(f"python3 -I {bk}/bin/deploy_check.py ") for c in after_freeze)
    assert not any(str(REPO / "packaging") in c for c in after_freeze)


def test_the_dry_run_prints_the_frozen_install_and_the_gated_helper(box):
    r = box.run("--dry-run", "--config")
    assert r.returncode == 0, r.stderr
    b = f"{box.deploy}/backups/<UTC time>-{box.sha[:12]}"
    out = r.stdout
    assert f"nice -n 10 {b}/src/packaging/install.sh" in out
    assert f"git -C {box.repo} archive --format=tar {box.sha}" in out and f"tree-verify {b}/src" in out
    assert f"--check-config {b}/src/site/loadgov.toml" in out and f"rm -rf {b}/src" in out
    assert f"{box.repo}/packaging/install.sh" not in out and f"{box.repo}/site/loadgov.toml" not in out
    for sub in ("journal", "schema", "compare", "state-format", "paused-lost"):
        assert f"python3 -I {b}/bin/deploy_check.py {sub}" in out
    assert (
        f"python3 -I {REPO / 'packaging'}/deploy_check.py gate-check" in out
    )  # the preflight, before any copy


# --- journal warnings ------------------------------------------------------------------------------------


def test_a_transient_warning_is_reported_but_does_not_roll_back(box):
    box.gate_green()
    box.put("journal-inv-new", "INFO ready\nWARNING ha push failed: ConnectionRefusedError: refused\n")
    r = box.run()
    assert r.returncode == 0, r.stdout + r.stderr
    (bk,) = box.backups()
    assert "journal: WARNING ha push failed" in (bk / "report.txt").read_text()


# --- rollback robustness ---------------------------------------------------------------------------------


def test_rollback_ignores_int_and_term_and_swaps_on_one_filesystem(box):
    box.gate_green()
    box.put("install_rc", "1")
    box.put("kill_on_stop", "")
    r = box.run()
    assert r.returncode == 5, r.stdout + r.stderr
    assert (box.prefix / ".venv" / "VERSION").read_text() == "old\n"
    (bk,) = box.backups()
    assert (bk / "failed-opt" / ".venv" / "VERSION").read_text() == "new\n"
    assert sorted(p.name for p in box.prefix.parent.iterdir()) == ["loadgov"]  # no .failed-/.rollback- left


FAILING_MV = r"""#!/bin/bash
# a test double for one failure: the rename of the restored copy into place
case "$*" in *.rollback-*" "*/opt/loadgov) echo "mv: injected failure" >&2; exit 1 ;; esac
exec /bin/mv "$@"
"""
FAILING_CP = r"""#!/bin/bash
# a test double for one failure: the copy of the backup next to /opt/loadgov stops halfway
case "$*" in *.rollback-*) mkdir -p "${@: -1}/partial"; echo "cp: injected failure" >&2; exit 1 ;; esac
exec /bin/cp "$@"
"""


def test_rollback_renames_the_new_install_back_when_the_second_rename_fails(box):
    box.gate_green()
    box.put("install_rc", "1")
    script(box.root / "shadow" / "mv", FAILING_MV)
    r = box.run(extra={"PATH": f"{box.root / 'shadow'}:{os.environ['PATH']}"})
    assert r.returncode == 6, r.stdout + r.stderr
    assert "ROLLBACK FAILED" in r.stderr and "renamed the new install back to" in r.stderr
    assert (box.prefix / ".venv" / "VERSION").read_text() == "new\n"  # never left without /opt/loadgov
    assert not any(p.name.startswith("loadgov.failed-") for p in box.prefix.parent.iterdir())


def test_rollback_removes_a_partial_copy(box):
    box.gate_green()
    box.put("install_rc", "1")
    script(box.root / "shadow" / "cp", FAILING_CP)
    r = box.run(extra={"PATH": f"{box.root / 'shadow'}:{os.environ['PATH']}"})
    assert r.returncode == 6 and "could not copy" in r.stderr
    assert sorted(p.name for p in box.prefix.parent.iterdir()) == ["loadgov"]
    assert (box.prefix / ".venv" / "VERSION").read_text() == "new\n"


def test_rollback_never_copies_into_or_removes_an_existing_rollback_tree(box):
    box.gate_green()
    box.put("install_rc", "1")
    script(box.root / "shadow" / "date", "#!/bin/sh\necho 20991231T235959Z\n")  # a fixed rollback timestamp
    other = box.prefix.parent / "loadgov.rollback-20991231T235959Z"
    other.mkdir()
    (other / "keep").write_text("not ours\n")  # a tree some earlier run left with that name
    r = box.run(extra={"PATH": f"{box.root / 'shadow'}:{os.environ['PATH']}"})
    assert r.returncode == 6 and "already exists" in r.stderr
    assert (other / "keep").read_text() == "not ours\n" and sorted(p.name for p in other.iterdir()) == [
        "keep"
    ]
    assert (box.prefix / ".venv" / "VERSION").read_text() == "new\n"  # $prefix left as it is


# --- gate --direct and the heavy slot --------------------------------------------------------------------


def test_gate_direct_refuses_while_the_heavy_slot_is_held(box):
    lock = box.root / "run" / "lock" / "host-heavy-slot.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("")
    with open(lock) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        r = box.run("--gate", "--direct")
        assert r.returncode == 4 and "holds" in r.stderr
        assert "uv " not in box.log()
        inside = box.run("--gate", "--direct", extra={"LOADGOV_JOB": "loadgov-gate-x-1.scope"})
        assert inside.returncode == 0, inside.stderr
    assert box.run("--gate", "--direct").returncode == 0  # free again: the probe never kept it
    with open(lock) as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)


# --- deploy_check.py -------------------------------------------------------------------------------------


def test_state_format_detection():
    old = {
        "profile": "a",
        "overrides": [],
        "slots": {"heavy": {"holder": None, "hold": None}, "compile": {"holder": {"pid": 1}}},
        "jobs": [{"unit": "u", "pid": 1}],
        "compile_peaks": {"proj-a": {"crate": {"peak_mb": 1}}},
    }
    same = copy.deepcopy(old)
    same["profile"] = "b"
    same["overrides"] = [{"param": "x", "new_field": 1}]  # empty before: no evidence
    same["slots"]["heavy"]["holder"] = {"pid": 2, "label": "l"}  # null before: no evidence
    same["compile_peaks"]["proj-b"] = {"crate": {"peak_mb": 2}}  # new data key in a map
    same["jobs"] = []
    assert dc.state_format_change(old, same) == []
    new = copy.deepcopy(old)
    new["jobs"][0]["oom0"] = 0
    new["slots"]["compile"]["holder"]["seat"] = 0
    new["day"] = {}
    assert dc.state_format_change(old, new) == [
        "state: new field day",
        "state: new field jobs[].oom0",
        "state: new field slots.*.*.seat",  # {"holder": {...}} alone reads as a map
    ]
    assert dc.state_format_change({"v": 1}, {"v": 2}) == ["state: format field v 1 -> 2"]


def test_state_format_cli_unreadable_new_file_counts_as_changed(tmp_path):
    old = tmp_path / "old.json"
    old.write_text("{}")
    assert dc.main(["state-format", str(old), str(tmp_path / "missing.json")]) == 1


def test_compare_ignores_work_that_ended_on_its_own(tmp_path):
    proc = tmp_path / "proc"
    (proc / "1").mkdir(parents=True)
    before = make_status("p a pid=1 since=t", [("live.scope", 1), ("gone.scope", 2)])
    before["slots"]["compile"]["holders"] = [{"holder": "p b pid=3 since=t"}]
    after = make_status(None, [])
    errs = dc.compare(before, make_image(), after, make_image(), str(proc))
    assert errs == [
        "jobs: live.scope (pid 1) still runs but was not re-adopted",
        "holders: heavy holder 'p a pid=1 since=t' was not re-adopted",
    ]


def test_compare_allows_new_image_jobs_but_not_lost_or_changed_ones(tmp_path):
    st = make_status()
    errs = dc.compare(
        st,
        make_image([(1, "queued"), (2, "queued")]),
        st,
        make_image([(1, "running"), (3, "queued")]),
        str(tmp_path),
    )
    assert errs == ["image: job #1 is running, was queued", "image: job #2 (l) left the queue"]


def test_journal_fails_errors_tracebacks_and_listed_warnings_only(tmp_path):
    j = tmp_path / "j"
    j.write_text(
        "INFO ready\nWARNING ha push failed: ConnectionRefusedError\nERROR b\nCRITICAL c\n"
        "Traceback (most recent call last):\nINFO WARNING in text\n"
        "WARNING ignoring unreadable /var/lib/loadgov/state.json: Expecting value\n"
        "WARNING ignoring /var/lib/loadgov/state.json: it names profiles or parameters that are not configured\n"
        "WARNING quiet: ignoring unreadable /var/lib/loadgov/quiet-docker.json: x\n"
    )
    bad, notes = dc.journal_lines(str(j))
    assert [e.split(": ", 1)[1] for e in bad] == [
        "ERROR b",
        "CRITICAL c",
        "Traceback (most recent call last):",
        "WARNING ignoring unreadable /var/lib/loadgov/state.json: Expecting value",
        "WARNING ignoring /var/lib/loadgov/state.json: it names profiles or parameters that are not configured",
        "WARNING quiet: ignoring unreadable /var/lib/loadgov/quiet-docker.json: x",
    ]
    assert notes == ["note: journal: WARNING ha push failed: ConnectionRefusedError"]


def test_paused_lost_names_pauses_the_restored_file_does_not_know():
    old = {"memguard": {"paused": [{"how": "freeze", "key": "a", "what": "A", "reason": "r"}]}}
    new = {
        "memguard": {
            "paused": old["memguard"]["paused"] + [{"how": "docker", "key": "b", "what": "B", "reason": "r"}]
        }
    }
    lost = "is not in a form the old daemon loads; it will not resume it: thaw it by hand"
    assert dc.paused_lost(old, new) == [f"memguard: paused docker B (key b, r) {lost}"]
    assert dc.paused_lost(new, old) == []
    # kept file, but the old Entry has no `what`: memguard.restore would skip both entries
    assert dc.paused_lost(new, new, {"how", "key", "reason"}) == [
        f"memguard: paused freeze A (key a, r) {lost}",
        f"memguard: paused docker B (key b, r) {lost}",
    ]
    assert dc.paused_lost(new, new, {"how", "key", "reason", "what"}) == []


def test_entry_fields_reads_the_installed_memguard_entry(tmp_path):
    eng = tmp_path / "loadgov" / "engines"
    eng.mkdir(parents=True)
    shutil.copy(REPO / "src" / "loadgov" / "engines" / "memguard.py", eng / "memguard.py")
    fields = dc.entry_fields(str(tmp_path))
    assert {"id", "kind", "key", "how", "targets", "reap_tries"} <= fields
    assert dc.entry_fields(str(tmp_path / "none")) is None and dc.entry_fields(None) is None


def test_schema_uses_the_installed_protocol(tmp_path):
    site = tmp_path / "site" / "loadgov"
    site.mkdir(parents=True)
    shutil.copy(REPO / "src" / "loadgov" / "protocol.py", site / "protocol.py")
    (site / "__init__.py").write_text("")
    assert dc.schema_errors(make_status(), str(tmp_path / "site")) == []
    assert "schema: host.id: missing" in dc.schema_errors({"v": 1}, str(tmp_path / "site"))
    assert dc.schema_errors({}, str(tmp_path / "nowhere"))[0].startswith("schema: no loadgov/protocol.py")


def test_gate_check_needs_every_step_green_for_the_exact_tree(tmp_path):
    log = tmp_path / "log"
    log.write_text("ok\n")
    out = str(tmp_path / "ev.json")
    assert dc.gate_write(out, "c1", "t1", [[n, "0", str(log)] for n in dc.GATE_STEPS]) == 0
    assert dc.gate_check(out, "c1", "t1") == []
    assert dc.gate_check(out, "c1", "t2") == ["gate: evidence is for tree t1, not t2"]
    assert dc.gate_write(out, "c1", "t1", [["pytest", "0", str(log)]]) == 1
    assert dc.gate_check(out, "c1", "t1") == [
        "gate: step ruff-check missing from the evidence",
        "gate: step ruff-format missing from the evidence",
    ]


def test_tree_verify_names_every_difference_from_the_commit(tmp_path):
    repo, copy_dir = tmp_path / "r", tmp_path / "c"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "tester")
    git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("a\n")
    script(repo / "bin" / "run.sh", "#!/bin/sh\n")
    (repo / "link").symlink_to("a.txt")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "c")
    listing = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "HEAD"], check=True, capture_output=True
    ).stdout
    tar = subprocess.run(["git", "-C", str(repo), "archive", "HEAD"], check=True, capture_output=True).stdout
    copy_dir.mkdir()
    subprocess.run(["tar", "-x", "-C", str(copy_dir)], input=tar, check=True)
    assert dc.tree_errors(listing, str(copy_dir)) == []
    (copy_dir / "a.txt").write_text("changed\n")
    (copy_dir / "bin" / "run.sh").chmod(0o644)
    (copy_dir / "extra").write_text("x\n")
    (copy_dir / "link").unlink()
    (copy_dir / "link").write_text("not a link\n")
    assert dc.tree_errors(listing, str(copy_dir)) == [
        "frozen: extra is not in the commit",
        "frozen: a.txt differs from the commit",
        "frozen: bin/run.sh has the wrong mode (commit: 100755)",
        "frozen: link has the wrong kind (commit: mode 120000)",
    ]
    (copy_dir / "a.txt").unlink()
    assert "frozen: a.txt is missing" in dc.tree_errors(listing, str(copy_dir))
    empty = tmp_path / "empty"
    empty.mkdir()
    assert dc.tree_errors(b"160000 commit " + b"0" * 40 + b"\tsub\0", str(empty)) == [
        "frozen: sub is a commit entry, not a file or link"
    ]
    assert dc.tree_errors(listing, str(tmp_path / "nowhere"))[0].startswith("frozen: cannot read")
    assert dc.tree_errors(b"garbage\0", str(empty)) == ["frozen: the commit's file list is unreadable"]
    assert dc.tree_errors(b"", str(empty)) == ["frozen: the commit's file list is empty"]


def test_tree_verify_never_opens_or_raises_on_a_non_regular_entry(tmp_path):
    oid = hashlib.sha1(b"blob 2\0x\n").hexdigest()
    listing = f"100755 blob {oid}\tbin/run\x00100644 blob {oid}\tfifo\x00100644 blob {oid}\tdir\x00".encode()
    (tmp_path / "bin").mkdir()
    (
        tmp_path / "bin" / "run"
    ).mkdir()  # an executable replaced by a directory (files below it: not in commit)
    (tmp_path / "bin" / "run" / "x").write_text("x\n")
    os.mkfifo(tmp_path / "fifo")
    (tmp_path / "dir").symlink_to("bin")
    assert dc.tree_errors(listing, str(tmp_path)) == [
        "frozen: bin/run/x is not in the commit",
        "frozen: bin/run has the wrong kind (commit: mode 100755)",
        "frozen: dir has the wrong kind (commit: mode 100644)",
        "frozen: fifo has the wrong kind (commit: mode 100644)",
    ]


def test_deploy_script_is_valid_bash():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
