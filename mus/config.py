"""Settings from ~/.config/mus/config.json and API keys from the keyring."""

FAST = "gemini:gemini-3.5-flash-lite"
STRONG = "gemini:gemini-3.8-flash"


def load():
    """The settings with defaults filled in: fast, strong, providers, skills_off. Reloaded when the file changes."""
    raise NotImplementedError


def save(**changes):
    """Merge these fields into config.json, atomically, keeping fields we don't know."""
    raise NotImplementedError


def keys(provider):
    """Every key for a provider. Gemini also reads GEMINI_API_KEY / GOOGLE_API_KEY, as before."""
    raise NotImplementedError


def set_keys(provider, values):
    """Replace a provider's keys in the keyring; an empty list removes them."""
    raise NotImplementedError
