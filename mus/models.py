"""One way to talk to any provider: pick the model for a tier, stream it, rotate keys, name what went wrong."""
import re
import threading
import time
import uuid

from . import config, quota

# no first word by now (usually ~1.5 s): ping the provider to tell a slow network from a slow model
SLOW_FIRST, SLOW_PING = 2.5, 1.0
RETRY_WAITS = (1.0, 4.0)  # overloaded: ask again after these pauses
IDLE = 240  # seconds a warmed connection is kept; the libraries' own 5 s ends while the user is still typing
SILENCE = 60  # seconds without a byte before a request counts as dead
LOCAL_SILENCE = 600  # a model on this computer may need minutes to load and think
REST = 120  # seconds the fast model stands in after the strong one couldn't answer
LABELS = {"gemini": "Gemini", "anthropic": "Anthropic", "openai": "OpenAI"}
KEYISH = re.compile(r"\b(sk-|AIza|AQ\.)[\w.*-]{6,}")  # also catches a key a provider quotes back half-hidden
_clients, _cfg = {}, None
_lock = threading.Lock()
_last_call = 0.0
_resting = {}  # strong model -> when to ask it again


class ModelError(Exception):
    """why is one of key, network, quota, api, blocked, cutoff (see the contract); str() is for people."""

    def __init__(self, why, text, busy=False):
        super().__init__(text)
        self.why, self.busy = why, busy  # busy: this model can't answer now, another one may


def _model(name):
    """(provider's settings, provider, model, keys) for "provider:model". A local server gets one empty key."""
    provider, _, model = name.partition(":")
    p = config.load()["providers"].get(provider)
    if p is None:
        raise ModelError("api", f"no provider called {provider} in the settings, or its address isn't usable")
    ks = config.keys(provider)
    if not ks and config.is_local(p["base_url"]):
        ks = [""]
    if not ks:
        raise ModelError("key", f"no API key for {_label(provider)}; add one in Mus settings or run `mus setup`")
    return p, provider, model, ks


def _label(provider):
    return LABELS.get(provider, provider)


def _client(p, model, key, quick):
    """The chat model for one key, kept so its connection is reused. All of them go when the settings change."""
    global _cfg
    with _lock:
        if (cfg := config.load()) != _cfg:
            _clients.clear()
            _cfg = cfg
        at = (p["kind"], p["base_url"], model, key, quick)
        if at not in _clients:
            _clients[at] = _build(p["kind"], p["base_url"], model, key, quick)
        return _clients[at]


def _build(kind, url, model, key, quick):
    import httpx2  # what all three SDKs use now, in place of httpx
    net = {"timeout": httpx2.Timeout(LOCAL_SILENCE if config.is_local(url) else SILENCE, connect=15), "limits": httpx2.Limits(keepalive_expiry=IDLE)}
    # one attempt each: the libraries retry in silence, and a wait has to be shown
    if kind == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI
        # Google's SDK overrides the client's timeout with none at all, request by request; put it back
        limits = net["timeout"].as_dict()
        net["event_hooks"] = {"request": [lambda r: r.extensions.update(timeout=limits)]}
        # Gemini 1 and 2 don't know thinking levels, and Pro has no minimal one
        minimal = quick and "flash" in model and not re.search(r"gemini-[12]\b", model)
        fast = {"max_output_tokens": 8000, **({"thinking_level": "minimal"} if minimal else {})} if quick else {}
        return ChatGoogleGenerativeAI(model=model, google_api_key=key, base_url=url, vertexai=False, max_retries=1,
                                      temperature=None, client_args=net, use_interactions_api=False, **fast)
    if kind == "anthropic":
        import anthropic
        from langchain_anthropic import ChatAnthropic
        # max_tokens covers thinking too, and the adapter falls back to 4096 for models it hasn't heard of
        return ChatAnthropic(model=model, api_key=key or "none", base_url=url, max_retries=0, max_tokens=32000,
                             timeout=net["timeout"], http_client=anthropic.DefaultHttpxClient(**net))
    import openai
    from langchain_openai import ChatOpenAI
    ours = url == config.BUILTIN["openai"]["base_url"]  # other servers may lack the Responses API and finish reasons
    return ChatOpenAI(model=model, api_key=key or "none", base_url=url, max_retries=0, timeout=net["timeout"],
                      http_client=openai.DefaultHttpxClient(**net), require_finish_signal=ours,
                      **({} if ours else {"use_responses_api": False}))


def _messages(kind, quick, system, messages):
    """(LangChain messages, extra arguments), with each provider's prompt cache helped or avoided."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
    extra = {}
    if kind == "gemini" and quick:
        # The random tag makes every prompt a cache miss on purpose. Measured on 2026-10-15: Gemini's implicit cache
        # hits answered 1-2 s slower than misses, and free-tier keys get no caching discount to lose.
        system = f"[{uuid.uuid4().hex[:8]}]\n{system}"
    elif kind == "anthropic":  # it only caches what is marked: the system prompt, and the chat so far
        mark = {"type": "ephemeral"}
        system, extra = [{"type": "text", "text": system, "cache_control": mark}], {"cache_control": mark}
    return [SystemMessage(system)] + [(AIMessage if m["role"] == "assistant" else HumanMessage)(m["text"])
                                      for m in messages if m["text"].strip()], extra


def _probe(url, label, slow, emit, started, lock):
    """The first word is late: any answer from the provider's server means the network is fine."""
    import httpx2
    try:  # no key goes along; even a 404 is an answer
        httpx2.get(url, timeout=SLOW_PING)
        ev = {"t": "wait", "why": "model", "v": f"{slow}; your network is fine"}
    except httpx2.TimeoutException:
        ev = {"t": "wait", "why": "network", "v": f"Slow network: {label} took over {SLOW_PING:g} s to answer a ping"}
    except httpx2.TransportError:
        ev = {"t": "wait", "why": "offline", "v": f"Can't reach {label}; still trying"}
    except Exception:  # can't tell; say nothing rather than guess
        return
    with lock:
        if not started.is_set():
            try:
                emit(ev)
            except OSError:  # the popup already went away
                pass


def _once(llm, url, label, slow, msgs, extra, emit):
    """One request on one key: its text pieces, then a ModelError if it was blocked or cut off."""
    finish = None
    started, lock = threading.Event(), threading.Lock()
    timer = threading.Timer(SLOW_FIRST, _probe, (url, label, slow, emit, started, lock))
    timer.daemon = True
    timer.start()
    chunks = llm.stream(msgs, **extra)
    try:
        for c in chunks:
            finish = c.response_metadata.get("normalized_finish_reason") or finish
            if not (text := str(c.text)):
                continue
            if not started.is_set():
                with lock:  # so a late probe can't report a slow start after the model has already started
                    started.set()
                    emit({"t": "wait", "why": "work"})  # the model is answering; whatever held it up is over
            yield text
    finally:
        timer.cancel()
        with lock:
            started.set()  # turn over (or failed): a probe still in flight stays quiet
        chunks.close()  # hangs up if the reply isn't finished
    if finish in ("refusal", "content_filter"):
        raise ModelError("blocked", "the model declined this one")
    if finish == "length":
        raise ModelError("cutoff", "the reply was cut off at the model's length limit")
    if finish == "context_exceeded":
        raise ModelError("api", "this chat is too long for the model; start a new one")


def _said(e, ks):
    """The provider's own words about an error, without any key."""
    src = e.__cause__ if getattr(e.__cause__, "message", None) else e  # Google's wrapper buries them in a dump
    body = getattr(src, "body", None)
    if isinstance(body, dict):
        inner = body.get("error")
        body = (inner if isinstance(inner, dict) else body).get("message")
    text = body if isinstance(body, str) and body else str(getattr(src, "message", None) or src)
    for k in filter(None, ks):
        text = text.replace(k, "(key)")
    return " ".join(KEYISH.sub("(key)", text).split())[:300]


def _explain(e, provider, model, ks, url):
    """Any adapter's exception as (ModelError, worth another try). Never lets a key into the text."""
    import httpx2
    from langchain_core import exceptions as lc
    label, said = _label(provider), _said(e, ks)
    code = next((c for x in (e, e.__cause__) for a in ("status_code", "code")
                 if isinstance(c := getattr(x, a, None), int)), None)
    kind = str(getattr(e, "type", "") or "")  # an error inside a stream comes with status 200 and only this
    low = f"{said} {kind} {getattr(e, 'code', '')}".lower()
    if (isinstance(e, lc.ModelRateLimitError) or code in (402, 429) or "rate_limit" in low
            or "insufficient_quota" in low or "credit balance" in low):
        return ModelError("quota", f"{label} says this key is out of quota or credit", busy=True), False
    if (isinstance(e, (lc.ModelAuthenticationError, lc.ModelPermissionDeniedError)) or code in (401, 403)
            or "api key not valid" in low or "api key expired" in low or "authentication_error" in low):
        return ModelError("key", f"{label} refused the API key; check it in Mus settings"), False
    if isinstance(e, lc.IncompleteStreamError):
        return ModelError("network", f"{label} hung up before the reply was finished"), False
    if isinstance(e, (lc.ModelTimeoutError, httpx2.ReadTimeout)) or isinstance(e.__cause__, httpx2.ReadTimeout):
        return ModelError("network", f"{label} stopped answering", busy=True), False
    if isinstance(e, (lc.ModelConnectionError, httpx2.TransportError)):
        hint = f"is it running at {url}?" if config.is_local(url) else "check the connection"
        return ModelError("network", f"can't reach {label}; {hint}"), False
    if isinstance(e, lc.ModelNotFoundError) or code == 404:
        return ModelError("api", f"{label} has no model called {model}; pick another in Mus settings"), False
    if isinstance(e, lc.ContextOverflowError):
        return ModelError("api", f"this chat is too long for {model}; start a new one"), False
    if isinstance(e, lc.ModelAPIError) or (code or 0) >= 500 or "overloaded" in low:
        return ModelError("api", f"{label} is overloaded or down ({code if code and code != 200 else 'busy'}); "
                                 "try again in a minute", busy=True), True
    return ModelError("api", f"{label} error{f' {code}' if code else ''}: {said or type(e).__name__}"), False


def _details(e):
    """What a 429 says about when to come back, in the shape quota.exhausted reads."""
    src = e.__cause__ or e
    if details := getattr(src, "details", None):  # Google's QuotaFailure
        return details
    try:
        return {"retryDelay": f"{int(float(src.response.headers['retry-after'])) + 1}s"}
    except (AttributeError, KeyError, ValueError, OverflowError):
        return None


def stream(tier, system, messages, emit):
    """_stream(), with the fast model standing in for a strong one that is overloaded, silent or out of quota."""
    cfg = config.load()
    strong = cfg["strong"]
    if tier != "strong" or strong == cfg["fast"]:
        yield from _stream(tier, system, messages, emit)
        return
    if time.time() >= _resting.get(strong, 0):
        sent = False
        try:
            for text in _stream(tier, system, messages, emit):
                sent = True
                yield text
            return
        except ModelError as e:
            if sent or not e.busy:
                raise
            said = str(e)
        _resting[strong] = time.time() + REST
        emit({"t": "wait", "why": "model", "v": f"{said.partition(';')[0]}; going on with the fast model"})
    yield from _stream("fast", system, messages, emit)


def _stream(tier, system, messages, emit):
    """Yield text pieces from the model for tier "fast" or "strong".

    messages is [{"role": "user" or "assistant", "text": str}]. Sends `wait` events through emit(event) for a slow
    start, a key swap, and `work` on the first piece. Raises ModelError. Closing the generator drops the request."""
    global _last_call
    name, quick = config.load()[tier], tier == "fast"
    p, provider, model, ks = _model(name)
    label = _label(provider)
    slow = f"{label} is slow to start" if quick else f"{model} is thinking"
    msgs, extra = _messages(p["kind"], quick, system, messages)
    tried, waits = 0, list(RETRY_WAITS)
    while True:
        key = quota.take(ks, model=name)
        sent = False
        try:
            for text in _once(_client(p, model, key, quick), p["base_url"], label, slow, msgs, extra, emit):
                sent = True
                yield text
            _last_call = time.time()
            return
        except ModelError:
            raise
        except Exception as e:
            err, transient = _explain(e, provider, model, ks, p["base_url"])
            details = _details(e)
        # raised out here, so the adapter's exception (which may quote the request) isn't chained to it
        if err.why == "quota":
            quota.exhausted(key, details, model=name)
            tried += 1
            if not sent and tried < len(ks):
                emit({"t": "wait", "why": "quota", "v": "That key ran out of quota; trying the next one"})
                continue
            if tried >= len(ks) > 1:
                err = ModelError("quota", f"every {label} key is out of quota ({len(ks)} tried); try later", busy=True)
        elif transient and waits and not sent:
            emit({"t": "wait", "why": "model", "v": f"{label} is overloaded; trying again"})
            time.sleep(waits.pop(0))
            continue
        raise err


def _look(llm, kind, model):
    """A free metadata call: about one model, or the list of them."""
    api = getattr(llm, {"gemini": "client", "anthropic": "_client", "openai": "root_client"}[kind]).models
    if not model:
        return next(iter(api.list()), None)
    return api.get(model=model) if kind == "gemini" else api.retrieve(model)


def warm():
    """Open the fast model's connection while the user types. Best effort, never raises."""
    global _last_call
    if time.time() - _last_call < IDLE:
        return
    _last_call = time.time()
    try:
        name = config.load()["fast"]
        p, _, model, ks = _model(name)
        _look(_client(p, model, quota.take(ks, record=False, model=name), True), p["kind"], model)
    except Exception:  # the real request reports real errors
        pass


def test(provider, model):
    """One tiny request to check a provider's key and model. Raises ModelError.

    With several keys each one is tried, since a dead one would only show up later. Without a model it asks for the
    provider's list of models, which proves the address and, at most providers, the key."""
    p, _, _, ks = _model(f"{provider}:{model}")
    msgs, extra = _messages(p["kind"], False, "Reply with OK.", [{"role": "user", "text": "OK?"}])
    for i, key in enumerate(ks, 1):
        err = None
        try:
            llm = _client(p, model or "none", key, True)
            if model:
                for _ in _once(llm, p["base_url"], provider, "", msgs, extra, lambda ev: None):
                    break
            else:
                _look(llm, p["kind"], "")
        except ModelError as e:
            err = e
        except Exception as e:
            err = _explain(e, provider, model, ks, p["base_url"])[0]
        if err:
            raise ModelError(err.why, f"key {i} of {len(ks)}: {err}" if len(ks) > 1 else str(err))
