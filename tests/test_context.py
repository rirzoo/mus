"""Offline checks for the snapshot, mus.md and personality.md. python3 tests/test_context.py"""
import os
import stat
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
os.environ.update(HOME=str(ROOT), XDG_CONFIG_HOME=str(ROOT / "config"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mus import config, context, skills  # noqa: E402

DIR = ROOT / "config/mus"
assert context.CACHE.is_relative_to(ROOT) and context.NOTES == DIR / "mus.md"
assert context.PREFS == DIR / "personality.md"
OFF, BUILDS = [], []
config.load = lambda: {"skills_off": OFF}
build = context.build
context.build = lambda: BUILDS.append(1) or build()
context.sh = lambda cmd: ""  # no gsettings or xdg calls
context.apps = lambda: []


def clear():
    DIR.mkdir(parents=True, exist_ok=True)
    for f in DIR.iterdir():
        if not f.is_dir():
            f.unlink()
    context.CACHE.unlink(missing_ok=True)
    BUILDS.clear()


def test_old_files_get_their_new_names():
    clear()
    (DIR / "notes.md").write_text("tools means ~/t\n")
    (DIR / "prefs.md").write_text("- Tone: plain\n")
    text = context.get()
    assert "tools means ~/t" in text and "- Tone: plain" in text
    assert context.NOTES.read_text() == "tools means ~/t\n" and context.PREFS.read_text() == "- Tone: plain\n"
    assert sorted(f.name for f in DIR.glob("*.md")) == ["mus.md", "personality.md"]


def test_both_files_old_one_stays_unread():
    clear()
    (DIR / "notes.md").write_text("old fact")
    context.NOTES.write_text("new fact")
    text = context.get()
    assert "new fact" in text and "old fact" not in text
    assert (DIR / "notes.md").read_text() == "old fact" and context.NOTES.read_text() == "new fact"


def test_save_note():
    clear()
    (DIR / "notes.md").write_text("- Mum is on the family list\nno newline at the end")
    context.get()
    context.save_note("  tools\nmeans\x00\x1b ~/t\r\n")
    assert context.NOTES.read_text() == "- Mum is on the family list\nno newline at the end\ntools means ~/t\n"
    assert not (DIR / "notes.md").exists()
    assert "tools means ~/t" in context.get() and len(BUILDS) == 2
    context.get()
    assert len(BUILDS) == 2
    before = context.NOTES.read_text()
    context.save_note("Tools means ~/t")
    context.save_note("mum is on the family list")
    assert context.NOTES.read_text() == before
    context.save_note("x" * 5000)
    assert context.NOTES.read_text().splitlines()[-1] == "x" * context.MAX_NOTE == context.clean_note("x" * 5000)
    for bad in ("", " \n\t", "\x00"):
        try:
            context.save_note(bad)
            assert False, "saved nothing"
        except ValueError:
            pass


def test_save_note_keeps_what_is_there():
    clear()
    real = ROOT / "dotfiles.md"
    real.write_bytes(b"caf\xe9\n")  # not UTF-8, and a symlink with its own mode
    real.chmod(0o600)
    context.NOTES.symlink_to(real)
    threads = [threading.Thread(target=context.save_note, args=(f"note {i}",)) for i in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert context.NOTES.is_symlink() and real.read_bytes().startswith(b"caf\xe9\n")
    assert len(real.read_bytes().splitlines()) == 21 and stat.S_IMODE(real.stat().st_mode) == 0o600
    replace, before = os.replace, real.read_bytes()

    def fail(*a):
        raise OSError("disk full")
    os.replace = fail
    try:
        context.save_note("lost")
        assert False, "hid the failure"
    except OSError:
        pass
    finally:
        os.replace = replace
    assert real.read_bytes() == before and not list(ROOT.glob(".mus.md-*"))
    assert "note 7" in context.get()


def test_note_saved_during_a_rebuild_is_not_missed():
    clear()
    inner = context.build

    def slow():
        text = inner()
        context.save_note("late fact")
        return text
    context.build = slow
    assert "late fact" not in context.get()
    context.build = inner
    assert "late fact" in context.get()


def test_skills_never_go_stale():
    clear()
    bins, path = ROOT / "bin", os.environ["PATH"]
    bins.mkdir()
    os.environ["PATH"] = str(bins)
    try:
        assert "homer" not in context.get()
        (bins / "homer").write_text("#!/bin/sh\nexit 1\n")
        (bins / "homer").chmod(0o755)
        assert "- homer: " in context.get()
        OFF.append("homer")
        assert "- homer: " not in context.get()
        mine = skills.USER / "mine/SKILL.md"
        mine.parent.mkdir(parents=True)
        mine.write_text("---\ndescription: Does things\n---\nBody")
        assert "- mine: Does things" in context.get()
        mine.unlink()
        assert "## skills" not in context.get()
        assert len(BUILDS) == 1  # none of that needed a new snapshot
    finally:
        os.environ["PATH"] = path


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
