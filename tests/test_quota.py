"""Offline checks for key rotation and per-model limits."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mus import quota  # noqa: E402

GEM = "gemini:gemini-3.8-flash"


def google(kind, value, delay="30s"):
    return {"error": {"details": [
        {"violations": [{"quotaId": f"GenerateRequests{kind}PerProjectPerModel-FreeTier", "quotaValue": str(value)}]},
        {"retryDelay": delay}]}}


def fresh(text=None):
    quota.STATE = Path(tempfile.mkdtemp()) / "quota.json"
    if text is not None:
        quota.STATE.write_text(text)


def test_rotation():
    fresh()
    quota.GUESS = {"minute": 2, "day": 100}
    # preemptive: the first key until its minute budget is used, then the next
    assert [quota.take(["x", "y"], model=GEM) for _ in range(3)] == ["x", "x", "y"]
    # another model of the same key has its own budget
    assert quota.take(["x", "y"], model="gemini:other") == "x"
    # other providers stay on one key until it's refused
    assert [quota.take(["x", "y"], model="anthropic:m") for _ in range(4)] == ["x"] * 4
    quota.exhausted("x", {"retryDelay": "30s"}, model="anthropic:m")
    assert quota.take(["x", "y"], model="anthropic:m") == "y"
    assert "x" not in quota._load()["models"]["anthropic:m"]["keys"]  # only a hash of the key is written


def test_limits():
    fresh()
    quota.exhausted("a", google("PerDay", 20), model=GEM)
    assert quota._load()["models"][GEM]["limits"] == {"day": 20}
    assert quota.take(["a", "b"], record=False, model=GEM) == "b"
    assert quota.take(["a", "b"], model="gemini:other") == "a"
    # every key cooling down: the one that's back first
    quota.exhausted("b", google("PerMinute", 5), model=GEM)
    assert quota.take(["a", "b"], model=GEM) == "b"


def test_old_and_damaged_files():
    # the old format had one model: its limits and benched keys carry over to it alone
    fresh(json.dumps({"keys": {quota._id("a"): {"day": quota._today(), "n": 3, "recent": [], "until": 9e12}},
                      "limits": {"day": 500}}))
    assert quota.take(["a", "b"]) == "b" and quota.take(["a", "b"], model=GEM) == "a"
    assert quota._load()["models"][quota.OLD]["limits"] == {"day": 500}
    for text in ("", "{", "[]", "null", '{"models": 3}', '{"models": {"m": 1}}', '{"keys": 1, "limits": []}',
                 '{"models": {"m": {"limits": {"day": "x"}, "keys": {"k": {"n": "x"}}}}}'):
        fresh(text)
        assert quota.take(["a"], model="m") == "a" and quota.take(["a"]) == "a", text
    # nowhere to write: calls go on uncounted
    quota.STATE = Path("/proc/nope/quota.json")
    assert quota.take(["a"]) == "a"
    quota.exhausted("a", None)


def test_processes():
    fresh()
    code = (f"import sys; sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r}); from mus import quota; "
            "from pathlib import Path; "
            f"quota.STATE = Path({str(quota.STATE)!r}); [quota.take(['k']) for _ in range(40)]")
    procs = [subprocess.Popen([sys.executable, "-c", code]) for _ in range(4)]
    assert not any(p.wait() for p in procs)
    assert quota._load()["models"][quota.OLD]["keys"][quota._id("k")]["n"] == 160


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
