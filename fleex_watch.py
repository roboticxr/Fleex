"""fleex_watch 1.3.2: a second window that shows what each model is doing, live.

Inside Fleex (fleex_core loads it): every call to Ollama (chat, generate, embed - from Fleex itself and from LangChain) is
written to model_activity.log next to server.py:
  - which model and its job (brain, planner, coder, reviewer, research, vision, memory) and what Fleex is doing with it
    ("writing a file", "repairing after a check");
  - what it was asked (the newest message, shortened in the middle) - the WHOLE request and answer of every call are
    kept in the model_calls folder, one text file per call, named in the window;
  - its thinking and its answer AS THEY ARE WRITTEN, also for calls where Fleex waits for the whole answer (the coder):
    those are streamed too and put back together, so Fleex gets exactly the same answer;
  - while a model is silent (loading, reading a long prompt, thinking) a line every WATCH_TICK seconds says so and for
    how long;
  - the tools it calls, and at the end the time, tokens, speed and model-loading time;
  - Fleex's own status lines ("Coder is repairing catalog.html: ...").
The window itself also asks Ollama every few seconds which models are loaded and how much of each is on the graphics
card (a model partly on the CPU is much slower), and shows every change.
If anything here fails, the model call goes on as normal.

As a program (the window):  python fleex_watch.py          live view (opens by itself when Fleex starts, on Windows)
                            python fleex_watch.py --all    replay the whole log, then follow it
                            python fleex_watch.py --once   print the log and exit
The log and the model_calls folder stay on this PC. They hold what you and the models wrote, like agent.log. The log is
capped at WATCH_MAX_MB (the older part goes to model_activity.log.1); model_calls keeps the newest WATCH_KEEP_CALLS
files (0 = keep all). Set WATCH_ON = False to switch it all off, WATCH_WINDOW = False to stop the window opening by
itself, WATCH_LIVE = False to leave whole-answer calls as they were (then their text shows only at the end)."""
import itertools
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

WATCH_ON = True            # record what the models do
WATCH_WINDOW = True        # open the window by itself when Fleex starts (Windows)
WATCH_LIVE = True          # stream whole-answer calls too (same answer for Fleex), so their text shows as it is written
WATCH_MAX_MB = 20          # the log is rotated at this size
WATCH_ASK_CHARS = 1200     # how much of the newest message is shown in the window for each call
WATCH_TICK = 15            # seconds between "still working" lines while a model is silent
WATCH_KEEP_CALLS = 300     # whole request + answer files kept in model_calls (0 = keep all)
WATCH_KEEP_DAYS = 14       # model_calls files older than this are deleted (0 = no age limit)
WATCH_REDACT = True        # hide things that look like secrets (bot tokens, API keys, passwords) in the log and model_calls
WATCH_RAW = False          # 2026-11-12, to find why chat steps re-read the whole prompt: also keep the exact request of every
                           # chat call that offers tools, as model_calls/<same name>.request.json (off since 2026-11-13: speed fixed)

# FLEEX_LOG_PRIVACY_V1: what looks like a secret is replaced by [hidden ...] before anything is written to disk
_SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[hidden private key]"),
    (re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,40}\b"), "[hidden Telegram bot token]"),
    (re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}\b"), "[hidden payment key]"),
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b"), "[hidden API key]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}\b"), "[hidden GitHub token]"),
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"), "[hidden Hugging Face token]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[hidden AWS key]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "[hidden Google key]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "[hidden Slack token]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[hidden login token]"),
    # FLEEX_LOG_REDACT_V2 (2026-11-17): a private key whose END line was cut off, Bearer tokens, passwords inside URLs,
    # bot<digits>:<token> in a Telegram API address (C9/C31/C32)
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[A-Za-z0-9+/=\s]{20,}"), "[hidden private key]"),
    (re.compile(r"\bbot\d{6,}:[A-Za-z0-9_-]{30,}"), "bot[hidden Telegram bot token]"),
    (re.compile(r"(?i)\bBearer\s+(?=\S*\d|\S{20})[A-Za-z0-9._~+/=-]{8,}"), "Bearer [hidden]"),
    (re.compile(r"(?i)(\bAuthorization\s*[:=]\s*\\?[\"']?(?:Basic|Token)\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[hidden]"),
    (re.compile(r"""(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@"'\\]+:)([^\s@/"'\\]+)(@)"""), r"\1[hidden]\3"),
    # name = "value" style settings: the name stays (the model's work still makes sense), the value goes
    # (\\? : the quotes may be escaped when the text is JSON inside a string)
    (re.compile(r"""(?i)(["']?\b(?:[a-z_]*(?:api[_-]?key|secret|password|passwd|bot[_-]?token|access[_-]?token|auth[_-]?token|"""
                r"""private[_-]?key|client[_-]?secret))\b\\?["']?\s*[:=]\s*\\?["'])([^"'\s\\]{8,})(\\?["'])"""), r"\1[hidden]\3"),
]
# FLEEX_LOG_REDACT_V2: NAME=value and NAME: value without quotes (.env, headers, yaml). The value is hidden when it holds a digit or
# the name is written in capitals (API_KEY=...); `key` counts only in api_key, secretKey, STRIPE_KEY (not keyboard): `token = getToken()` and `password_field` in HTML stay readable.
_NAME_VALUE = re.compile(r"""(?i)(\b[\w.-]*(?:[_.-]key|(?-i:[a-z0-9]Key|[A-Z0-9]KEY)|token|secret|passw(?:or)?d|pwd)[\w.-]*["']?\s*[:=]\s*\\?["']?)([^\s"',;<>(){}\[\]\\`$%#@]{8,})""")


def _hide_value(m):
    name = re.match(r"[\w.-]+", m.group(1)).group()
    if re.search(r"\d", m.group(2)) or name.isupper():
        return m.group(1) + "[hidden]"
    return m.group(0)


def redact(text, force=False, names=True) -> str:
    """The text with anything that looks like a secret replaced (the model call itself is not changed).
    force=True: also when WATCH_REDACT is off (the same patterns hide secrets in the text sent to a model).
    names=False: only the token shapes, not NAME=value (a .env.example holds placeholders on purpose)."""
    text = str(text or "")
    if not (WATCH_REDACT or force) or not text:
        return text
    for pat, rep in _SECRET_PATTERNS:
        text = pat.sub(rep, text)
    return _NAME_VALUE.sub(_hide_value, text) if names else text
HERE = Path(__file__).resolve().parent
LOG = HERE / "model_activity.log"
CALLS = HERE / "model_calls"
ALIVE = HERE / "model_watch.alive"
S = None
_LOCK = threading.Lock()
_IDS = itertools.count(1)
_RUN = time.strftime("%Y%m%d-%H%M%S")
_ACTIVE = {}               # call id -> {"role", "model", "start", "last", "chunks", "kind", "tick", "file", "text", "think"}
OUR_FILES = {"server.py", "qwen_agent.py", "fleex_core.py", "fleex_task.py", "fleex_site.py", "fleex_legal.py"}
JOBS = {"stream_with_nudges": "chatting with you", "_wrap_stream": "chatting with you", "_build_write": "writing a file",
        "_build_call": "building a project", "plan": "planning a job", "_model_call": "planning a job",
        "second_look": "second look at a change", "_ask_specialist": "coding task", "_review_call": "reviewing a file",
        "write_one": "writing a file", "repair": "repairing after a check", "repair_files": "repairing after a check",
        "fix_code": "fixing code", "ask_coder": "answering a coding question", "_free_model": "unloading a model",
        "unload_models": "unloading models", "embed_texts": "memory / search", "remember": "memory",
        "build_project": "building a project", "verify_site": "checking a website", "preview_page_ready": "looking at a page",
        "review_file": "reviewing a file", "review_project": "reviewing a project", "deep_research": "research",
        "describe_image": "looking at a picture", "warm_up": "loading at start-up"}
GENERIC = {"_build_call", "_model_call", "_ask_specialist", "call", "run", "checked", "tracked", "wrapper", "<lambda>"}


# ----------------------------------------------------------------------------------------------------------------
# 1. recording (inside Fleex)
# ----------------------------------------------------------------------------------------------------------------
def _rotate():
    try:
        if not LOG.exists() or LOG.stat().st_size <= WATCH_MAX_MB * 1_000_000:
            return
        try:
            os.replace(LOG, LOG.with_name(LOG.name + ".1"))
        except OSError:            # Windows: the window has the log open, so copy it aside and empty it instead
            shutil.copyfile(LOG, LOG.with_name(LOG.name + ".1"))
            open(LOG, "w", encoding="utf-8").close()
    except OSError:
        pass


def _hide(v):
    """1.4.3: secrets are hidden in each text BEFORE it becomes JSON (the escaped quotes hid name = "value" from the patterns)."""
    if isinstance(v, str):
        return redact(v)
    if isinstance(v, dict):
        return {k: _hide(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_hide(x) for x in v]
    return v


def log_line(ev: dict) -> str:
    return redact(json.dumps(_hide(ev), ensure_ascii=False, default=str)) + "\n"


def _write(ev: dict):
    if not WATCH_ON:
        return
    try:
        ev["t"] = round(time.time(), 2)
        line = log_line(ev)
        with _LOCK:
            _rotate()
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _get(obj, name, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _set(obj, name, value):
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


def _caller() -> str:
    """The most telling Fleex function up the stack ('write_one' rather than the '_build_call' it uses)."""
    names = []
    try:
        f = sys._getframe(2)
        for _ in range(60):
            if f is None:
                break
            if os.path.basename(f.f_code.co_filename) in OUR_FILES or os.path.basename(os.path.dirname(f.f_code.co_filename)) == "parts":
                names.append(f.f_code.co_name)
            f = f.f_back
    except Exception:
        pass
    for n in names:
        if n in JOBS and n not in GENERIC:
            return n
    return next((n for n in names if n in JOBS), names[0] if names else "")


def role_of(model: str, text: str = "") -> str:
    m = str(model or "")
    low = m.lower()
    try:
        if "You plan jobs for Fleex" in text:      # first: the chat model can be the planner too (better9b)
            return "planner"
        if S is not None and m == S.qa.MODEL_NAME:
            return "brain"
        if S is not None and m == getattr(S, "CODER_MODEL", None) or "coder" in low:
            return "coder"
        if S is not None and m == getattr(S, "EMBED_MODEL", None) or "embed" in low or "bge" in low:
            return "memory"
        if S is not None and m == getattr(S, "RESEARCH_MODEL", None):
            return "research"
        if S is not None and m == getattr(S, "SECOND_LOOK_MODEL", None) or "gpt-oss" in low:
            return "reviewer"
        if any(v in low for v in ("vl", "vision", "llava", "moondream", "minicpm-v", "gemma3")):
            return "vision"
    except Exception:
        pass
    return "helper"


def _text_of(msg) -> tuple:
    role = str(_get(msg, "role", "") or "")
    content = _get(msg, "content", "")
    if isinstance(content, list):
        content = " ".join(str(_get(c, "text", "")) for c in content)
    out = str(content or "")
    calls = _get(msg, "tool_calls", None) or []
    if calls:
        out += "".join(f"\n[calls {_get(_get(c, 'function', {}), 'name', '?')}({_get(_get(c, 'function', {}), 'arguments', '')})]" for c in calls)
    return role, out


def _short(text: str, n: int = WATCH_ASK_CHARS) -> str:
    text = redact(str(text or "").strip())      # FLEEX_LOG_REDACT_V2 (C32): hide first, then cut (the cut used to remove a key's END line)
    if len(text) <= n:
        return text
    head = n // 3
    return text[:head] + f"\n   [... {len(text) - n:,} characters not shown: the whole text is in the call's file ...]\n" + text[-(n - head):]


def _prune_calls():
    """Keep the newest WATCH_KEEP_CALLS files, and none older than WATCH_KEEP_DAYS."""
    try:
        files = sorted(CALLS.glob("*.txt"))
        drop = files[:max(0, len(files) - WATCH_KEEP_CALLS)] if WATCH_KEEP_CALLS else []
        if WATCH_KEEP_DAYS:
            limit = time.time() - WATCH_KEEP_DAYS * 86400
            drop += [f for f in files if f not in drop and f.stat().st_mtime < limit]
        kept = {f.name[:-4] for f in files if f not in drop}
        drop += [f for f in CALLS.glob("*.request.json") if f.name[:-len(".request.json")] not in kept]   # WATCH_RAW files go with their call
        for old in drop:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _call_file(cid: int, role: str, model: str, job: str, messages, prompt: str, tools, options) -> str:
    """The whole request, in model_calls/<start>_<n>_<role>.txt; the answer is added when it ends. Returns its name."""
    try:
        CALLS.mkdir(exist_ok=True)
        name = f"{_RUN}_{cid:05d}_{role}.txt"
        parts = [f"Model: {model}\nRole: {role}\nJob: {job}\nStarted: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                 f"Options: {json.dumps(options or {}, default=str)}\n"]
        if tools:
            parts.append("Tools offered: " + ", ".join(str(_get(_get(t, "function", t), "name", getattr(t, "__name__", "?"))) for t in tools) + "\n")
        if messages:
            for i, m in enumerate(messages, 1):
                r, txt = _text_of(m)
                parts.append(f"\n===== message {i}: {r} ({len(txt):,} chars) =====\n{txt}\n")
        else:
            parts.append(f"\n===== prompt ({len(prompt):,} chars) =====\n{prompt}\n")
        (CALLS / name).write_text(redact("".join(parts)), "utf-8")
        _prune_calls()
        return name
    except Exception:
        return ""


def _plain(v):
    """A request value as plain JSON data (ollama Message/Tool objects, pydantic models, dicts, lists)."""
    if hasattr(v, "model_dump"):
        try:
            v = v.model_dump(exclude_none=True)
        except Exception:
            v = str(v)
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v if isinstance(v, (str, int, float, bool)) or v is None else str(v)


def _raw_file(fname: str, kwargs: dict):
    """WATCH_RAW: the exact request (every argument but the client itself), next to the call's text file, so two
    consecutive steps can be compared character by character."""
    try:
        if fname:
            data = {k: _plain(v) for k, v in kwargs.items()}
            (CALLS / (fname[:-4] + ".request.json")).write_text(redact(json.dumps(data, ensure_ascii=False, indent=1)), "utf-8")
    except Exception:
        pass


def _start(kind: str, model: str, messages=None, prompt: str = "", options=None, tools=None, count=None) -> int:
    cid = next(_IDS)
    try:
        last_role, last = ("", "")
        total = 0
        if messages:
            for m in messages:
                total += len(_text_of(m)[1])
            last_role, last = _text_of(messages[-1])
        elif prompt:
            last_role, last, total = "prompt", prompt, len(prompt)
        first = _text_of(messages[0])[1] if messages else prompt
        func = _caller()
        role = role_of(model, first[:400] + last[-2000:])
        job = JOBS.get(func, func)
        fname = _call_file(cid, role, model, job, messages, prompt, tools, options) if kind != "embed" else ""
        now = time.time()
        _ACTIVE[cid] = {"role": role, "model": model, "start": now, "last": now, "chunks": 0, "kind": None, "tick": now,
                        "file": fname, "text": [], "think": [], "tools": [], "embed": kind == "embed"}
        _write({"ev": "start", "id": cid, "kind": kind, "model": model, "role": role, "job": job, "msgs": len(messages or []),
                "chars": total, "tools": len(tools or []), "ctx": _get(options or {}, "num_ctx"), "last_role": last_role,
                "ask": _short(last), "count": count, "file": fname})
    except Exception:
        pass
    return cid


def _end(cid: int, started: float, resp=None, error=None):
    a = _ACTIVE.pop(cid, None) or {}
    try:
        ev = {"ev": "end", "id": cid, "secs": round(time.time() - started, 1)}
        if resp is not None:
            ev["tokens"] = _get(resp, "eval_count")
            ev["prompt_tokens"] = _get(resp, "prompt_eval_count")
            dur = _get(resp, "eval_duration")
            if ev["tokens"] and dur:
                ev["tps"] = round(ev["tokens"] / (dur / 1e9), 1)
            pdur = _get(resp, "prompt_eval_duration")
            if pdur:
                ev["prompt_secs"] = round(pdur / 1e9, 1)
            load = _get(resp, "load_duration")
            if load:
                ev["load_secs"] = round(load / 1e9, 1)
        if error is not None:
            ev["error"] = str(error)[:500]
        _write(ev)
        if a.get("file"):
            with open(CALLS / a["file"], "a", encoding="utf-8") as f:
                if a.get("think"):
                    f.write(redact("\n===== thinking =====\n" + "".join(a["think"]) + "\n"))
                f.write(redact("\n===== answer =====\n" + "".join(a.get("text", [])) + "\n"))
                for tc in a.get("tools", []):
                    f.write(redact(f"[calls {tc}]\n"))
                f.write(f"\n===== end: {json.dumps({k: v for k, v in ev.items() if k not in ('ev', 'id')}, default=str)} =====\n")
    except Exception:
        pass


def _hide_args(v):
    """Tool arguments with every text hidden, and the whole value hidden when its name says secret/token/password/key."""
    if isinstance(v, dict):
        return {k: ("[hidden]" if isinstance(x, str) and len(x) >= 8 and re.search(r"(?i)key|token|secret|passw|pwd", str(k)) else _hide_args(x))
                for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_hide_args(x) for x in v]
    return redact(v) if isinstance(v, str) else v


def _tools(cid, msg):
    for tc in _get(msg, "tool_calls", None) or []:
        fn = _get(tc, "function", {})
        args = _get(fn, "arguments", {})
        try:
            args = json.dumps(_hide_args(args), ensure_ascii=False)[:400]      # FLEEX_LOG_REDACT_V2 (C31): hide the values, then dump
        except Exception:
            args = redact(args)[:400]
        name = _get(fn, "name", "?")
        a = _ACTIVE.get(cid)
        if a is not None:
            a["tools"].append(f"{name}({args})")
            a["last"] = time.time()
        _write({"ev": "tool", "id": cid, "name": name, "args": args})


class _Buf:
    """Collects streamed text and writes it in pieces (not one line per token)."""
    def __init__(self, cid):
        self.cid, self.parts, self.kind, self.last, self.tail = cid, [], None, time.time(), ""

    def add(self, kind, text):
        if not text:
            return
        a = _ACTIVE.get(self.cid)
        if a is not None:
            a["chunks"] += 1
            a["last"] = time.time()
            a["kind"] = kind
            (a["think"] if kind == "think" else a["text"]).append(text)
        if kind != self.kind:
            self.flush(True)
            self.kind = kind
        self.parts.append(text)
        if sum(len(p) for p in self.parts) > 120 or "\n" in text or time.time() - self.last > 0.4:
            self.flush()

    def flush(self, final=False):
        # FLEEX_LOG_REDACT_V2 (C9): a secret may be split across streamed pieces, so the pieces are joined first and the last
        # unfinished word (or an unfinished private key) is kept back until the next piece; the end of a stream (final) writes all
        text = self.tail + "".join(self.parts)
        self.parts, self.tail = [], ""
        if text and not final:
            keep = len(re.search(r"(?:\S+[ \t]+){0,3}\S*\Z", text).group())    # the last few words: "Bearer <token>", "password = <value>"
            begin = text.rfind("-----BEGIN")
            if begin >= 0 and "-----END" not in text[begin:]:
                keep = max(keep, len(text) - begin)
            keep = min(keep, 4000)
            if keep:
                text, self.tail = text[:len(text) - keep], text[len(text) - keep:]
        if text:
            _write({"ev": "tok", "id": self.cid, "k": self.kind, "s": text})
        self.last = time.time()


def _feed(buf, cid, chunk):
    try:
        msg = _get(chunk, "message")
        buf.add("think", (_get(msg, "thinking", "") if msg is not None else _get(chunk, "thinking", "")) or "")
        buf.add("text", (_get(msg, "content", "") if msg is not None else "") or _get(chunk, "response", "") or "")
        if msg is not None and _get(msg, "tool_calls"):
            buf.flush(True)
            _tools(cid, msg)
    except Exception:
        pass


def _stream(cid, started, it):
    buf, last = _Buf(cid), None
    try:
        for chunk in it:
            _feed(buf, cid, chunk)
            last = chunk
            yield chunk
    except BaseException as exc:
        buf.flush(True)
        _end(cid, started, last, error=None if isinstance(exc, GeneratorExit) else repr(exc))
        raise
    buf.flush(True)
    _end(cid, started, last)


def _whole(cid, started, it, kind):
    """A whole-answer call, streamed so the window sees the text as it is written, then put back together into the very
    same answer Ollama gives without streaming (all the text, the thinking, the tool calls, and the final timings)."""
    buf, last, text, think, calls = _Buf(cid), None, [], [], []
    try:
        for chunk in it:
            _feed(buf, cid, chunk)
            last = chunk
            msg = _get(chunk, "message") if kind == "chat" else None
            src = msg if kind == "chat" else chunk
            text.append((_get(src, "content", "") if kind == "chat" else _get(src, "response", "")) or "")
            think.append(_get(src, "thinking", "") or "")
            if kind == "chat":
                calls += list(_get(msg, "tool_calls", None) or [])
    except BaseException as exc:
        buf.flush(True)
        _end(cid, started, last, error=repr(exc))
        raise
    buf.flush(True)
    if last is not None:
        if kind == "chat":
            msg = _get(last, "message")
            if msg is not None:
                _set(msg, "content", "".join(text))
                _set(msg, "thinking", "".join(think) or None)
                _set(msg, "tool_calls", calls or None)
        else:
            _set(last, "response", "".join(text))
            _set(last, "thinking", "".join(think) or None)
    _end(cid, started, last)
    return last


def wrap(method, kind):
    def call(self, *args, **kwargs):
        if not WATCH_ON:
            return method(self, *args, **kwargs)
        model = kwargs.get("model", args[0] if args else "")
        started = time.time()
        if kind == "chat":
            messages = kwargs.get("messages", args[1] if len(args) > 1 else None) or []
            cid = _start("chat", model, messages=messages, options=kwargs.get("options"), tools=kwargs.get("tools"))
            if WATCH_RAW and kwargs.get("tools"):
                _raw_file((_ACTIVE.get(cid) or {}).get("file", ""), kwargs)
        elif kind == "generate":
            prompt = kwargs.get("prompt", args[1] if len(args) > 1 else "") or ""
            if not prompt and kwargs.get("keep_alive") in (0, "0", "0s"):
                _write({"ev": "say", "text": f"unloading {model} from memory"})
                return method(self, *args, **kwargs)
            cid = _start("generate", model, prompt=str(prompt), options=kwargs.get("options"))
        else:
            inp = kwargs.get("input", args[1] if len(args) > 1 else "")
            n = len(inp) if isinstance(inp, (list, tuple)) else 1
            cid = _start("embed", model, prompt=(inp[0] if isinstance(inp, (list, tuple)) and inp else str(inp))[:200], count=n)
        live = WATCH_LIVE and kind in ("chat", "generate") and not kwargs.get("stream")
        try:
            resp = method(self, *args, **({**kwargs, "stream": True} if live else kwargs))
        except BaseException as exc:
            _end(cid, started, error=repr(exc))
            raise
        if live:
            return _whole(cid, started, resp, kind)
        if kwargs.get("stream") and kind in ("chat", "generate"):
            return _stream(cid, started, resp)
        _end(cid, started, resp)
        return resp
    call._fleex_watch = True
    call.__wrapped__ = method
    call.__name__ = getattr(method, "__name__", kind)
    call.__doc__ = getattr(method, "__doc__", None)
    return call


def _ticker():
    """While a model is silent (loading, reading the prompt, thinking without showing it), say so every WATCH_TICK s."""
    while True:
        time.sleep(1)
        try:
            now = time.time()
            for cid, a in list(_ACTIVE.items()):
                if a.get("embed") or now - a["last"] < WATCH_TICK or now - a["tick"] < WATCH_TICK:
                    continue
                if now - a["last"] > 3 * 3600:          # a call nobody reads any more: stop reporting it
                    _ACTIVE.pop(cid, None)
                    continue
                a["tick"] = now
                phase = ("no output yet: loading the model and reading the prompt" if not a["chunks"] else
                         "thinking (not shown yet)" if a["kind"] == "think" else "no new text")
                _write({"ev": "wait", "id": cid, "secs": round(now - a["start"]), "quiet": round(now - a["last"]),
                        "chunks": a["chunks"], "phase": phase})
        except Exception:
            pass


def hook_ollama() -> str:
    """Hooks every Ollama call; returns '' when it worked, else why not."""
    import ollama
    cls = getattr(ollama, "Client", None)
    if cls is None:
        return "this ollama package has no Client"
    done = []
    for name, kind in (("chat", "chat"), ("generate", "generate"), ("embed", "embed")):
        m = getattr(cls, name, None)
        if m is not None and not getattr(m, "_fleex_watch", False):
            setattr(cls, name, wrap(m, kind))
        if getattr(getattr(cls, name, None), "_fleex_watch", False):
            done.append(name)
    for name in ("chat", "generate", "embed"):       # ollama.chat & co. are methods of a default Client made at import
        bound = getattr(ollama, name, None)
        inst = getattr(bound, "__self__", None)
        if inst is not None and isinstance(inst, cls):
            setattr(ollama, name, getattr(inst, name))
    return "" if "chat" in done else "could not hook Client.chat"


def window_open() -> bool:
    try:
        return time.time() - ALIVE.stat().st_mtime < 8
    except OSError:
        return False


def open_window() -> bool:
    """Opens the window (Windows only), unless one is already open."""
    if os.name != "nt" or window_open():
        return False
    import subprocess
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and (exe.parent / "python.exe").exists():
        exe = exe.parent / "python.exe"
    try:
        subprocess.Popen([str(exe), str(HERE / "fleex_watch.py")], cwd=str(HERE), creationflags=subprocess.CREATE_NEW_CONSOLE,
                         close_fds=True)
        return True
    except Exception:
        return False


_TICKER = []


def install(server):
    global S
    S = server
    if not WATCH_ON:
        return False
    try:
        why = hook_ollama()
    except Exception as exc:
        why = repr(exc)
    try:
        import importlib.metadata as md
        ver = md.version("ollama")
    except Exception:
        ver = "?"
    _write({"ev": "say", "text": ("Fleex started. Recording every model call (ollama package " + ver + ": chat, generate, embed"
                                  + ("; whole answers streamed live" if WATCH_LIVE else "") + ")") if not why else
                                 f"Fleex started, but model calls are NOT recorded: {why}"})
    if not _TICKER:
        th = threading.Thread(target=_ticker, daemon=True, name="fleex-watch-ticker")
        th.start()
        _TICKER.append(th)
    if WATCH_WINDOW:
        open_window()
    return not why


# ----------------------------------------------------------------------------------------------------------------
# 2. the window
# ----------------------------------------------------------------------------------------------------------------
COLOURS = {"brain": "96", "coder": "92", "planner": "95", "reviewer": "93", "research": "94", "vision": "97", "memory": "90",
           "helper": "37"}
DIM, RESET, BOLD = "\033[2m", "\033[0m", "\033[1m"


def dur(secs) -> str:
    s = int(round(float(secs or 0)))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60} s"
    return f"{s // 3600} h {s % 3600 // 60} min"


def _gb(n) -> str:
    return f"{(n or 0) / 1e9:.1f} GB"


class View:
    def __init__(self, out=sys.stdout, colour=True):
        self.out, self.colour, self.calls, self.cur, self.col, self.ps = out, colour, {}, None, 0, {}

    def gpu_note(self, model) -> str:
        m = self.ps.get(model)
        if not m or not m.get("size"):
            return ""
        share = (m.get("size_vram") or 0) / m["size"]
        return "" if share > 0.99 else f" · {round((1 - share) * 100)}% of it runs on the CPU (slow)"

    def c(self, code, text):
        return f"\033[{code}m{text}{RESET}" if self.colour else text

    def w(self, text):
        self.out.write(text)
        self.col = 0 if text.endswith("\n") else self.col + len(text)

    def nl(self):
        if self.col:
            self.w("\n")

    def label(self, cid):
        role = self.calls.get(cid, {}).get("role", "?")
        return self.c(COLOURS.get(role, "37") + ";1", f"[{role.upper()}]")

    def show(self, ev):
        kind = ev.get("ev")
        ts = time.strftime("%H:%M:%S", time.localtime(ev.get("t", time.time())))
        cid = ev.get("id")
        if kind == "say":
            self.nl()
            self.w(self.c("2", f"{ts}  · {ev.get('text', '')}") + "\n")
            self.cur = None
        elif kind == "start":
            self.calls[cid] = ev
            role = ev.get("role", "helper")
            col = COLOURS.get(role, "37")
            self.nl()
            if ev.get("kind") == "embed":
                self.w(self.c(col, f"{ts}  {role.upper():<9} {ev.get('model')}  embedding {ev.get('count') or 1} text(s)") + "\n")
                self.cur = None
                return
            info = f"{ev.get('msgs')} message(s), {ev.get('chars', 0):,} chars" if ev.get("msgs") else f"{ev.get('chars', 0):,} chars"
            if ev.get("ctx"):
                info += f", context {ev['ctx']:,}"
            if ev.get("tools"):
                info += f", {ev['tools']} tools"
            self.w("\n" + self.c(col + ";1", f"{ts}  ▶ {role.upper()}") + self.c(col, f"  {ev.get('model')}") +
                   self.c("2", f"  · {ev.get('job') or ev.get('kind')}  · {info}") + "\n")
            ask = str(ev.get("ask") or "").replace("\r", "")
            if ask:
                who = {"user": "asked", "tool": "tool result", "system": "instructions", "assistant": "its last reply",
                       "prompt": "asked"}.get(ev.get("last_role"), "asked")
                lines = ask.split("\n")
                self.w(self.c("2", f"   {who}: " + lines[0][:300]) + "\n")
                for ln in lines[1:40]:
                    self.w(self.c("2", "      " + ln[:300]) + "\n")
                if len(lines) > 40:
                    self.w(self.c("2", f"      [... {len(lines) - 40} more lines ...]") + "\n")
            if ev.get("file"):
                self.w(self.c("2", "   whole request and answer: " + os.path.join("model_calls", ev["file"])) + "\n")
            self.cur = None
        elif kind == "wait":
            self.nl()
            self.w(self.c("2", f"{ts}  ") + self.label(cid) + self.c("33", f" … still working: {dur(ev.get('secs'))} so far, {ev.get('phase', '')}"
                                            + (f" ({ev['chunks']:,} pieces written)" if ev.get("chunks") else "")
                                            + self.gpu_note(self.calls.get(cid, {}).get("model"))) + "\n")
            self.cur = None
        elif kind == "ps":
            self.nl()
            if ev.get("error"):
                self.w(self.c("91", f"{ts}  OLLAMA   {ev['error']}") + "\n")
            else:
                old, new = self.ps, {m["name"]: m for m in ev.get("models", [])}
                for name, m in new.items():
                    size, vram = m.get("size") or 0, m.get("size_vram") or 0
                    share = vram / size if size else 1
                    where = "all on the graphics card" if share > 0.99 else \
                        f"{round(share * 100)}% on the graphics card, {round((1 - share) * 100)}% on the CPU (slower)"
                    o = old.get(name)
                    if o is None or abs(((o.get("size_vram") or 0) / (o.get("size") or 1)) - share) > 0.02 or o.get("context_length") != m.get("context_length"):
                        until = m.get("expires_at", "")[11:16] if m.get("expires_at") else ""
                        self.w(self.c("36", f"{ts}  OLLAMA   loaded: {name} · {_gb(size)} · {where}"
                                      + (f" · context {m['context_length']:,}" if m.get("context_length") else "")
                                      + (f" · stays loaded until {until}" if until else "")) + "\n")
                for name in old:
                    if name not in new:
                        self.w(self.c("36", f"{ts}  OLLAMA   unloaded: {name}") + "\n")
                if not new and old:
                    self.w(self.c("36", f"{ts}  OLLAMA   no model is loaded now") + "\n")
                self.ps = new
            self.cur = None
        elif kind == "running":
            self.nl()
            if ev.get("said"):
                s = ev["said"]
                self.w(self.c("2", f"{time.strftime('%H:%M:%S', time.localtime(s.get('t', 0)))}  · {s.get('text', '')}  (Fleex's last status)") + "\n")
            if not ev.get("calls"):
                self.cur = None
                return
            self.w(self.c("1", "Already working when this window opened:") + "\n")
            for s in ev.get("calls", []):
                self.calls[s["id"]] = s
                self.w(self.c(COLOURS.get(s.get("role"), "37"), f"   {s.get('role', '?').upper()}  {s.get('model')}  · {s.get('job') or s.get('kind')}"
                              f"  · started {time.strftime('%H:%M:%S', time.localtime(s.get('t', 0)))} ({dur(time.time() - s.get('t', time.time()))} ago)")
                       + "\n")
                if s.get("file"):
                    self.w(self.c("2", "      whole request: " + os.path.join("model_calls", s["file"])) + "\n")
            self.cur = None
        elif kind == "tok":
            if self.cur != cid:
                self.nl()
                self.w(self.label(cid) + " ")
                self.cur = cid
            text = str(ev.get("s", ""))
            if ev.get("k") == "think":
                self.w(self.c("2;3", text))
            else:
                self.w(text)
        elif kind == "tool":
            self.nl()
            self.w(self.label(cid) + self.c("1", f" → calls {ev.get('name')}") + self.c("2", f"({str(ev.get('args', ''))[:300]})") + "\n")
            self.cur = None
        elif kind == "end":
            call = self.calls.pop(cid, {})
            if call.get("kind") == "embed" and not ev.get("error"):
                return
            self.nl()
            role = call.get("role", "?")
            if ev.get("error"):
                self.w(self.c("91", f"{ts}  ✗ {role.upper()} stopped after {dur(ev.get('secs'))}: {ev['error'][:300]}") + "\n")
            else:
                bits = [dur(ev.get("secs"))]
                if ev.get("tokens"):
                    bits.append(f"{ev['tokens']:,} tokens")
                if ev.get("tps"):
                    bits.append(f"{ev['tps']} tok/s")
                if ev.get("prompt_tokens"):
                    bits.append(f"read {ev['prompt_tokens']:,} tokens" + (f" in {dur(ev['prompt_secs'])}" if ev.get("prompt_secs") else ""))
                if ev.get("load_secs") and ev["load_secs"] >= 1:
                    bits.append(f"loading took {ev['load_secs']} s")
                self.w(self.c(COLOURS.get(role, "37"), f"{ts}  ✓ {role.upper()} done") + self.c("2", "  · " + " · ".join(bits)) + "\n")
            self.cur = None
        try:
            self.out.flush()
        except Exception:
            pass


def _heartbeat(stop):
    while not stop.is_set():
        try:
            ALIVE.write_text(str(os.getpid()))
        except OSError:
            pass
        stop.wait(2)


def ollama_url():
    """Ollama's address on this PC, or None when it is set to another computer (then it is not asked)."""
    raw = (os.environ.get("OLLAMA_HOST") or "127.0.0.1:11434").strip()
    if "://" not in raw:
        raw = "http://" + raw
    from urllib.parse import urlparse
    u = urlparse(raw)
    host = u.hostname or "127.0.0.1"
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    if host not in ("127.0.0.1", "localhost", "::1"):
        return None
    return f"http://{'[::1]' if host == '::1' else host}:{u.port or 11434}"


def _ps_poll(events, stop, every=5):
    import urllib.request
    url = ollama_url()
    if url is None:
        return
    last, failed = None, False
    while not stop.is_set():
        try:
            with urllib.request.urlopen(url + "/api/ps", timeout=3) as r:
                models = [{k: m.get(k) for k in ("name", "size", "size_vram", "expires_at", "context_length")}
                          for m in json.loads(r.read().decode("utf-8")).get("models", [])]
            sig = json.dumps([(m["name"], m.get("size_vram"), m.get("context_length")) for m in models])
            if sig != last:
                events.append({"ev": "ps", "models": models, "t": time.time()})
                last = sig
            failed = False
        except Exception:
            if not failed:
                events.append({"ev": "ps", "error": "Ollama is not answering at " + url + " (is it running?)", "t": time.time()})
                failed, last = True, None
        stop.wait(every)


def running_calls(path: Path, tail=4_000_000, said=None) -> list:
    """Calls that started (since Fleex last started) and have not ended yet, from the end of the log. said (a list), when
    given, gets Fleex's last status line."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, path.stat().st_size - tail))
            lines = f.read().split(b"\n")[1:]
    except OSError:
        return []
    open_calls = {}
    for line in lines:
        try:
            ev = json.loads(line.decode("utf-8", errors="replace"))
        except Exception:
            continue
        if ev.get("ev") == "say" and str(ev.get("text", "")).startswith("Fleex started"):
            open_calls = {}
        if ev.get("ev") == "say" and said is not None:
            said[:] = [ev]
        elif ev.get("ev") == "start":
            open_calls[ev.get("id")] = ev
        elif ev.get("ev") == "end":
            open_calls.pop(ev.get("id"), None)
    return [c for c in open_calls.values() if c.get("kind") != "embed"]


def watch(path: Path = LOG, follow=True, from_start=False, out=sys.stdout, colour=True):
    view = View(out, colour)
    stop = threading.Event()
    events = []
    if follow:
        threading.Thread(target=_heartbeat, args=(stop,), daemon=True).start()
        threading.Thread(target=_ps_poll, args=(events, stop), daemon=True).start()
        view.w(view.c("1", "Fleex - what the models are doing") + view.c("2", f"   (log: {path}; close this window any time)") + "\n")
        if not from_start:
            said = []
            busy = running_calls(path, said=said)
            if busy or said:
                view.show({"ev": "running", "calls": busy, "said": said[0] if said else None})
    f, rest = None, b""
    try:
        while True:
            if f is None:
                try:
                    f = open(path, "rb")
                    if not from_start:
                        f.seek(0, 2)
                    from_start = True          # after a rotation the new file is read from its start
                    rest = b""
                except OSError:
                    if not follow:
                        return
                    time.sleep(0.5)
                    continue
            while events:
                view.show(events.pop(0))
            data = f.read(65536)
            if data:
                rest += data
                *lines, rest = rest.split(b"\n")      # a half-written last line waits for the rest
                for line in lines:
                    try:
                        view.show(json.loads(line.decode("utf-8", errors="replace")))
                    except Exception:
                        pass
                continue
            if not follow:
                return
            try:
                if path.stat().st_size < f.tell():     # rotated
                    f.close()
                    f = None
                    continue
            except OSError:
                f.close()
                f = None
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if f is not None:
            f.close()
        if follow:
            try:
                ALIVE.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    if os.name == "nt":
        os.system("")                                   # turns on colours in the Windows console
        try:
            os.system("title Fleex - what the models are doing")
        except Exception:
            pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = set(sys.argv[1:])
    watch(LOG, follow="--once" not in args, from_start=bool(args & {"--all", "--once"}), colour="--plain" not in args)
