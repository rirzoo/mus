"""Offline checks for the providers, against small local servers that speak each one's streaming format."""
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["HOME"] = tempfile.mkdtemp()
for name in [n for n in os.environ if re.search(r"(?i)api_key|_proxy|base_url|langsmith|langchain", n)]:
    del os.environ[name]

from mus import config, models, quota  # noqa: E402

quota.STATE = Path(os.environ["HOME"]) / "quota.json"
KINDS = ("gemini", "anthropic", "openai")
K1, K2 = "sk-first-key-0001", "sk-second-key-0002"
models.RETRY_WAITS = (0.01,)


def sse(*events, kind):
    return "".join((f"event: {e['type']}\n" if kind == "anthropic" else "") + f"data: {json.dumps(e)}\n\n"
                   for e in events) + ("data: [DONE]\n\n" if kind == "openai" else "")


def reply(kind, texts, finish="stop"):
    """What this provider streams for these pieces of text."""
    if kind == "gemini":
        why = {"stop": "STOP", "length": "MAX_TOKENS", "blocked": "SAFETY"}[finish]
        return sse(*({"candidates": [{"content": {"role": "model", "parts": [{"text": t}]}}]} for t in texts),
                   {"candidates": [{"content": {"role": "model", "parts": [{"text": ""}]}, "finishReason": why}]}, kind=kind)
    if kind == "anthropic":
        why = {"stop": "end_turn", "length": "max_tokens", "blocked": "refusal"}[finish]
        return sse({"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "m",
                                                         "content": [], "stop_reason": None, "stop_sequence": None,
                                                         "usage": {"input_tokens": 1, "output_tokens": 1}}},
                   {"type": "content_block_start", "index": 0,
                    "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
                   {"type": "content_block_delta", "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "SECRET THOUGHT"}},
                   {"type": "content_block_stop", "index": 0},
                   {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
                   *({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": t}} for t in texts),
                   {"type": "content_block_stop", "index": 1},
                   {"type": "message_delta", "delta": {"stop_reason": why, "stop_sequence": None},
                    "usage": {"output_tokens": 2}},
                   {"type": "message_stop"}, kind=kind)
    why = {"stop": "stop", "length": "length", "blocked": "content_filter"}[finish]
    base = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    return sse(*({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": t}, "finish_reason": None}]}
                 for t in texts), {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": why}]}, kind=kind)


def refuse(kind, code, message="nope"):
    """An error reply in this provider's shape; it quotes the key back, as OpenAI does."""
    name = {401: "authentication_error", 429: "rate_limit_error", 404: "not_found_error"}
    name = name.get(code, "api_error")
    status = {401: "UNAUTHENTICATED", 429: "RESOURCE_EXHAUSTED", 404: "NOT_FOUND"}.get(code, "UNAVAILABLE")
    err = {"message": f"{message} {K1}", "type": name, "code": code, "status": status}
    return code, json.dumps({"type": "error", "error": err})


class Server(ThreadingHTTPServer):
    """Plays the given answers in order: a body, (status, body), or a function that writes to the handler."""
    daemon_threads = True

    def __init__(self, *answers):
        self.answers, self.seen, self.conns, self.get = list(answers), [], set(), (200, '{"data": [], "models": []}')
        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server_port}"

    def handle_error(self, request, client_address):  # a client hanging up is part of the checks
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def answer(self, code, body, kind="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        self.server.conns.add(self.client_address)
        self.answer(*self.server.get)

    def do_POST(self):
        self.server.conns.add(self.client_address)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = self.headers.get("x-goog-api-key") or self.headers.get("x-api-key") or self.headers.get("Authorization", "")
        self.server.seen.append((key.removeprefix("Bearer "), body))
        a = self.server.answers.pop(0)
        if callable(a):
            a(self)
        elif isinstance(a, tuple):
            self.answer(*a)
        else:
            self.answer(200, a, "text/event-stream")


def nobody():
    """An address where nothing listens."""
    with socket.create_server(("127.0.0.1", 0)) as s:
        return f"http://127.0.0.1:{s.getsockname()[1]}"


def use(kind, url, keys=(K1,)):
    config.save(fast=f"{kind}:some-flash", strong=f"{kind}:some-flash", providers={kind: {"base_url": url}})
    config.keys = lambda provider: list(keys)
    quota.STATE.unlink(missing_ok=True)


def ask(kind, *answers, keys=(K1,), tier="fast", url=None):
    """(text, error or None, wait events but `work`, server) for one request."""
    srv = Server(*answers)
    use(kind, url or srv.url, keys)
    events, text, err = [], "", None
    try:
        for t in models.stream(tier, "SYSTEM", [{"role": "user", "text": "hi"}], events.append):
            text += t
    except models.ModelError as e:
        err = e
        assert not any(k in f"{e}{e.__cause__}{e.__context__}" for k in (K1, K2, "sk-")), repr(e)
    waits = [e["why"] for e in events]
    assert waits.count("work") == bool(text), events
    return text, err, [w for w in waits if w != "work"], srv


def test_stream():
    for kind in KINDS:
        text, err, waits, srv = ask(kind, reply(kind, ["Hel", "lo ", "there"]))
        assert (text, err, waits) == ("Hello there", None, []), (kind, text, err)
        assert srv.seen[0][0] == K1, kind


def test_prompts():
    tag = re.compile(r"\[[0-9a-f]{8}\]\nSYSTEM")
    for kind, tier, tagged in (("gemini", "fast", True), ("gemini", "strong", False), ("anthropic", "fast", False),
                               ("openai", "fast", False)):
        body = ask(kind, reply(kind, ["x"]), tier=tier)[3].seen[0][1]
        assert bool(tag.search(json.dumps(body).replace("\\n", "\n"))) == tagged, (kind, tier)
        thinks = body.get("generationConfig", {}).get("thinkingConfig", {})
        assert (str(thinks.get("thinking_level", "")).lower() == "minimal") == tagged, body
        if kind == "anthropic":  # it only caches what's marked
            assert body["system"][0]["cache_control"] and body["cache_control"] and body["max_tokens"] > 8000


def test_errors():
    overloaded = {"type": "error", "error": {"type": "overloaded_error", "message": f"Overloaded {K1}"}}
    for kind in KINDS:
        for code, why in ((401, "key"), (429, "quota"), (404, "api"), (400, "api")):
            text, err, waits, srv = ask(kind, refuse(kind, code))
            assert err and err.why == why and waits == [] and len(srv.seen) == 1, (kind, code, err, len(srv.seen))
        # blocked and cut off: the text so far, then the reason
        for finish, why in (("blocked", "blocked"), ("length", "cutoff")):
            text, err, _, _ = ask(kind, reply(kind, ["par", "t"], finish))
            assert text == "part" and err.why == why, (kind, finish, err)
        # overloaded: one more try, in the open; then an answer or an error
        text, err, waits, srv = ask(kind, refuse(kind, 503), reply(kind, ["ok"]))
        assert (text, err, waits) == ("ok", None, ["model"]), (kind, err)
        text, err, waits, srv = ask(kind, refuse(kind, 503), refuse(kind, 503))
        assert err.why == "api" and "overloaded" in str(err) and len(srv.seen) == 2, (kind, err)
        # nothing listening
        text, err, waits, _ = ask(kind, url=nobody())
        assert err.why == "network" and "is it running" in str(err), (kind, err)
    # Gemini calls a wrong key a bad request; Anthropic can fail inside a stream that began well
    assert ask("gemini", refuse("gemini", 400, "API key not valid."))[1].why == "key"
    text, err, waits, srv = ask("anthropic", sse(overloaded, kind="anthropic"), reply("anthropic", ["ok"]))
    assert (text, err, waits) == ("ok", None, ["model"]), err
    # Gemini refuses a whole prompt without any candidate
    assert ask("gemini", sse({"promptFeedback": {"blockReason": "SAFETY"}}, kind="gemini"))[1].why == "blocked"


def test_dropped():
    def drop(kind):
        def play(h):
            part = reply(kind, ["half", "way"])
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Content-Length", "99999")
            h.end_headers()
            h.wfile.write(part[:part.index("way")].rsplit("\n\n", 1)[0].encode() + b"\n\n")
            h.close_connection = True
        return play
    for kind in KINDS:  # text already shown is never asked for again
        text, err, waits, srv = ask(kind, drop(kind), reply(kind, ["again"]))
        assert text == "half" and err.why == "network" and len(srv.seen) == 1, (kind, text, err)


def test_keys():
    for kind in KINDS:
        text, err, waits, srv = ask(kind, refuse(kind, 429), reply(kind, ["ok"]), keys=(K1, K2))
        assert (text, err, waits) == ("ok", None, ["quota"]) and [k for k, _ in srv.seen] == [K1, K2], (kind, err)
        text, err, waits, srv = ask(kind, refuse(kind, 429), refuse(kind, 429), keys=(K1, K2))
        assert err.why == "quota" and "2 tried" in str(err) and waits == ["quota"], (kind, err)
    use("openai", "https://example.invalid", keys=())
    for call in (lambda: list(models.stream("fast", "s", [], print)), lambda: models.test("openai", "m")):
        try:
            call()
        except models.ModelError as e:
            assert e.why == "key"
        else:
            raise AssertionError("ran without a key")


def test_slow():
    models.SLOW_FIRST, models.SLOW_PING = 0.1, 0.3
    for kind in KINDS:
        slow = lambda h: (time.sleep(0.5), h.answer(200, reply(kind, ["hi"]), "text/event-stream"))  # noqa: B023, E731
        text, err, waits, _ = ask(kind, slow)
        assert (text, err, waits) == ("hi", None, ["model"]), (kind, waits, err)
    # the ping itself decides between a slow network and none
    ev, lock = [], threading.Lock()
    models._probe(nobody(), "X", "", ev.append, threading.Event(), lock)
    mute = socket.create_server(("127.0.0.1", 0))  # accepts, never answers
    models._probe(f"http://127.0.0.1:{mute.getsockname()[1]}", "X", "", ev.append, threading.Event(), lock)
    late = threading.Event()
    late.set()
    models._probe(nobody(), "X", "", ev.append, late, lock)  # the model answered meanwhile: say nothing
    assert [e["why"] for e in ev] == ["offline", "network"], ev
    models.SLOW_FIRST, models.SLOW_PING = 2.5, 1.0


def test_silence():
    models.LOCAL_SILENCE, before = 0.3, models.LOCAL_SILENCE  # a server that stops answering ends the request, in every library
    for kind in KINDS:
        t = time.time()
        err = ask(kind, lambda h: time.sleep(2))[1]
        assert err.why == "network" and time.time() - t < 1.5, (kind, err)
    models.LOCAL_SILENCE = before


def test_stand_in():
    def go(*answers):
        srv = Server(*answers)
        use("openai", srv.url)
        config.save(strong="openai:big")
        ev, text = [], ""
        try:
            for t in models.stream("strong", "S", [{"role": "user", "text": "hi"}], ev.append):
                text += t
        except models.ModelError as e:
            text += f"!{e.why}"
        return text, [b["model"] for _, b in srv.seen], [e["v"] for e in ev if "going on" in e.get("v", "")]
    ok, busy = reply("openai", ["ok"]), refuse("openai", 503)
    models._resting.clear()
    assert go(ok) == ("ok", ["big"], [])
    text, asked, told = go(busy, busy, ok)
    assert text == "ok" and asked == ["big", "big", "some-flash"] and len(told) == 1, (text, asked, told)
    assert go(ok) == ("ok", ["some-flash"], [])  # it rests for a while instead of being asked at every step
    models._resting.clear()
    assert go(refuse("openai", 429), ok)[:2] == ("ok", ["big", "some-flash"])
    models._resting.clear()
    assert go(refuse("openai", 401))[:2] == ("!key", ["big"])  # a wrong key is for the user to fix


def test_closed_early():
    for kind in KINDS:
        hung_up = threading.Event()

        def endless(h):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            h.close_connection = True
            body = reply(kind, ["on "] * 50)  # noqa: B023
            try:
                h.wfile.write(body[:body.rindex("on ")].rsplit("\n\n", 1)[0].encode() + b"\n\n")
                for _ in range(300):
                    h.wfile.write(b": ping\n\n")
                    time.sleep(0.01)
            except OSError:
                hung_up.set()  # noqa: B023
        srv = Server(endless)
        use(kind, srv.url)
        gen = models.stream("fast", "s", [{"role": "user", "text": "hi"}], lambda ev: None)
        assert next(gen) == "on "
        gen.close()
        assert hung_up.wait(1.5), kind


def test_warm_and_clients():
    for kind in KINDS:
        srv = Server(reply(kind, ["a"]), reply(kind, ["b"]))
        use(kind, srv.url)
        models._last_call = 0
        models.warm()
        assert len(srv.conns) == 1, kind
        models.warm()
        list(models.stream("fast", "s", [{"role": "user", "text": "hi"}], lambda ev: None))
        assert len(srv.conns) == 1, (kind, srv.conns)  # the warmed connection is the one that's used
        client = next(iter(models._clients.values()))
        assert len(models._clients) == 1
        config.save(skills_off=[kind])
        list(models.stream("fast", "s", [{"role": "user", "text": "hi"}], lambda ev: None))
        assert next(iter(models._clients.values())) is not client and len(models._clients) == 1
    use("openai", "http://127.0.0.1:9")
    models._last_call = 0
    models.warm()  # nobody there: no fuss


def test_test():
    for kind in KINDS:
        srv = Server(reply(kind, ["OK"]), refuse(kind, 401))
        use(kind, srv.url, keys=(K1, K2))
        try:
            models.test(kind, "some-model")
        except models.ModelError as e:
            assert e.why == "key" and str(e).startswith("key 2 of 2") and "sk-" not in str(e)
        else:
            raise AssertionError("the second key is bad")
        use(kind, srv.url)
        srv.answers = [reply(kind, ["OK"])]
        models.test(kind, "some-model")
        models.test(kind, "")  # no model picked yet: the list of models will do
        srv.get = refuse(kind, 401)
        try:
            models.test(kind, "")
        except models.ModelError as e:
            assert e.why == "key", (kind, e)
        else:
            raise AssertionError(kind)
    try:
        models.test("nobody", "m")
    except models.ModelError as e:
        assert "no provider" in str(e)
    # a local server needs no key
    text, err, _, _ = ask("openai", reply("openai", ["ok"]), keys=())
    assert (text, err) == ("ok", None)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
