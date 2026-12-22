"""Skills: folders with a SKILL.md that teach Mus a tool. Bundled ones in mus/skills_bundled, the user's in ~/.config/mus/skills."""


def every():
    """[{"name", "description", "enabled", "available", "source"}] for all skills. A user skill replaces a bundled one."""
    raise NotImplementedError


def listing():
    """Prompt text with one line per usable skill (enabled, and its command installed); empty string if none."""
    raise NotImplementedError


def load(name):
    """The full instructions of one usable skill, or None."""
    raise NotImplementedError


def gates():
    """(regex, reason) pairs from usable skills, for runner.risks. They only ever add approvals."""
    raise NotImplementedError


def mail_preview(script):
    """The approve event's `mail` value if the script sends mail and every part can be read reliably, else None."""
    raise NotImplementedError
