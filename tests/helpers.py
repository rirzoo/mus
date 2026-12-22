"""A fake Gemini client and a scratch state folder for the offline checks."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from types import SimpleNamespace as NS  # noqa: E402

from mus import agent, context, memory, quota  # noqa: E402

memory.DB = Path(tempfile.mkdtemp()) / "memory.db"
quota.STATE = Path(tempfile.mkdtemp()) / "quota.json"
context.get = lambda: "(snapshot)"


class Stub:
    """Fake genai client: each turn is a list of text chunks (one stream chunk each) or an exception to raise."""

    def __init__(self, turns, finish=None):
        self.turns, self.calls, self.finish, self.keys = list(turns), 0, finish, []
        self.models = self

    def generate_content_stream(self, model, contents, config):
        turn = self.turns[self.calls]
        self.calls += 1
        if isinstance(turn, Exception):
            raise turn
        parts = [NS(text=c, thought=None) for c in turn]
        finish = self.finish or "STOP"
        return [NS(candidates=[NS(content=NS(parts=[p]), finish_reason=finish if p is parts[-1] else None)])
                for p in parts]


def run(turns, prompt="q", approve=lambda s: False, finish=None, keys=("k1",)):
    stub = Stub(turns, finish)
    agent.api_keys = lambda: list(keys)
    agent.client = lambda key=None: stub.keys.append(key) or stub
    events = []
    agent.ask(prompt, events.append, approve, fresh=True)
    return stub, events


def shown(ev):
    return "".join(e["v"] for e in ev if e["t"] == "text")


def quota_error(kind, value, delay="30s"):
    from google.genai import errors
    return errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED", "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaId": f"GenerateRequests{kind}PerProjectPerModel-FreeTier", "quotaValue": str(value)}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]}})


def waits(ev):
    return [e["why"] for e in ev if e["t"] == "wait" and e["why"] != "work"]
