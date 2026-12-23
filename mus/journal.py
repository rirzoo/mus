"""What Mus changed: one row per file action, the receipt built from it, and undo.

The wrappers in shims/ write here from their own short-lived processes, so this module stays cheap to import (no pathlib,
no subprocess) and holds the few careful file operations that both they and undo need.

Recorded: the wrapped commands (mv, cp, rm, mkdir, ln, tee, sed -i, touch, rmdir, gio trash), and whatever else happened
to files the script names (see runner._look). Limit: a file that a program changes and the script doesn't name is not
in the receipt."""
import os
import re
import sqlite3
import time
import uuid

DB = os.path.expanduser("~/.local/share/mus/journal.db")  # tests replace it, like memory.DB
SHIMS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shims")
ASIDE, TMP = ".mus-undo-", ".mus-tmp-"
PENDING, DONE, PROBLEM = 0, 1, 2
KEEP_DAYS = 7  # how long a deleted or replaced file can still be brought back
OPS = {"mkdir": "create", "rmdir": "delete", "times": "edit"}  # kinds the contract has no name for


class Partial(OSError):
    """The copy is complete, but the original could not be removed completely."""


# --- the table ---

def _sql(sql, args=()):
    folder = os.path.dirname(DB)
    if not os.path.exists(DB):
        os.makedirs(folder, 0o700, exist_ok=True)
        os.close(os.open(DB, os.O_CREAT, 0o600))
    con = sqlite3.connect(DB, timeout=30)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA synchronous=NORMAL")
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'acts'").fetchone():
            con.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, chat TEXT, approved INT DEFAULT 0, "
                        "undone INT DEFAULT 0, at REAL)")
            con.execute("CREATE TABLE IF NOT EXISTS acts (id INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT, kind TEXT, "
                        "src BLOB, dst BLOB, backup BLOB, before TEXT, after TEXT, note TEXT, state INT)")
        with con:
            cur = con.execute(sql, args)
            rows = cur.fetchall()
        return rows if cur.description else cur.lastrowid
    finally:
        con.close()


def begin(chat):
    """Start a run for this chat id and return its run id."""
    run = uuid.uuid4().hex[:12]
    _sql("INSERT INTO runs (id, chat, at) VALUES (?, ?, ?)", (run, str(chat), time.time()))
    return run


def allow(run, approved):
    """Whether the script of this run was approved. Kept here, not in the environment, so a script can't set it."""
    _sql("INSERT INTO runs (id, chat, approved, at) VALUES (?, '', ?, ?) ON CONFLICT(id) DO UPDATE SET "
         "approved = excluded.approved", (run, int(approved), time.time()))


def allowed(run):
    rows = _sql("SELECT approved FROM runs WHERE id = ?", (run,))
    return bool(rows and rows[0]["approved"])


def _blob(path):
    return None if path is None else os.fsencode(path)  # file names need not be valid UTF-8


def add(run, kind, src=None, dst=None, backup=None, before=None, note=None, state=PENDING):
    """Write the row before acting, so an action that is cut off still shows up. finish() or drop() must follow."""
    return _sql("INSERT INTO acts (run, kind, src, dst, backup, before, note, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (run, kind, _blob(src), _blob(dst), _blob(backup), before, note, state))


def finish(act, after=None, dst=None, backup=None, note=None):
    _sql("UPDATE acts SET state = ?, after = ?, dst = coalesce(?, dst), backup = coalesce(?, backup), "
         "note = coalesce(?, note) WHERE id = ?", (DONE, after, _blob(dst), _blob(backup), note, act))


def drop(act):
    _sql("DELETE FROM acts WHERE id = ?", (act,))


def other(run, text):
    """Record something that happened but can't be undone."""
    return add(run, "other", note=show(text), state=DONE)


def problem(run, text):
    """Record that a file command refused or failed, even if the script went on and exited 0."""
    return add(run, "problem", note=show(text), state=PROBLEM)


def _acts(run):
    out = []
    for row in _sql("SELECT * FROM acts WHERE run = ? ORDER BY id", (run,)):
        a = dict(row)
        a.update({k: a[k] if a[k] is None else os.fsdecode(a[k]) for k in ("src", "dst", "backup")})
        out.append(a)
    return out


# --- files ---

def show(text):
    """Safe to print, send as JSON and store: odd bytes and control characters become a visible mark."""
    return "".join(c if c.isprintable() else "\N{REPLACEMENT CHARACTER}" for c in text)


def tool(name, *args):
    """Run the real command, never a wrapper; returns its exit code."""
    dirs = [d for d in os.environ.get("PATH", "").split(":") if d and os.path.realpath(d) != os.path.realpath(SHIMS)]
    for d in dirs + ["/usr/bin", "/bin"]:
        path = os.path.join(d, name)
        if os.access(path, os.X_OK) and not os.path.isdir(path):
            pid = os.posix_spawn(path, [name, *args], os.environ)
            return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    raise FileNotFoundError(f"{name} is not installed")


def under(path, folder):
    return path.startswith(folder.rstrip("/") + "/")


def state(path, loose=False, bare=False):
    """A fingerprint of a file, link or whole folder; "" if nothing is there. It covers type, mode, size and date.

    loose leaves out mode and date, which a USB stick may not keep. Folder dates are left out: they change with every
    file that comes or goes. bare: a folder as if it were empty."""
    def one(p):
        s = os.lstat(p)
        kind = s.st_mode >> 12
        if kind == 0o12:
            return f"link {os.readlink(p)!r}"
        if kind == 0o4:
            return "dir" if loose else f"dir {s.st_mode:o}"
        return f"{kind:o} {s.st_size}" + ("" if loose else f" {s.st_mode:o} {s.st_mtime_ns}")
    try:
        top = one(path)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    if not top.startswith("dir"):
        return top
    import hashlib  # slow to load and only folders need it
    h = hashlib.blake2b(digest_size=16)

    def unreadable(e):
        h.update(repr(("unreadable", e.filename[len(path):])).encode())
    for folder, dirs, files in () if bare else os.walk(path, onerror=unreadable):
        dirs[:] = sorted(d for d in dirs if not d.startswith(ASIDE))
        for name in dirs + sorted(files):
            if not name.startswith(ASIDE):
                p = os.path.join(folder, name)
                try:
                    h.update(repr((p[len(path):], one(p))).encode())
                except FileNotFoundError:  # went away while we looked
                    h.update(repr((p[len(path):], "gone")).encode())
    return f"{top} {h.hexdigest()}"


def erase(path, ours=False):
    """Remove for good. ours: a copy Mus made, so read-only folders inside it are no reason to stop."""
    if ours and os.path.isdir(path) and not os.path.islink(path):
        tool("chmod", "-R", "u+rwX", "--", path)
    tool("rm", "-rf", "--one-file-system", "--", path)
    if os.path.lexists(path):
        raise OSError(f"could not remove {path}")


def _rename(src, dst, replace):
    # mv -n is atomic here: if another program puts something at dst first, src stays where it is
    tool("mv", "-f" if replace else "-n", "-T", "--", src, dst)
    if os.path.lexists(src) or not os.path.lexists(dst):
        raise OSError(f"could not move {src} to {dst}")


def copy(src, dst, flags=("-a",), check=None):
    """Copy to a new path. dst appears only once the copy is complete, so nobody meets half a file."""
    tmp = os.path.join(os.path.dirname(dst), f"{TMP}{uuid.uuid4().hex[:8]}")
    try:
        if tool("cp", *flags, "-T", "--", src, tmp) or not os.path.lexists(tmp):
            raise OSError(f"could not copy {src} to {dst}")
        if check and not check(tmp):
            raise OSError(f"the copy of {src} came out different")
        _rename(tmp, dst, False)
    finally:
        if os.path.lexists(tmp):
            erase(tmp, ours=True)


def move(src, dst, replace=False):
    """Move and make sure of it, across filesystems too. The original goes only after its copy has been compared."""
    folder = os.path.dirname(dst)
    if os.lstat(src).st_dev == os.stat(folder).st_dev:
        return _rename(src, dst, replace)
    if not os.access(os.path.dirname(src), os.W_OK):
        raise OSError(f"no permission to remove {src} from its folder")
    before = state(src, loose=True)
    if replace:  # swap it in with one rename, so dst is never missing or half written
        tmp = os.path.join(folder, f"{TMP}{uuid.uuid4().hex[:8]}")
        copy(src, tmp, check=lambda t: state(t, loose=True) == before)
        try:
            _rename(tmp, dst, True)
        except OSError:
            erase(tmp, ours=True)
            raise
    else:
        copy(src, dst, check=lambda t: state(t, loose=True) == before)
    if state(src, loose=True) != before:
        raise Partial(f"{src} changed while it was being copied to {dst}, so the original was kept")
    try:
        erase(src)
    except OSError:
        raise Partial(f"copied {src} to {dst}, but could not remove all of the original") from None


def slot(run):
    """A new private path for something this run replaces or deletes."""
    base = os.path.join(os.path.dirname(DB), "backups")
    for folder in (base, os.path.join(base, run)):
        os.makedirs(folder, 0o700, exist_ok=True)
    return os.path.join(folder, uuid.uuid4().hex[:12])


# --- receipt ---

def _above(path):
    while path != (path := os.path.dirname(path)):
        yield path


def _settled(acts):
    """The actions whose files no later action of the run touched, so the disk should still match them."""
    out, later, above = [], set(), set()  # paths used by later actions, and every folder above those
    for a in reversed(acts):
        paths = [p for p in (a["src"], a["dst"]) if p]
        if not any(p in later or p in above or later.intersection(_above(p)) for p in paths):
            out.append(a)
        later.update(paths)
        for p in paths:
            above.update(_above(p))
    return out[::-1]


def _undoable(a):
    return a["state"] == DONE and a["kind"] != "other" and not (a["kind"] == "delete" and not a["backup"])


def _changed(a):
    """Why this action can't be reversed as things are now, or None."""
    src, dst, kind = a["src"], a["dst"], a["kind"]
    if kind in ("move", "trash", "delete", "rmdir"):
        if os.path.lexists(src):
            return f"there is something at {show(src)} again"
        if not os.path.isdir(os.path.dirname(src)):
            return f"the folder {show(os.path.dirname(src))} is gone"
    if kind not in ("delete", "rmdir") and state(dst) != a["after"]:
        return f"{show(dst)} " + ("changed since" if os.path.lexists(dst) else "is gone")
    if a["backup"] and kind != "trash" and state(a["backup"]) != a["before"]:
        return f"the saved copy of {show(dst or src)} is damaged"
    return None


def _item(a):
    src, dst, kind = (show(a["src"]) if a["src"] else None), (show(a["dst"]) if a["dst"] else None), a["kind"]
    name = os.path.basename(src or "")
    over = a["backup"] and kind in ("move", "copy", "create", "link")
    text = {"move": f"Moved {name} to {dst}", "copy": f"Copied {name} to {dst}", "create": f"Created {dst}",
            "mkdir": f"Created the folder {dst}", "link": f"Linked {dst} to {src}", "edit": f"Edited {dst}",
            "times": f"Changed the date of {dst}", "trash": f"Moved {src} to the Trash",
            "delete": f"Deleted {src}" + ("" if a["backup"] else " for good"), "rmdir": f"Deleted the empty folder {src}",
            "other": a["note"]}[kind]
    if over:
        text = f"Replaced {dst}" + (f" with {name}" if src else "")
    return {"op": "overwrite" if over else OPS.get(kind, kind), "text": text, "src": src, "dst": dst,
            "undoable": _undoable(a)}


def _problems(acts):
    out = [show(a["note"]) for a in acts if a["state"] == PROBLEM]
    for a in acts:
        if a["state"] == PENDING:
            where = " and ".join(show(p) for p in (a["src"], a["dst"]) if p)
            out.append(a["note"] or f"A {OPS.get(a['kind'], a['kind'])} was cut off before it finished; check {where}"
                       + (f" (the old version is at {show(a['backup'])})" if a["backup"] else ""))
    for a in _settled([a for a in acts if a["state"] == DONE and a["kind"] != "other"]):
        src, dst, kind = a["src"], a["dst"], a["kind"]
        if dst and not os.path.lexists(dst):
            out.append(f"{show(dst)} is missing")
        elif kind in ("move", "trash", "delete", "rmdir") and os.path.lexists(src):
            out.append(f"{show(src)} is still there")
        elif dst and os.path.isfile(dst) and not os.path.islink(dst):
            size = a["after"].split()[1]
            if str(os.path.getsize(dst)) != size:
                out.append(f"{show(dst)} is {os.path.getsize(dst)} bytes, but was {size} when Mus finished with it")
    return out


def receipt(run):
    """{"items": [...], "undoable": bool, "problems": [...]} for the run, in the contract's receipt shape.

    `problems` comes from looking at the disk again now: a missing destination, a source still there, a wrong size.
    It also lists file commands that refused, failed or were cut off, even if the script itself exited 0."""
    acts = _acts(run)
    done = [a for a in acts if a["state"] == DONE]
    row = _sql("SELECT undone FROM runs WHERE id = ?", (run,))
    if row and row[0]["undone"]:
        return {"items": [_item(a) for a in done], "undoable": False, "problems": []}
    return {"items": [_item(a) for a in done], "undoable": _refusal(acts) is None, "problems": _problems(acts)}


# --- undo ---

def _refusal(acts):
    """Why undo would refuse, as far as can be told without touching anything; None if it may start."""
    acts = [a for a in acts if a["state"] != PROBLEM]
    if not acts:
        return "Mus has no record of changing a file here"
    for a in acts:
        if a["state"] == PENDING:
            return f"one step was cut off halfway, at {show(a['dst'] or a['src'] or a['note'] or '')}"
        if not _undoable(a):
            return f"part of it can't be undone: {_item(a)['text']}"
    if why := next(filter(None, map(_changed, _settled(acts))), None):
        return why
    known = {p for a in acts for q in (a["src"], a["dst"]) if q for p in (q, *_above(q))}
    for a in acts:
        if a["kind"] == "mkdir" and os.path.isdir(a["dst"]):
            for name in os.listdir(a["dst"]):
                if os.path.join(a["dst"], name) not in known:  # made with >, by a program or by the user
                    return f"{show(os.path.join(a['dst'], name))} is in a new folder, but Mus has no record of making it"
    return None


def _reverse(a, back, asides, left):
    """Reverse one action. Each step that worked adds its way back, for when a later one fails."""
    src, dst, kind, backup = a["src"], a["dst"], a["kind"], a["backup"]

    def shift(x, y):
        try:
            move(x, y)
        except Partial:  # y is complete, only leftovers of x remain
            left.append(x)
        back.append(lambda: move(y, x))
        asides[:] = [y + p[len(x):] if under(p, x) else p for p in asides]  # what we set aside may have moved along

    if why := _changed(a):
        raise OSError(why)
    if kind == "delete":
        return shift(backup, src)
    if kind == "rmdir":
        mode, mtime = map(int, a["before"].split())
        os.mkdir(src)
        back.append(lambda: os.rmdir(src))
        os.chmod(src, mode)
        return os.utime(src, ns=(mtime, mtime))
    if kind == "times":
        now = os.stat(dst)
        back.append(lambda: os.utime(dst, ns=(now.st_atime_ns, now.st_mtime_ns)))
        return os.utime(dst, ns=tuple(map(int, a["before"].split())))
    if kind == "trash":
        shift(dst, src)
        os.unlink(backup)

        def info():
            with open(backup, "x") as f:
                f.write(a["note"])
        return back.append(info)
    if kind == "move":
        shift(dst, src)
    else:  # Mus made it. Set it aside instead of deleting it, until everything else has worked
        aside = os.path.join(os.path.dirname(dst), f"{ASIDE}{uuid.uuid4().hex[:8]}")
        os.rename(dst, aside)
        back.append(lambda: os.rename(aside, dst))
        asides.append(aside)
    if backup:
        copy(backup, dst)
        back.append(lambda: erase(dst, ours=True))


def undo(run):
    """Reverse the run's actions, newest first. Returns (ok, plain words). Refuses if a file changed since.

    Nothing is overwritten and nothing is deleted before every step has worked. If one fails midway, the steps already
    taken are reversed again, so the files end up as they were before undo."""
    import fcntl
    os.makedirs(os.path.dirname(DB), 0o700, exist_ok=True)
    with open(os.path.join(os.path.dirname(DB), "undo.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # two quick taps on Undo must not run side by side
        row = _sql("SELECT undone FROM runs WHERE id = ?", (run,))
        if row and row[0]["undone"]:
            return False, "This was already undone."
        acts = _acts(run)
        if why := _refusal(acts):
            return False, f"Nothing was undone: {why}."
        acts = [a for a in acts if a["state"] == DONE]
        back, asides, left = [], [], []
        try:
            for a in reversed(acts):
                _reverse(a, back, asides, left)
            _sql("UPDATE runs SET undone = 1 WHERE id = ?", (run,))
        except (OSError, sqlite3.Error) as e:
            try:
                for step in reversed(back):
                    step()
            except OSError as worse:
                return False, show(f"Undo stopped halfway ({e}), and going back failed too ({worse}). Nothing was "
                                   f"deleted; files set aside have names starting with {ASIDE}.")
            return False, show(f"Nothing was undone: {e}.")
        for p in reversed(asides):  # newest first: one set aside later may hold earlier ones
            try:
                erase(p, ours=True)
            except OSError:
                left.append(p)
    n = len(acts)
    return True, show(f"Undone: {n} change{'s' * (n != 1)} reversed." + (f" Could not clear away {', '.join(left)}."
                                                                         if left else ""))


def prune(days=KEEP_DAYS):
    """Drop saved copies older than this. They hold what the user deleted or replaced, so they must not pile up."""
    base = os.path.join(os.path.dirname(DB), "backups")
    for row in _sql("SELECT id FROM runs WHERE at < ?", (time.time() - days * 86400,)):
        folder = os.path.join(base, row["id"])
        if re.fullmatch(r"[0-9a-f]{12}", row["id"]) and os.path.isdir(folder):
            try:
                erase(folder, ours=True)
            except OSError:  # next time
                continue
            _sql("UPDATE acts SET backup = NULL, kind = CASE WHEN kind = 'delete' THEN kind ELSE 'other' END, "
                 "note = coalesce(note, 'Replaced or edited ' || CAST(dst AS TEXT)) WHERE run = ? "
                 "AND backup IS NOT NULL AND kind != 'trash'", (row["id"],))


def forget(chat):
    """Drop the chat's journal rows and backups."""
    for row in _sql("SELECT id FROM runs WHERE chat = ?", (str(chat),)):
        folder = os.path.join(os.path.dirname(DB), "backups", row["id"])
        if re.fullmatch(r"[0-9a-f]{12}", row["id"]) and os.path.isdir(folder):  # an id becomes a path to delete
            erase(folder, ours=True)
        _sql("DELETE FROM acts WHERE run = ?", (row["id"],))
        _sql("DELETE FROM runs WHERE id = ?", (row["id"],))
