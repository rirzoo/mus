"""Offline checks for the journal and undo: exact restores, refusals, and going back when a step fails."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mus import journal  # noqa: E402


def fresh():
    base = Path(tempfile.mkdtemp()).resolve()
    journal.DB = base / "state/mus/journal.db"
    (base / "d").mkdir()
    return base / "d"


def tree(top):
    """Everything undo promises to give back: names, types, modes, dates, link targets and contents."""
    out = {}
    for folder, dirs, files in os.walk(top):
        for n in dirs + files:
            p = Path(folder, n)
            s = p.lstat()
            out[str(p.relative_to(top))] = (os.readlink(p) if p.is_symlink() else (oct(s.st_mode), None) if p.is_dir()
                                            else (oct(s.st_mode), s.st_mtime_ns, p.read_bytes()))
    return out


def moved(run, src, dst):
    act = journal.add(run, "move", str(src), str(dst))
    journal.move(str(src), str(dst))
    journal.finish(act, journal.state(str(dst)))


def test_private():
    d = fresh()
    run = journal.begin("c1")
    (d / "a").write_text("a")
    journal.copy(str(d / "a"), journal.slot(run))
    root = journal.DB.parent
    assert root.stat().st_mode & 0o777 == 0o700 and journal.DB.stat().st_mode & 0o777 == 0o600
    assert (root / "backups").stat().st_mode & 0o777 == (root / "backups" / run).stat().st_mode & 0o777 == 0o700


def test_receipt_and_undo():
    d = fresh()
    run = journal.begin("c1")
    assert journal.receipt(run) == {"items": [], "undoable": False, "problems": []}
    (d / "a.txt").write_text("hello")
    before = tree(d)
    moved(run, d / "a.txt", d / "b.txt")
    moved(run, d / "b.txt", d / "c.txt")  # a chain: only the last place counts
    r = journal.receipt(run)
    assert r["undoable"] and not r["problems"] and r["items"][0] == {
        "op": "move", "text": f"Moved a.txt to {d}/b.txt", "src": f"{d}/a.txt", "dst": f"{d}/b.txt", "undoable": True}
    # the receipt looks at the disk again each time
    (d / "c.txt").rename(d / "gone")
    assert journal.receipt(run)["problems"] == [f"{d}/c.txt is missing"]
    (d / "gone").rename(d / "c.txt")
    assert journal.undo(run)[0] and tree(d) == before
    ok, why = journal.undo(run)
    assert not ok and "already" in why and tree(d) == before
    assert journal.receipt(run)["undoable"] is False and not journal.receipt(run)["problems"]


def test_undo_refuses():
    for spoil in (lambda d: (d / "x").write_text("edited since"), lambda d: (d / "x").unlink(),
                  lambda d: (d / "a").write_text("someone else's")):
        d = fresh()
        run = journal.begin("c1")
        (d / "a").write_text("a")
        (d / "b").write_text("b")
        moved(run, d / "a", d / "x")
        moved(run, d / "b", d / "y")
        spoil(d)
        now = tree(d)
        ok, why = journal.undo(run)
        assert not ok and "Nothing was undone" in why and tree(d) == now, why
        assert not journal.receipt(run)["undoable"]


def test_undo_goes_back():
    # the older step fails only once the newer ones are reversed; everything must be as it was before undo
    d = fresh()
    run = journal.begin("c1")
    (d / "a").write_text("a")
    (d / "b").write_text("b")
    act = journal.add(run, "mkdir", dst=str(d / "new"))
    (d / "new").mkdir()
    journal.finish(act, journal.state(str(d / "new"), bare=True))
    moved(run, d / "a", d / "new/a")
    act = journal.add(run, "copy", str(d / "b"), str(d / "new/b"))
    journal.copy(str(d / "b"), str(d / "new/b"))
    journal.finish(act, journal.state(str(d / "new/b")))
    (d / "new/mine").write_text("the user's file, unknown to the journal")
    now = tree(d)
    ok, why = journal.undo(run)
    assert not ok and "no record" in why and tree(d) == now and not journal.receipt(run)["undoable"]
    known, journal._refusal = journal._refusal, lambda acts: None  # as if the file came just after that check
    ok, why = journal.undo(run)
    assert not ok and "changed since" in why and tree(d) == now, (why, tree(d))
    journal._refusal = known
    # and a move that fails outright in the middle
    (d / "new/mine").unlink()
    real, calls = journal.move, []

    def flaky(*a, **k):
        calls.append(a)
        if len(calls) == 1:
            raise OSError("disk full")
        return real(*a, **k)
    journal.move = flaky
    now = tree(d)
    assert not journal.undo(run)[0] and tree(d) == now
    journal.move = real
    assert journal.undo(run)[0] and sorted(tree(d)) == ["a", "b"]


def test_cannot_undo():
    d = fresh()
    run = journal.begin("c1")
    (d / "a").write_text("a")
    moved(run, d / "a", d / "b")
    journal.other(run, "Ran as root: true")
    now = tree(d)
    assert not journal.receipt(run)["undoable"] and not journal.undo(run)[0] and tree(d) == now
    run = journal.begin("c1")
    journal.add(run, "move", str(d / "b"), str(d / "c"))  # written before acting, never finished
    r = journal.receipt(run)
    assert "cut off" in r["problems"][0] and not r["items"] and not journal.undo(run)[0]
    run = journal.begin("c1")
    journal.problem(run, "mv: refused")
    assert journal.receipt(run)["problems"] == ["mv: refused"]


def test_forget():
    d = fresh()
    mine, other = journal.begin("c1"), journal.begin("c2")
    (d / "a").mkdir()
    (d / "a/f").write_text("a")
    (d / "a").chmod(0o500)
    for run in (mine, other):
        journal.copy(str(d / "a"), journal.slot(run))
        journal.other(run, "x")
    journal.forget("c1")
    assert not (journal.DB.parent / "backups" / mine).exists() and (journal.DB.parent / "backups" / other).exists()
    assert not journal.receipt(mine)["items"] and journal.receipt(other)["items"]


def test_many_writers():
    fresh()
    code = ("import sys; from mus import journal; journal.DB = sys.argv[1]; r = journal.begin('c')\n"
            "for i in range(20): journal.other('shared', str(i))")
    here = Path(__file__).resolve().parent.parent
    procs = [subprocess.Popen([sys.executable, "-c", code, str(journal.DB)], cwd=here) for _ in range(8)]
    assert not any(p.wait() for p in procs)
    assert len(journal.receipt("shared")["items"]) == 160


def test_prune():
    import time
    home = Path(tempfile.mkdtemp())
    (home / "kept").write_text("x")
    run = journal.begin("p")
    slot = journal.slot(run)
    Path(slot).write_text("secret")
    act = journal.add(run, "delete", str(home / "gone"), None, slot, journal.state(slot))
    journal.finish(act)
    journal.prune()
    assert Path(slot).exists() and journal.receipt(run)["undoable"]  # still fresh
    journal._sql("UPDATE runs SET at = ? WHERE id = ?", (time.time() - 8 * 86400, run))
    journal.prune()
    got = journal.receipt(run)
    assert not Path(slot).exists() and not got["undoable"] and got["items"][0]["text"].endswith("for good")
    assert not journal.undo(run)[0]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
