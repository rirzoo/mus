"""Offline checks for the approval gate, the <run> loop, § handling and wait events."""
import tempfile
from pathlib import Path

from helpers import Stub, agent, memory, quota_error, run, shown, waits


def test_gate():
    for s in ("sudo dnf install -y cowsay", "rm -rf ~/x", "dd if=a of=/dev/sda", "pkexec true", "mkfs.ext4 /dev/sdb1",
              "chmod -R 777 /", "echo x > /dev/sda"):
        assert agent.GATED.search(s), s
    for s in ("mv -n ~/Downloads/a.jpg ~/projects/", "gio trash old.txt", "rmdir empty", "ls -l /", "dnf list cowsay",
              "chmod -R 755 ~/proj"):
        assert not agent.GATED.search(s), s


def test_loop():
    # § marker split across chunks is stripped and the answer remembered
    stub, ev = run([["§", " Press `Super+T`"]], prompt="terminal shortcut")
    assert shown(ev) == "Press `Super+T`"
    assert memory.lookup("terminal shortcut") == "Press `Super+T`"
    # a § the model repeats on later lines never reaches the screen
    stub, ev = run([["§ UI: `Shift+Super+S`\n§ Window: `Alt+Print`"]])
    assert shown(ev) == "UI: `Shift+Super+S`\nWindow: `Alt+Print`"
    # a successful script with <done> ends the prompt without a second call; a tag split across chunks stays hidden
    stub, ev = run([["Checking.\n<r", "un>\necho 42\n</run>\n<done>answer: {out}</done>"]])
    assert stub.calls == 1 and ev[-1] == {"t": "done", "v": "answer: 42"} and shown(ev) == "Checking.\n"
    # a fenced script still runs
    stub, ev = run([["<run>\n```bash\necho 7\n```\n</run><done>{out}</done>"]])
    assert ev[-1] == {"t": "done", "v": "7"}
    # a failing script goes back to the model, which then finishes
    stub, ev = run([["<run>exit 3</run><done>ok</done>"], ["fixed"]])
    assert stub.calls == 2 and ev[-1] == {"t": "done"}
    # gated script: declined means it never runs
    marker = Path(tempfile.mkdtemp()) / "ran"
    stub, ev = run([[f"<run>sudo true; touch {marker}</run><done>ok</done>"], ["run it yourself"]])
    assert stub.calls == 2 and not marker.exists()
    # an unclosed <run> is reported back, not executed
    stub, ev = run([["<run>\necho hi"], ["sorry"]])
    assert stub.calls == 2 and not any(e["t"] == "run" for e in ev)
    # a safety block ends the prompt with an error instead of looping
    stub, ev = run([["no"]], finish="SAFETY")
    assert stub.calls == 1 and ev[-1]["t"] == "error"


def test_wait():
    import time
    # each turn's first chunk says the model has started; a failed script says it's retrying, a 429 that it switched keys
    stub, ev = run([["<run>exit 3</run><done>ok</done>"], ["fixed"]])
    assert [e["why"] for e in ev if e["t"] == "wait"] == ["work", "retry", "work"]
    stub, ev = run([quota_error("PerMinute", 5), ["hi"]], keys=("q1", "q2"))
    assert waits(ev) == ["quota"]
    # a declined approval isn't a retry
    stub, ev = run([["<run>sudo true</run><done>ok</done>"], ["run it yourself"]])
    assert waits(ev) == []
    # a late first token: the ping decides whether the model, the network or the connection is the problem
    import httpx

    def ping(err):
        def get(model, config):
            if err:
                raise err
        return get
    agent.SLOW_FIRST = 0.05
    for err, why in ((None, "model"), (httpx.ReadTimeout("slow"), "network"), (httpx.ConnectError("down"), "offline")):
        stub = Stub([["hi"]])
        stub.get = ping(err)
        gen = stub.generate_content_stream
        stub.generate_content_stream = lambda **kw: (time.sleep(0.4), gen(**kw))[1]
        agent.client = lambda key=None: stub
        ev = []
        agent.ask("q", ev.append, lambda s: False, fresh=True)
        assert waits(ev) == [why] and ev[-1] == {"t": "done"}, ev
    agent.SLOW_FIRST = 2.5


def test_prompt():
    # who made Mus and which model it runs on come from about.md, filled in once at import
    assert "{about}" not in agent.SYSTEM and "{model}" not in agent.SYSTEM
    assert "Romir made Mus" in agent.SYSTEM and agent.MODEL in agent.SYSTEM


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
