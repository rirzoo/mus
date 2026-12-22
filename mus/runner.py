"""Runs the model's scripts: what needs asking first, the wrappers around file commands, output, stop and timeout."""


def risks(script, gates=()):
    """Plain-word reasons this script must be approved first; empty means it may run now.

    `gates` is extra (regex, reason) pairs from skills. They can only add reasons."""
    raise NotImplementedError


def run(script, run_id, approved=False, on_line=None, stop=None, timeout=600):
    """Run one script in bash from ~. Returns (exit code, output kept for the model).

    File commands go through the journal under run_id. Overwrites and sudo work only if approved.
    on_line(text) gets the latest output line, at most twice a second. stop is a threading.Event: once set, the
    script's whole process group ends and the exit code is 130. A timeout gives 124. Apps it launched stay open."""
    raise NotImplementedError
