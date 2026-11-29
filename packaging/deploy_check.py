"""JSON checks of packaging/deploy.sh (ILM-21), stdlib only, so they are unit-testable without a host.

Every subcommand reads files (or `-` for stdin), prints one line per finding and exits 0 (pass) or 1 (fail);
2 is a usage or read error. It never writes anywhere except `gate-write`'s output file.

  gate-write OUT --commit SHA --tree TREE --step NAME RC LOG ...   evidence of a unit and lint gate run
  gate-check FILE --commit SHA --tree TREE                         that evidence is green for exactly it
  image-idle IMAGE_JSON                                            no image job is running
  slot-note STATUS_JSON                                            one line: the heavy slot state
  journal FILE                                                     no error, traceback or listed warning line;
                                                                   other warnings print as `note:` lines
  schema STATUS_JSON --site-packages DIR                           validates against DIR/loadgov/protocol.py
  compare BEFORE_STATUS BEFORE_IMAGE AFTER_STATUS AFTER_IMAGE [--proc-root DIR]
                                                                   holders, jobs, image queue, backstop
  state-format OLD_STATE NEW_STATE                                 exit 1 when NEW has fields OLD's daemon
                                                                   does not know (restore OLD on rollback)
  paused-lost READS NEW [--site-packages DIR]                      memguard pauses in NEW the old daemon will
                                                                   not load from READS (DIR: its memguard.py)
  tree-verify DIR                                                  stdin `git ls-tree -r -z COMMIT`: DIR is
                                                                   exactly that tree
"""

from __future__ import annotations

import argparse
import ast
import datetime
import hashlib
import json
import os
import re
import stat
import sys

GATE_STEPS = ("pytest", "ruff-check", "ruff-format")
# The daemon logs "LEVEL message" to stderr (daemon/main.py), which the journal stores at priority info,
# so the level is read from the text. A traceback starts with its own line.
BAD_LINE = re.compile(r"^(ERROR|CRITICAL)\b|^Traceback \(most recent call last\)")
WARNING_LINE = re.compile(r"^WARNING\b")
# Warnings that fail the post-check: with them the daemon started from less than the saved state.
FATAL_WARNINGS = (
    # daemon/state.py StateStore.load: profile, overrides, ceiling, hold and freeze reset to the defaults
    re.compile(r"^WARNING ignoring unreadable \S*state\.json\b"),
    re.compile(r"^WARNING ignoring \S*state\.json: it names profiles or parameters that are not configured"),
    # daemon/quiet_ops.py: the record of docker limits still to undo after a quiet night is lost
    re.compile(r"^WARNING quiet: ignoring unreadable "),
)
FORMAT_FIELDS = ("v", "version", "schema", "schema_version", "format")


def load(path: str):
    if path == "-":
        return json.load(sys.stdin)
    with open(path) as f:
        return json.load(f)


def tail(path: str, n: int = 5) -> list[str]:
    try:
        with open(path, errors="replace") as f:
            return [line.rstrip("\n") for line in f.readlines()[-n:]]
    except OSError:
        return []


# --- gate evidence ---------------------------------------------------------------------------------------


def gate_write(out: str, commit: str, tree: str, steps: list[list[str]]) -> int:
    body = {
        "commit": commit,
        "tree": tree,
        "at": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "steps": [{"name": n, "rc": int(rc), "tail": tail(log)} for n, rc, log in steps],
    }
    body["green"] = all(s["rc"] == 0 for s in body["steps"]) and {s["name"] for s in body["steps"]} >= set(
        GATE_STEPS
    )
    tmp = out + ".tmp"
    with open(tmp, "w") as f:
        json.dump(body, f, indent=1)
    os.replace(tmp, out)
    print(f"gate: {'green' if body['green'] else 'RED'} for {commit} -> {out}")
    return 0 if body["green"] else 1


def gate_check(path: str, commit: str, tree: str) -> list[str]:
    try:
        ev = load(path)
    except (OSError, ValueError) as e:
        return [f"gate: no evidence for {commit} ({path}: {type(e).__name__}); run deploy.sh --gate first"]
    errs = []
    if ev.get("commit") != commit:
        errs.append(f"gate: evidence is for commit {ev.get('commit')}, not {commit}")
    if ev.get("tree") != tree:
        errs.append(f"gate: evidence is for tree {ev.get('tree')}, not {tree}")
    steps = {s.get("name"): s.get("rc") for s in ev.get("steps", []) if isinstance(s, dict)}
    for name in GATE_STEPS:
        if name not in steps:
            errs.append(f"gate: step {name} missing from the evidence")
        elif steps[name] != 0:
            errs.append(f"gate: step {name} exited {steps[name]}")
    return errs


# --- status, image queue, journal ------------------------------------------------------------------------


def image_running(image: dict) -> list[str]:
    running = [q for q in image.get("queue", []) if q.get("state") == "running"]
    if image.get("running", 0) or running:
        names = ", ".join(f"#{q.get('id')} {q.get('project')} {q.get('label')}" for q in running) or "?"
        return [f"image: {image.get('running', len(running))} image job(s) running ({names})"]
    return []


def slot_note(status: dict) -> str:
    h = status.get("slots", {}).get("heavy", {})
    holder = h.get("holder") or "-"
    return f"heavy slot {h.get('state', '?')}, holder {holder}, queue {h.get('queue', '?')}"


def journal_lines(path: str) -> tuple[list[str], list[str]]:
    """(failures, notes): errors, tracebacks and the listed warnings fail; other warnings are only noted."""
    bad, notes = [], []
    with open(path, errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if BAD_LINE.search(line) or any(w.search(line) for w in FATAL_WARNINGS):
                bad.append(f"journal: {line}")
            elif WARNING_LINE.search(line):
                notes.append(f"note: journal: {line}")
    return bad, notes


def entry_fields(site_packages: str | None) -> set[str] | None:
    """The installed daemon's memguard Entry fields (None when unknown), read with ast, never imported."""
    if not site_packages:
        return None
    try:
        with open(os.path.join(site_packages, "loadgov", "engines", "memguard.py")) as f:
            tree = ast.parse(f.read())
    except (OSError, SyntaxError, ValueError):
        return None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Entry":
            return {
                s.target.id
                for s in node.body
                if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
            }
    return None


def paused_lost(reads: dict, new: dict, fields: set[str] | None = None) -> list[str]:
    """Memguard pauses the new daemon recorded that the old daemon will not load from `reads` (the state.json
    it starts with): missing there, or with fields its Entry lacks (memguard.restore skips those silently)."""

    def entries(st):
        return (st.get("memguard") or {}).get("paused") or [] if isinstance(st, dict) else []

    loads = {
        (e.get("how"), e.get("key"))
        for e in entries(reads)
        if isinstance(e, dict) and (fields is None or set(e) <= fields)
    }
    return [
        f"memguard: paused {e.get('how')} {e.get('what')} (key {e.get('key')}, {e.get('reason')}) "
        "is not in a form the old daemon loads; it will not resume it: thaw it by hand"
        for e in entries(new)
        if isinstance(e, dict) and (e.get("how"), e.get("key")) not in loads
    ]


def schema_errors(status: dict, site_packages: str) -> list[str]:
    if not os.path.isfile(os.path.join(site_packages, "loadgov", "protocol.py")):
        return [f"schema: no loadgov/protocol.py under {site_packages}"]
    sys.path.insert(0, site_packages)
    from loadgov.protocol import validate_status  # the installed daemon's own schema

    return [f"schema: {e}" for e in validate_status(status)]


def _holders(status: dict) -> set[tuple[str, str]]:
    out = set()
    for name, slot in (status.get("slots") or {}).items():
        if not isinstance(slot, dict):
            continue
        for h in [slot.get("holder")] + [x.get("holder") for x in slot.get("holders") or []]:
            if h:
                out.add((name, h))
    return out


def _alive(pid, proc_root: str) -> bool:
    return isinstance(pid, int) and os.path.isdir(os.path.join(proc_root, str(pid)))


def compare(before: dict, before_img: dict, after: dict, after_img: dict, proc_root: str) -> list[str]:
    """What the restart lost. Work that ended on its own in between (its process is gone) is not a loss."""
    errs = []
    after_units = {j.get("unit") for j in after.get("jobs", [])}
    for j in before.get("jobs", []):
        if j.get("unit") not in after_units and _alive(j.get("pid"), proc_root):
            errs.append(f"jobs: {j.get('unit')} (pid {j.get('pid')}) still runs but was not re-adopted")
    after_holders = _holders(after)
    for slot, h in sorted(_holders(before) - after_holders):
        m = re.search(r"\bpid=(\d+)", h)
        if m is None or _alive(int(m.group(1)), proc_root):
            errs.append(f"holders: {slot} holder '{h}' was not re-adopted")
    after_q = {q.get("id"): q.get("state") for q in after_img.get("queue", [])}
    for q in before_img.get("queue", []):
        if q.get("id") not in after_q:
            errs.append(f"image: job #{q.get('id')} ({q.get('label')}) left the queue")
        elif after_q[q.get("id")] != q.get("state"):
            errs.append(f"image: job #{q.get('id')} is {after_q[q.get('id')]}, was {q.get('state')}")
    b = after.get("backstop") or {}
    if b.get("enabled") and not b.get("applied"):
        errs.append(f"backstop: enabled but not applied ({b.get('note') or 'no note'})")
    return errs


# --- state.json format -----------------------------------------------------------------------------------


def _shape(obj, path: str, keys: set, containers: set) -> None:
    """Key paths of a JSON value. Lists merge their items (`a[]`); a dict whose values are all objects is a
    map with data keys (projects, slots, crates) and merges them as `a.*`, so new data is not a new format."""
    if isinstance(obj, dict) and obj:
        containers.add(path)
        if all(isinstance(v, dict) for v in obj.values()):
            for v in obj.values():
                _shape(v, f"{path}.*", keys, containers)
            return
        for k, v in obj.items():
            keys.add(f"{path}.{k}")
            _shape(v, f"{path}.{k}", keys, containers)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, dict | list):
                _shape(v, f"{path}[]", keys, containers)


def state_format_change(old: dict, new: dict) -> list[str]:
    """Fields the new daemon wrote where the old file had a filled container without them, or a changed format
    field. A container that was empty or absent before gives no evidence and is not compared."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return ["state: not a JSON object"]
    errs = [
        f"state: format field {k} {old.get(k)!r} -> {new.get(k)!r}"
        for k in FORMAT_FIELDS
        if (k in old or k in new) and old.get(k) != new.get(k)
    ]
    ok, oc, nk, nc = set(), set(), set(), set()
    _shape(old, "", ok, oc)
    _shape(new, "", nk, nc)
    for p in sorted(nk - ok):
        if p.rpartition(".")[0] in oc:
            errs.append(f"state: new field {p.lstrip('.')}")
    return errs


def tree_errors(listing: bytes, root: str) -> list[str]:
    """Differences between `git ls-tree -r -z` output and the files under ROOT (ILM-57).

    Paths, kinds, the exec bit and the content: a blob is hashed the way git does (`blob <size>\\0<data>`), so
    a matching copy has the tree's ids. Whatever `git archive` may rewrite (export-ignore, export-subst,
    submodules) shows up as a difference, so the check fails closed.
    """
    errs: list[str] = []
    want: dict[str, tuple[str, str]] = {}
    try:
        for rec in listing.split(b"\0"):
            if rec:
                meta, _, path = rec.partition(b"\t")
                mode, kind, oid = meta.decode().split()
                want[os.fsdecode(path)] = (mode, oid) if kind == "blob" else ("", kind)
    except ValueError:
        return ["frozen: the commit's file list is unreadable"]
    if not want:
        return ["frozen: the commit's file list is empty"]
    have: set[str] = set()

    def walk_error(e: OSError) -> None:
        errs.append(f"frozen: cannot read {e.filename} ({type(e).__name__})")

    for dirpath, dirs, files in os.walk(root, onerror=walk_error):
        for name in files + [d for d in dirs if os.path.islink(os.path.join(dirpath, d))]:
            have.add(os.path.relpath(os.path.join(dirpath, name), root))
    errs += [f"frozen: {p} is not in the commit" for p in sorted(have - set(want))]
    for path, (mode, oid) in sorted(want.items()):
        try:
            err = _entry_error(os.path.join(root, path), path, mode, oid)
        except Exception as e:  # never raise: an entry that cannot be checked is a difference
            err = f"frozen: {path} cannot be checked ({type(e).__name__})"
        if err:
            errs.append(err)
    return errs


def _entry_error(full: str, path: str, mode: str, oid: str) -> str:
    """One entry of the commit against the copy; lstat first, so only a regular file is ever opened."""
    if not mode:
        return f"frozen: {path} is a {oid} entry, not a file or link"
    try:
        st = os.lstat(full)
    except FileNotFoundError:
        return f"frozen: {path} is missing"
    link = mode == "120000"
    if not (stat.S_ISLNK(st.st_mode) if link else stat.S_ISREG(st.st_mode)):  # dir, FIFO, socket, device, ...
        return f"frozen: {path} has the wrong kind (commit: mode {mode})"
    if not link and bool(st.st_mode & 0o111) != (mode == "100755"):
        return f"frozen: {path} has the wrong mode (commit: {mode})"
    if link:
        data = os.fsencode(os.readlink(full))
    else:
        with open(full, "rb") as f:
            data = f.read()
    h = hashlib.new("sha256" if len(oid) == 64 else "sha1")
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return "" if h.hexdigest() == oid else f"frozen: {path} differs from the commit"


# --- CLI -------------------------------------------------------------------------------------------------


def report(errs: list[str]) -> int:
    for e in errs:
        print(e)
    return 1 if errs else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="deploy_check.py", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("gate-write")
    p.add_argument("out")
    p.add_argument("--commit", required=True)
    p.add_argument("--tree", required=True)
    p.add_argument("--step", nargs=3, action="append", default=[], metavar=("NAME", "RC", "LOG"))
    p = sub.add_parser("gate-check")
    p.add_argument("file")
    p.add_argument("--commit", required=True)
    p.add_argument("--tree", required=True)
    sub.add_parser("image-idle").add_argument("image")
    sub.add_parser("slot-note").add_argument("status")
    sub.add_parser("journal").add_argument("file")
    sub.add_parser("tree-verify").add_argument("dir")
    p = sub.add_parser("schema")
    p.add_argument("status")
    p.add_argument("--site-packages", required=True)
    p = sub.add_parser("compare")
    for name in ("before", "before_image", "after", "after_image"):
        p.add_argument(name)
    p.add_argument("--proc-root", default="/proc")
    for name in ("state-format", "paused-lost"):
        p = sub.add_parser(name)
        p.add_argument("old")
        p.add_argument("new")
        if name == "paused-lost":
            p.add_argument("--site-packages")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "gate-write":
            return gate_write(a.out, a.commit, a.tree, a.step)
        if a.cmd == "gate-check":
            return report(gate_check(a.file, a.commit, a.tree))
        if a.cmd == "image-idle":
            return report(image_running(load(a.image)))
        if a.cmd == "slot-note":
            print(slot_note(load(a.status)))
            return 0
        if a.cmd == "journal":
            bad, notes = journal_lines(a.file)
            for n in notes:
                print(n)
            return report(bad)
        if a.cmd == "tree-verify":
            return report(tree_errors(sys.stdin.buffer.read(), a.dir))
        if a.cmd == "paused-lost":
            for line in paused_lost(load(a.old), load(a.new), entry_fields(a.site_packages)):
                print(line)
            return 0
        if a.cmd == "schema":
            return report(schema_errors(load(a.status), a.site_packages))
        if a.cmd == "compare":
            docs = [load(x) for x in (a.before, a.before_image, a.after, a.after_image)]
            return report(compare(*docs, a.proc_root))
        try:
            new = load(a.new)
        except (OSError, ValueError) as e:  # no readable file from the new daemon: the old one is safer
            return report([f"state: new file unreadable ({type(e).__name__})"])
        return report(state_format_change(load(a.old), new))
    except (OSError, ValueError) as e:
        print(f"deploy_check.py {a.cmd}: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
