"""Offline checks for the command line, with a daemon and without one, and for the prompt files."""
import contextlib
import io
import os
import pty
import signal
import subprocess
import sys
import time
from pathlib import Path

from helpers import (HOME, RECEIPT, agent, call, cli, config, context, daemon, eventually, graph, kinds, model, moved, one,
                     serve, undone)


def mus(*argv, stdin="notty"):
    """Run the CLI in this process; (exit code, stdout, stderr). stdin is what the user types, if there is a terminal."""
    out, err = io.StringIO(), io.StringIO()
    keep, sys.argv, sys.stdin = (sys.argv, sys.stdin), ["mus", *argv], io.StringIO(stdin)
    sys.stdin.isatty = lambda: stdin != "notty"
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main()
            except SystemExit as e:
                code = e.code
    finally:
        sys.argv, sys.stdin = keep
    return code, out.getvalue(), err.getvalue()


def errands():
    m = model("Hi.", "You said hello.")
    assert mus("say hello")[:2] == (0, "Hi.\n") and mus("-c", "what did I say?")[:2] == (0, "You said hello.\n")
    assert "say hello" in m.heard()
    assert "say hello" in mus("chats")[1]
    # a receipt with full paths, then undo of the latest run
    RECEIPT[": mv"] = moved()
    model("<run>: mv</run><done>Moved it.</done>")
    code, out, err = mus("move it")
    assert code == 0 and out.strip() == "Moved it." and "Moved a.jpg to /h/pics/a.jpg" in err and "mus undo" in err
    code, out, _ = mus("undo")
    assert code == 0 and "back to /h/a.jpg" in out and len(undone) == 1
    # approvals: typed yes, typed no, and no terminal to ask
    for typed, runs in (("y\n", True), ("n\n", False), ("", False), ("notty", False)):
        model("<run>: sudo; touch cli-ran</run><done>ok</done>", "Run it yourself.")
        code, out, err = mus("upgrade", stdin=typed)
        assert (HOME / "cli-ran").exists() == runs and ("did not run" in out) != runs, (typed, out)
        assert ("needs root" in err) == (typed != "notty")
        (HOME / "cli-ran").unlink(missing_ok=True)
    model(KeyError("x"))
    assert mus("fail")[0] == 1


def test_without_daemon():
    errands()
    undone.clear()


def test_with_daemon():
    serve()
    errands()


def test_ctrl_c():
    """Ctrl+C in a real terminal stops the run in the daemon and still shows what it changed."""
    p = daemon("<run>touch_and_hang ctrlc</run><done>All done!</done>")
    tty, child = pty.openpty()
    c = subprocess.Popen([sys.executable, "-W", "ignore", "-c", "import sys; from mus import cli; sys.exit(cli.main())", "go"],
                         cwd=Path(__file__).parent.parent, stdin=child, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        eventually((HOME / "ctrlc").exists)
        c.send_signal(signal.SIGINT)
        out, _ = c.communicate(timeout=8)
        assert c.returncode == 1 and "Moved a.jpg to" in out and "stopped" in out and "All done" not in out, out
        assert one({"op": "status"})["active"] is None
    finally:
        p.kill(), p.wait(), c.kill()
        os.close(tty), os.close(child)


def test_plain():
    # a script or file name can't hide itself with escape codes or right-to-left tricks
    assert cli.plain("rm x\x1b[2K\rls\u202e\n\tok") == "rm x\\x1b[2K\\x0dls\\x202e\n\tok"


def test_setup():
    # setup stores Gemini keys through config, answers through context.PREFS, and never calls the real tools here
    ran, saved = [], []
    context.PREFS = HOME / "conf/personality.md"
    cli.UNIT = HOME / "units/mus.service"
    cli.shutil.which = lambda c: f"/bin/{c}"
    cli.run = lambda *cmd: ran.append(cmd)
    cli.has_sudo_password = lambda: True
    cli.subprocess = type("S", (), {"run": lambda *a, **k: type("R", (), {"stdout": f"['{cli.EXT_UUID}']"})})
    config.keys, config.set_keys = lambda p: [], lambda p, v: saved.append((p, v))
    config.locked = lambda p: False
    cli.getpass.getpass = lambda q: "k1"
    typed = iter(["1", "short", "", "", ""])
    keep, __builtins__.input = __builtins__.input, lambda q="": next(typed)
    try:
        out = mus("setup")[1]
    finally:
        __builtins__.input, cli.subprocess = keep, subprocess
    assert saved == [("gemini", ["k1"])] and context.PREFS.read_text() == "- Length: short\n" and "mus settings" in out
    assert "mus serve" in cli.UNIT.read_text() and ran
    # keys that are there but locked are never replaced
    config.locked = lambda p: True
    try:
        cli.cmd_setup(None)
        raise AssertionError("setup went on")
    except SystemExit as e:
        assert "locked" in str(e) and len(saved) == 1


def test_prompt():
    # what Mus says about itself comes from about.md and names the model in use
    assert "{about}" not in graph.SYSTEM and "Romir made Mus" in graph.SYSTEM and "{model}" in graph.SYSTEM
    for tier, name in (("fast", "quick"), ("strong", "clever")):
        text = graph._system(tier)
        assert name in text and "{model}" not in text and text.endswith("(snapshot)")
    # every block the loop understands is explained to the model
    for tag in graph.TAGS.split("|"):
        assert f"<{tag}" in graph.SYSTEM, tag


if __name__ == "__main__":
    for fn in (test_plain, test_prompt, test_without_daemon, test_ctrl_c, test_with_daemon, test_setup):
        fn()
        print("ok", fn.__name__)
