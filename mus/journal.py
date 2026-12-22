"""What Mus changed: one row per file action, the receipt built from it, and undo."""


def begin(chat):
    """Start a run for this chat id and return its run id."""
    raise NotImplementedError


def receipt(run):
    """{"items": [...], "undoable": bool, "problems": [...]} for the run, in the contract's receipt shape.

    `problems` comes from looking at the disk again now: a missing destination, a source still there, a wrong size."""
    raise NotImplementedError


def undo(run):
    """Reverse the run's actions, newest first. Returns (ok, plain words). Refuses if a file changed since."""
    raise NotImplementedError


def forget(chat):
    """Drop the chat's journal rows and backups."""
    raise NotImplementedError
