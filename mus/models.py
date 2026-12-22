"""One way to talk to any provider: pick the model for a tier, stream it, rotate keys, name what went wrong."""


class ModelError(Exception):
    """why is one of key, network, quota, api, blocked, cutoff (see the contract); str() is for people."""

    def __init__(self, why, text):
        super().__init__(text)
        self.why = why


def stream(tier, system, messages, emit):
    """Yield text pieces from the model for tier "fast" or "strong".

    messages is [{"role": "user" or "assistant", "text": str}]. Sends `wait` events through emit(event) for a slow
    start, a key swap, and `work` on the first piece. Raises ModelError. Closing the generator drops the request."""
    raise NotImplementedError


def warm():
    """Open the fast model's connection while the user types. Best effort, never raises."""


def test(provider, model):
    """One tiny request to check a provider's key and model. Raises ModelError."""
    raise NotImplementedError
