"""Offline checks for key rotation."""
import tempfile
from pathlib import Path

from helpers import quota, quota_error, run


def test_quota():
    quota.STATE = Path(tempfile.mkdtemp()) / "quota.json"
    quota.GUESS = {"minute": 2, "day": 100}
    # preemptive: the first key until its minute budget is used, then the next
    assert [quota.take(["x", "y"]) for _ in range(3)] == ["x", "x", "y"]
    # a 429 benches the key, the same turn moves on to the next key, and the real daily limit is learned
    stub, ev = run([quota_error("PerDay", 20), ["hi"]], keys=("k1", "k2"))
    assert stub.keys == ["k1", "k2"] and ev[-1] == {"t": "done"}
    assert quota._load()["limits"]["day"] == 20 and quota.take(["k1", "k2"], record=False) == "k2"
    # every key out of quota: one clear error
    stub, ev = run([quota_error("PerMinute", 5), quota_error("PerMinute", 5)], keys=("a", "b"))
    assert ev[-1]["t"] == "error" and "quota" in ev[-1]["v"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
