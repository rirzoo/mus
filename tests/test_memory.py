"""Offline checks for remembered answers."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mus import memory  # noqa: E402

memory.DB = Path(tempfile.mkdtemp()) / "memory.db"


def test_memory():
    assert memory.key("What keyboard shortcut do I have to open the browser?") == "browser keyboard open shortcut"
    assert memory.key("shortcut, open browser keyboard") == memory.key("What's the keyboard shortcut to open browsers")
    memory.store("what keyboard shortcut do I have to open the browser?", "`Super+1`")
    assert memory.lookup("keyboard shortcut to open the browser") == "`Super+1`"
    assert memory.lookup("keyboard shortcut to open the browser quickly now") is None  # 4/6 overlap: too far
    memory.store("volume up shortcut", "up")
    assert memory.lookup("volume down shortcut") is None
    assert memory.lookup("shortcut for volume up") == "up"
    memory.forget()
    assert memory.lookup("volume up shortcut") is None


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
