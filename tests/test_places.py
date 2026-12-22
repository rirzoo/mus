"""Offline checks: a name that fits several places is asked about, and a wrong guess is never acted on."""
import os
import sys
import tempfile
from pathlib import Path

HOME = Path(tempfile.mkdtemp()).resolve()
os.environ["HOME"] = str(HOME)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mus import places  # noqa: E402


def home(*names):
    os.system(f"rm -rf '{HOME}'/*")
    for n in names:
        p = HOME / n
        p.parent.mkdir(parents=True, exist_ok=True)
        p.mkdir() if n.endswith("/") else p.write_text("x")


def ask(script, prompt, **kw):
    got = places.check(script, prompt, **kw)
    return got if got is None or "tell" in got else got["options"]


def test_the_users_two_cases():
    # "tools" exists twice, or not where the model says: a move must not go to the nearest guess
    home("projects/tools/", "work/tools/", "Downloads/a.jpg")
    both = ["~/projects/tools", "~/work/tools"]
    for script in ("mv -n ~/Downloads/a.jpg ~/projects/tools/", 'mv "$HOME/Downloads/a.jpg" "$HOME/work/tools/a.jpg"',
                   "cd ~/Downloads && mv a.jpg ../work/tools", "mv ~/Downloads/*.jpg ~/projects/tools/"):
        assert ask(script, "move a.jpg from Downloads to tools") == both, script
    assert ask("mkdir -p ~/tools && mv ~/Downloads/a.jpg ~/tools/", "move a.jpg to tools") == both + ["~/tools"]
    home("projects/tools/", "Downloads/a.jpg")
    got = places.check("mkdir -p ~/tools && mv ~/Downloads/a.jpg ~/tools/", "move a.jpg to tools")
    assert "~/projects/tools does" in got["tell"]
    assert ask("mkdir -p ~/tools && mv ~/Downloads/a.jpg ~/tools/", "move a.jpg to tools", told=got["tell"]) == [
        "~/projects/tools", "~/tools"]  # it insists: the user decides
    assert ask("mv ~/Downloads/a.jpg ~/projects/tools/", "move a.jpg to tools") is None
    # deleting by a bare name
    home("Downloads/notes.txt")
    assert "~/Downloads/notes.txt does" in ask("# delete notes.txt\nrm -f ~/notes.txt", "permanently delete notes.txt")["tell"]
    assert ask("rm ~/Downloads/notes.txt", "permanently delete notes.txt") is None
    home("Downloads/notes.txt", "Documents/notes.txt", ".cache/x/notes.txt")
    two = ["~/Documents/notes.txt", "~/Downloads/notes.txt"]
    for script in ("rm ~/Downloads/notes.txt", "rm -f ~/Documents/notes.txt", "gio trash ~/Downloads/notes.txt",
                   'find ~ -name "notes.txt" -type f -delete', "F=$(find ~ -name notes.txt | head -1); gio trash \"$F\"",
                   "python3 -c 'import os; os.remove(\"" + str(HOME) + "/Downloads/notes.txt\")'"):
        assert ask(script, "permanently delete notes.txt") == two, script
    assert ask("rm ~/Downloads/notes.txt", "delete my notes file") == two  # the ending left out
    assert ask("rm -f ~/notes.txt", "delete notes.txt")[:2] == two


def test_clear_enough():
    home("Downloads/notes.txt", "Documents/notes.txt", "projects/tools/", "work/tools/", "work/Downloads/", "Documents/notes/todo.txt")
    for script, prompt in (
            ("rm ~/Downloads/notes.txt", "delete notes.txt in Downloads"),
            ("rm ~/Downloads/notes.txt", "delete notes.txt from my download folder"),
            ("rm ~/Downloads/notes.txt", "~/Downloads/notes.txt"),
            ("rm ~/Downloads/notes.txt ~/Documents/notes.txt", "delete all notes.txt files"),
            ("mv ~/Downloads/notes.txt ~/work/tools/", "move notes.txt from Downloads to work/tools"),
            ("mv ~/x.txt ~/Downloads/", "move x.txt to Downloads"),  # the standard folder, not work/Downloads
            ("tee ~/Documents/list.txt", "make a file Documents/list.txt"), ("ls ~/projects/tools", "what is in tools"),
            ("tee -a ~/Documents/notes/todo.txt", "add x to my todo list in Documents/notes"),
            ("mv ~/Downloads/notes.txt ~/Downloads/old.txt", "rename notes.txt in Downloads to old.txt"),
            ("mkdir ~/tools", "make a new folder called tools"), ("gtk-launch firefox", "open tools")):
        assert ask(script, prompt) is None, (script, prompt, ask(script, prompt))
    go = "mv ~/x.txt ~/work/tools/"
    assert ask(go, "move it to tools", known='"tools" means ~/work/tools') is None  # the user's notes decide
    assert ask(go, "move it to tools", known=str(HOME / "work/tools/a.jpg")) is None  # used before in this chat
    assert ask(go, "move it to tools", known='"tools" means ~/projects/tools')
    # the user said which one, and the script has the other
    assert ask("rm ~/Documents/notes.txt", "delete notes.txt in Downloads") == ["~/Downloads/notes.txt", "~/Documents/notes.txt"]


def test_deletes_name_their_files():
    home("a.tmp", "b.tmp", "old/x")
    for script in ("find ~ -name '*.tmp' -delete", "find ~ -name '*.tmp' -exec rm {} +", "ls | xargs rm -f"):
        got = places.check(script, "clean up temp files")
        assert "exact paths" in got["tell"] and places.check(script, "clean up temp files", told=got["tell"]) == got
        assert places.doomed(script)[1] is False, script
    assert places.doomed("set -e\nrm -f ~/*.tmp\ncd ~ && rm -r old missing") == (
        ["~/a.tmp", "~/b.tmp", "~/old/ and everything in it"], True)
    assert places.doomed('for f in *.tmp; do rm "$f"; done') == ([], False)
    assert places.doomed("sudo rm ~/a.tmp") == (["~/a.tmp"], True) and places.doomed("sudo dnf install x") == ([], True)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
