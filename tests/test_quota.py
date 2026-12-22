"""Offline checks for key rotation."""
import tempfile
from pathlib import Path

from helpers import quota


def test_quota():
    quota.STATE = Path(tempfile.mkdtemp()) / "quota.json"
    quota.GUESS = {"minute": 2, "day": 100}
    # preemptive: the first key until its minute budget is used, then the next
    assert [quota.take(["x", "y"]) for _ in range(3)] == ["x", "x", "y"]
    # a 429 benches the key, and the real daily limit is learned from it
    quota.exhausted("x", {"quotaId": "PerDay", "quotaValue": "20"})
    assert quota._load()["limits"]["day"] == 20 and quota.take(["x", "y"], record=False) == "y"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
