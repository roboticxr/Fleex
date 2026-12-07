"""Fleex website verification (loaded by fleex_core.install). Nothing here changes server.py; it replaces the
preview_page tool with one that waits until the page is really ready, adds a verify_site tool, and makes build_project
check its result in a real browser and repair what fails before it reports.

  wait_ready(page)      network quiet, web fonts loaded, pictures done, content present, layout stable (all with time limits)
  inspect_site(folder)  every page, desktop and phone: browser errors, missing files, broken links, sideways scrolling on
                        phones, empty pages, buttons and forms really clicked/filled, requested features looked for
  verify_and_repair()   inspect -> the coder repairs the files the problems point at -> inspect again (at most
                        SITE_REPAIR_ROUNDS repairs) -> PASS / PARTIAL / FAIL from the checks, never from the model's opinion
"""
import collections
import json
import logging
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

SITE_REPAIR_ROUNDS = 2        # repair rounds after the first check (each followed by a new check)
SITE_MAX_PAGES = 8            # pages checked per site
SITE_MAX_CLICKS = 10          # buttons clicked per page
SITE_MAX_FORMS = 3            # forms filled per page
READY_TIMEOUT_MS = 10000      # the most wait_ready waits in all
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}

S = None   # the server module
STOP = {"the", "and", "with", "for", "that", "this", "from", "your", "their", "page", "pages", "section", "sections",
        "every", "each", "have", "show", "shows", "should", "must", "into", "also", "about", "where", "which", "when",
        "user", "users", "site", "website", "make", "made", "able", "can", "will", "like", "they", "them", "more", "than",
        "only", "very", "some", "other", "using", "use", "clear", "good", "nice", "simple", "modern", "working", "works",
        "are", "is", "be", "been", "being", "was", "were", "has", "there", "its", "all", "any", "shown", "showing", "displayed",
        "display", "displays", "listed", "lists", "appear", "appears", "visible", "include", "includes", "included", "contain", "contains"}


# ----------------------------------------------------------------------------------------------------------------
# 1. page readiness
# ----------------------------------------------------------------------------------------------------------------
_JS_FONTS = """() => Promise.race([
  (document.fonts && document.fonts.ready) ? document.fonts.ready.then(() => document.fonts.status || 'loaded') : Promise.resolve('none'),
  new Promise(r => setTimeout(() => r('timeout'), %d))])"""
_JS_IMAGES = """(limit) => new Promise(res => {
  const t0 = Date.now();
  const inView = i => { const r = i.getBoundingClientRect(); return r.bottom > 0 && r.top < innerHeight * 1.5; };
  (function check() {
    const want = [...document.images].filter(i => i.loading !== 'lazy' || inView(i));
    const waiting = want.filter(i => !i.complete).length;
    if (!waiting || Date.now() - t0 > limit) res(waiting); else setTimeout(check, 100);
  })();
})"""
_JS_CONTENT = """(limit) => new Promise(res => {
  const t0 = Date.now();
  (function check() {
    const b = document.body;
    const ok = b && (b.innerText.trim().length > 0 || b.querySelector('img,svg,canvas,video'));
    if (ok || Date.now() - t0 > limit) res(!!ok); else setTimeout(check, 100);
  })();
})"""
_JS_STABLE = """(limit) => new Promise(res => {
  const t0 = Date.now();
  const sig = () => {
    const els = [...document.querySelectorAll('body *')].slice(0, 400);
    let s = document.documentElement.scrollHeight + ':' + els.length;
    for (const e of els.slice(0, 120)) { const r = e.getBoundingClientRect(); s += ':' + Math.round(r.x) + ',' + Math.round(r.y) + ',' + Math.round(r.width) + ',' + Math.round(r.height); }
    return s;
  };
  let last = sig(), same = 0;
  (function check() {
    const now = sig();
    same = now === last ? same + 1 : 0; last = now;
    if (same >= 3) res(true); else if (Date.now() - t0 > limit) res(false); else setTimeout(check, 150);
  })();
})"""


def wait_ready(page, timeout_ms: int = READY_TIMEOUT_MS) -> dict:
    """Wait until the page is really ready to look at: network quiet, web fonts loaded, pictures done (those in or near
    the screen), content present and the layout no longer moving. Every step has its own limit and the whole wait is
    capped, so a page that never settles still gets checked (the result says what did not settle)."""
    t0 = time.monotonic()
    left = lambda: max(int(timeout_ms - (time.monotonic() - t0) * 1000), 0)
    notes = []
    try:
        page.wait_for_load_state("load", timeout=max(left(), 1))
    except Exception:
        notes.append("the page did not finish loading")
    try:
        page.wait_for_load_state("networkidle", timeout=min(4000, max(left(), 1)))
    except Exception:
        notes.append("the network was still busy")
    try:
        fonts = page.evaluate(_JS_FONTS % min(3000, max(left(), 1)))
        if fonts == "timeout":
            notes.append("web fonts were still loading")
    except Exception:
        pass
    try:
        pending = page.evaluate(_JS_IMAGES, min(3000, max(left(), 1)))
        if pending:
            notes.append(f"{pending} picture(s) were still loading")
    except Exception:
        pass
    try:
        if not page.evaluate(_JS_CONTENT, min(3000, max(left(), 1))):
            notes.append("the page showed no content")
    except Exception:
        pass
    try:
        if not page.evaluate(_JS_STABLE, min(4000, max(left(), 1))):
            notes.append("the layout kept moving")
    except Exception:
        pass
    return {"ms": int((time.monotonic() - t0) * 1000), "notes": notes}


# ----------------------------------------------------------------------------------------------------------------
# 2. the site check
# ----------------------------------------------------------------------------------------------------------------
_JS_FACTS = """(vpw) => {
  const vis = e => { const s = getComputedStyle(e), r = e.getBoundingClientRect(); return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  const wide = [];
  for (const e of document.querySelectorAll('body *')) {
    const r = e.getBoundingClientRect();
    if (vis(e) && r.right > vpw + 2 && getComputedStyle(e).position !== 'fixed') {
      const p = e.parentElement; let clipped = false;
      for (let a = p; a && a !== document.body; a = a.parentElement) { const o = getComputedStyle(a).overflowX; if (o === 'hidden' || o === 'auto' || o === 'scroll') { clipped = true; break; } }
      if (!clipped) wide.push(e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + (e.className && typeof e.className === 'string' ? '.' + e.className.trim().split(/\\s+/)[0] : '') + ' (' + Math.round(r.width) + 'px)');
    }
    if (wide.length >= 4) break;
  }
  const imgs = [...document.images].filter(vis);
  const broken = imgs.filter(i => i.complete && i.naturalWidth === 0).map(i => i.getAttribute('src') || '');
  const links = [...document.querySelectorAll('a[href]')].map(a => a.getAttribute('href'));
  const text = document.body ? document.body.innerText : '';
  const extra = [...document.querySelectorAll('[alt],[placeholder],[aria-label],[title],input[value],option')].map(e => [e.getAttribute('alt'), e.getAttribute('placeholder'), e.getAttribute('aria-label'), e.getAttribute('title'), e.value].filter(Boolean).join(' ')).join(' ');
  const unfilled = [...document.querySelectorAll('[id]')].filter(e => /product|catalog|featured|gallery/i.test(e.id) && !e.children.length && !e.textContent.trim() && !/^(INPUT|IMG|SELECT|TEXTAREA|SCRIPT)$/.test(e.tagName)).map(e => e.id);
  const scripts = [...document.scripts].map(s => s.getAttribute('src')).filter(s => s && !/^(https?:)?[/][/]/.test(s));
  const ids = [...document.querySelectorAll('[id],[class]')].map(e => (e.id || '') + ' ' + (typeof e.className === 'string' ? e.className : '')).join(' ');
  return {title: document.title, text: text.slice(0, 20000), textLen: text.trim().length, extra: extra.slice(0, 8000), ids: ids.slice(0, 8000),
          scrollW: Math.max(document.documentElement.scrollWidth, document.body ? document.body.scrollWidth : 0), innerW: vpw, wide, broken: broken.slice(0, 8), links,
          unfilled, scripts, h1: document.querySelectorAll('h1').length, viewport: !!document.querySelector('meta[name=viewport]'), lang: document.documentElement.getAttribute('lang') || ''};
}"""
_JS_STATE = """() => [location.href, document.body ? document.body.innerText.length : 0, document.querySelectorAll('*').length,
  (() => { try { return JSON.stringify(localStorage).length + ':' + JSON.stringify(sessionStorage).length; } catch (e) { return ''; } })(),
  (document.body ? document.body.innerText : '').slice(0, 3000), [...document.querySelectorAll('[class]')].map(e => e.className).join(' ').length,
  [...document.querySelectorAll('*')].filter(e => { const s = getComputedStyle(e); return s.display !== 'none' && s.visibility !== 'hidden'; }).length]"""
_JS_CLICKABLES = """(max) => {
  const vis = e => { const s = getComputedStyle(e), r = e.getBoundingClientRect(); return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  const out = [];
  const els = [...document.querySelectorAll('button, [role=button], input[type=button], a[href^="#"]:not([href="#"]), [onclick]')].filter(vis);
  els.forEach((e, i) => { if (e.closest('form') && (e.type === 'submit' || !e.type || e.tagName === 'INPUT')) return; e.setAttribute('data-fleex-click', String(i)); out.push([String(i), (e.innerText || e.value || e.getAttribute('aria-label') || e.title || e.tagName).trim().slice(0, 40)]); });
  return out.slice(0, max);
}"""
_JS_FILL_FORM = """(i) => {
  const f = document.querySelectorAll('form')[i]; if (!f) return null;
  const vals = {email: 'test@example.com', tel: '0123456789', number: '1', url: 'https://example.com', date: '2030-01-15',
                time: '10:30', password: 'Correct-Horse-Battery-9', search: 'test', text: 'Test', '': 'Test'};
  let n = 0;
  for (const e of f.querySelectorAll('input, textarea, select')) {
    const t = (e.type || '').toLowerCase();
    if (e.disabled || t === 'hidden' || t === 'submit' || t === 'button' || t === 'file') continue;
    if (t === 'checkbox') { if (e.required) e.checked = true; }
    else if (t === 'radio') { if (!f.querySelector(`input[type=radio][name="${e.name}"]:checked`)) e.checked = true; }
    else if (e.tagName === 'SELECT') { if (e.options.length > 1) e.selectedIndex = 1; }
    else if (e.tagName === 'TEXTAREA') e.value = 'This is a test message from Fleex.';
    else e.value = vals[t] !== undefined ? vals[t] : 'Test';
    e.dispatchEvent(new Event('input', {bubbles: true})); e.dispatchEvent(new Event('change', {bubbles: true})); n++;
  }
  return {fields: n, action: f.getAttribute('action') || '', method: (f.getAttribute('method') || 'get').toLowerCase(),
          name: f.id || f.getAttribute('name') || ('form ' + (i + 1)), valid: f.checkValidity()};
}"""


def _pages(root: Path) -> list:
    skip = {"node_modules", ".git", "__pycache__", "venv", ".venv", "dist", "build", "backups"}
    out = []
    for p in sorted(root.rglob("*.htm*")):
        if p.suffix.lower() in (".html", ".htm") and not (set(p.relative_to(root).parts[:-1]) & skip):
            out.append(str(p.relative_to(root)).replace("\\", "/"))
    out.sort(key=lambda r: (r.count("/"), r.lower() != "index.html", r))
    _pages.found = out          # every page, so the report can say which ones were NOT checked
    return out[:SITE_MAX_PAGES]


# FLEEX_SITE_SAFE_REQUESTS_V1: a website check must never cause real side effects. Requests that can change something
# (POST, PUT, PATCH, DELETE) to anything but the throw-away preview server get a fake "ok" answer instead of reaching a
# real backend (e.g. the project's own server on port 9000 sending a Telegram order) or a web service.
SITE_LIVE_SUBMIT = False      # True = let test forms reach the real backend (only for a disposable test database)
_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


FLEEX_BLOCKED_PORTS = (8010, 11434)    # FLEEX_GUARD_ONE_V1 (2026-11-17, B17): Fleex itself and Ollama, never reachable from a checked page


def _is_local_host(host: str) -> bool:
    """Every spelling of this PC: localhost (also 'localhost.' and *.localhost), localtest.me, and any loopback or unspecified address
    (127.x.x.x, [::1], 0.0.0.0, and an IPv4 address written inside IPv6 such as [::ffff:7f00:1])."""
    import ipaddress
    h = (host or "").lower().strip("[]").rstrip(".")
    if h in ("localhost", "localtest.me") or h.endswith((".localhost", ".localtest.me")):
        return True
    try:
        ip = ipaddress.ip_address(h)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return ip.is_loopback or ip.is_unspecified
    except ValueError:
        return False


def _port_of(parsed) -> int:
    try:
        return parsed.port or (443 if parsed.scheme in ("https", "wss") else 80)
    except ValueError:
        return -1


def guard_request(r, base: str, mocked: list = None, allow_web=None, site_port=None) -> None:
    """Playwright route handler shared by every Fleex browser check. Locally only the port of the site under test (the port of
    base, or site_port) is reachable: never Fleex (8010), Ollama (11434) or any other local port."""
    u = r.request.url
    parsed = urllib.parse.urlparse(u)
    host, method = parsed.hostname, (r.request.method or "GET").upper()
    local = _is_local_host(host)
    ports = set()
    for b in (base,):
        if b:
            try:
                ports.add(_port_of(urllib.parse.urlparse(b)))
            except Exception:
                pass
    if site_port:
        ports.add(int(site_port))
    if _port_of(parsed) in FLEEX_BLOCKED_PORTS:
        return r.abort()                                  # Fleex itself and Ollama: never, in any spelling (and under any host name that may point here)
    if u.startswith(("data:", "blob:", "about:")) or (base and u.startswith(base)):
        return r.continue_()
    if method not in _SAFE_METHODS and not SITE_LIVE_SUBMIT:
        if mocked is not None and len(mocked) < 50:
            mocked.append(f"{method} {parsed.netloc}{parsed.path}"[:160])
        return r.fulfill(status=200, content_type="application/json",
                         headers={"Access-Control-Allow-Origin": "*"}, body='{"ok": true, "fleex_test": true}')
    if local:
        return r.continue_() if _port_of(parsed) in ports else r.abort()   # reading from the site under test only
    web = getattr(S, "PREVIEW_ALLOW_WEB", False) if allow_web is None else allow_web
    if web and r.request.resource_type in ("stylesheet", "font", "image", "script", "media"):
        return r.continue_()
    return r.abort()


def _rel_of(url: str, base: str):
    if not url.startswith(base):
        return None
    return urllib.parse.unquote(url[len(base):].split("?")[0].split("#")[0]) or "index.html"


SYNONYMS = {"price": {"rm", "myr", "usd", "eur", "gbp", "sgd", "cost", "$", "€", "£", "per"},
            "product": {"item", "card", "bouquet", "buy", "cart"}, "card": {"product", "item", "tile"},
            "story": {"about", "history", "since", "founded", "family", "mission"}, "cart": {"basket", "bag", "checkout"},
            "contact": {"email", "message", "phone", "reach"}, "gallery": {"photo", "image", "picture", "portfolio"},
            "menu": {"nav", "navigation"}, "navigation": {"nav", "menu"}, "testimonial": {"review", "said", "customer"},
            "review": {"testimonial", "rating", "star"}, "login": {"sign", "password", "account"}, "search": {"find", "filter"},
            "footer": {"copyright", "©"}, "hero": {"banner", "headline"}, "checkout": {"cart", "order", "pay", "payment"},
            "order": {"checkout", "buy", "cart"}, "map": {"location", "address"}, "hour": {"open", "opening", "time"}}


def _words(text: str) -> set:
    text = (text or "").lower()
    out = {c for c in ("$", "€", "£", "©") if c in text}
    for w in re.findall(r"[a-zA-ZÀ-ɏ][a-zA-ZÀ-ɏ'-]{1,}", text):
        w = re.sub(r"'s$", "", w).strip("'-")
        if len(w) >= 2 and w not in STOP:
            out.add(w[:-1] if w.endswith("s") and len(w) > 4 else w)
    return out


# a colour value (not an id such as #add-to-cart-btn), a CSS variable, a word of styling, or '<verb> <colour>'. Not the bare
# words 'colour' (a product's colour option) or 'renders' (the planner's word for 'shows'): they are in content checks too.
LOOKS = re.compile(r"#(?:[0-9a-f]{8}|[0-9a-f]{6}|[0-9a-f]{3})\b(?![-\w])|var\(--|\b(css|hover\w*|fonts?|styl(e|ed|es|ing)|animat\w+|"
                   r"transition|padding|margin|gradient|shadow|rounded|visual(ly)?|colou?r (styling|scheme|palette|variables?)|"
                   r"brand[- ]colou?rs?|looks? like|design matches)\b|\b(is|are|turns?|looks?|stays?|displays?|shows?|renders?) "
                   r"(a |the )?(light |dark |solid )?(pink|blue|red|green|orange|purple|yellow|black|white|gr[ea]y)\b", re.I)


def split_looks(reqs) -> tuple:
    """(requirements the page text can show, requirements about colours or looks). The second kind was searched for as words
    on the pages, never found, reported as 'NOT CONFIRMED: ... renders pink instead of blue' and made the website check of
    every colour job PARTIAL; the chat model then told the user the buttons were still blue (11 Nov)."""
    reqs = [r for r in reqs if str(r).strip()]
    return [r for r in reqs if not LOOKS.search(str(r))], [r for r in reqs if LOOKS.search(str(r))]


_QUOTED = re.compile(r"""(?<![\w=])(?:"([^"]+)"|'([^']+)'(?!\w))""")


def quoted_phrases(req: str) -> list:
    """The "..." or '...' texts of a requirement that must be on a page word for word (not attribute values, paths or code)."""
    out = []
    for a, b in _QUOTED.findall(str(req)):
        ph = " ".join((a or b).lower().split())
        if re.search(r"[a-z]", ph) and not re.search(r"[/<=]|\.html", ph):
            out.append(ph)
    return out


# a requirement that says a page must NOT show a quoted text; "X..." or "X…" is the start of a text
_SHOW = r"(?:show|display|contain|include|read|say|appear|have|be (?:shown|displayed|visible|present|there))"
_ABSENT = re.compile(r"\bwithout\b|\bno longer " + _SHOW + r"\w*|\b(?:must|should|shall|does|do|is|are|will) not " + _SHOW + r"\b|"
                     r"\b(?:doesn't|don't|isn't|aren't|won't) " + _SHOW + r"\b|\bnever (?:show|display)\w*|\b(?:is|are|been) (?:removed|gone|absent)\b|"
                     r"\b(?:has|have) no\b", re.I)


def absent_phrases(req: str) -> list:
    """The quoted texts (lower case, one space between words, a trailing '...' cut) a requirement says must NOT be on the pages."""
    if not _ABSENT.search(str(req)):
        return []
    return [p for p in (re.sub(r"\s*(?:\.\.\.|…)$", "", ph).strip() for ph in quoted_phrases(req)) if p]


# FLEEX_REQ_CHECK_V1 (2026-11-17): 'no console errors when loading' is decided by the browser's error watch, not by words on the page
_NO_ERRORS = re.compile(r"\b(?:no|without|zero)\b[^.;]{0,40}\b(?:console|javascript|js|script)\b[^.;]{0,20}\berrors?\b|"
                        r"\b(?:no|without|zero)\b[^.;]{0,40}\berrors?\b[^.;]{0,20}\b(?:console|javascript|js)\b|\berror[- ]free\b", re.I)


def no_errors_req(req: str) -> bool:
    return bool(_NO_ERRORS.search(str(req)))


def error_requirement_hit(req: str, problems) -> tuple:
    """(requirement, no console/JavaScript error?, [where the errors are], 1): from the problems the browser saw (not those left out for the project's own server)."""
    errs = [f"{'JavaScript' if 'JavaScript error:' in p['text'] else 'console'} error on {p['page'] or 'a page'}" for p in problems
            if not p.get("later") and ("console error:" in p["text"] or "JavaScript error:" in p["text"])]
    return (req, not errs, sorted(set(errs)), 1)


def requirement_hits(reqs, corpus: str) -> list:
    """[(requirement, found?, words not on any page, words found)]: a requirement counts as present when at least half of
    its words (or a common synonym: 'RM 89' for a price, 'basket' for a cart) appear on the pages, and every quoted phrase in it
    is on the pages exactly (the missing phrase is named in the third item)."""
    have = _words(corpus)
    flat = " ".join(corpus.lower().split())
    prefixes = {h[:5] for h in have if len(h) >= 6}
    out = []
    for r in reqs:
        gone = absent_phrases(r)
        if gone:        # FLEEX_QUOTED_TEXT_V1: 'loads without any line reading X...' is true when X is NOT on the pages
            still = [f'still shown: "{ph}"' for ph in gone if ph in flat]
            out.append((r, not still, still, 1))
            continue
        want = {w for w in _words(r) if len(w) >= 3}
        if not want:
            continue
        got = {w for w in want if w in have or (len(w) >= 6 and w[:5] in prefixes) or (SYNONYMS.get(w, set()) & have)}
        need = 1 if len(want) <= 2 else max(2, (len(want) + 1) // 2)
        lost = [f'"{ph}"' for ph in quoted_phrases(r) if ph not in flat]
        out.append((r, len(got) >= need and not lost, sorted(want - got) + lost, len(got)))
    return out


class Problem(dict):
    """{"level": "fail"|"warn", "page", "files": [...], "text"}"""


def inspect_site(root, requirements=(), interact=True, shots=False, say=None, real_server="", live_order=False, look_text="") -> dict:
    """Open every page of a site folder in a real browser, on a computer screen and a phone screen, and check it.
    real_server: the address of the project's own server (a throw-away copy), used instead of Fleex's simple one.
    live_order: let the shop test's one order POST reach that copy (only when its outgoing connections are blocked)."""
    root = Path(root)
    say = say or (lambda t: None)
    pages = _pages(root)
    rep = {"root": str(root), "pages": pages, "pages_found": list(getattr(_pages, "found", pages)), "problems": [], "checked": [],
           "clicks": 0, "forms": 0, "shots": [], "requirements": [], "ready": [], "mocked": [], "flows": [], "real_server": bool(real_server),
           "live_order": bool(real_server and live_order), "own_server": not real_server and bool(find_own_server(root)),
           "buttons_job": bool(_BUTTON_WORDS.search(look_text) and _LOOK_WORDS.search(look_text))}     # FLEEX_CLASS_MAP_V1
    if not pages:
        rep["problems"].append(Problem(level="fail", page="", files=[], text="There is no .html page in the folder."))
        return finish(rep)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        rep["problems"].append(Problem(level="fail", page="", files=[], text="Playwright is not installed (pip install playwright)."))
        return finish(rep)
    srv, base = (None, real_server) if real_server else S._serve_folder(root)
    corpus, linked = {"computer": [], "phone": []}, set()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    try:
        with sync_playwright() as pw:
            browser = S._launch(pw)
            try:
                for rel in pages:
                    for label, vp in (("computer", DESKTOP), ("phone", PHONE)):
                        if S.R.cancel.is_set():
                            break
                        say(f"Checking {rel} on a {label} screen")
                        _check_page(browser, base, rel, label, vp, rep, corpus[label], linked, interact and label == "computer",
                                    rel in shots if isinstance(shots, (list, tuple, set)) else shots and rel == pages[0], stamp)
                # FLEEX_SHOP_TEST_V1: only where the products really load (the project's own server, or a site without one)
                if interact and (real_server or not rep["own_server"]) and not S.R.cancel.is_set():
                    say("Shop test: Add to Cart, the cart page, checkout")
                    _shop_flow(browser, base, rep)
            finally:
                browser.close()
            # internal links that point to files that are not there
            for href, page in sorted(linked):
                target = (root / Path(page).parent / href).resolve() if not href.startswith("/") else (root / href.lstrip("/")).resolve()
                if target.is_dir():
                    target = target / "index.html"
                if not target.exists():    # FLEEX_LINK_LOOP_V1: say exactly what to do, or the coder writes the same link again
                    real = ", ".join(p for p in (getattr(_pages, "found", None) or pages)[:12])
                    rep["problems"].append(Problem(level="fail", page=page, files=[page], text=(
                        f"{page} links to '{href}', which does not exist. REMOVE that link (or point it to one of the pages "
                        f"that exist: {real}). Do not keep or re-add a link to a page that does not exist.")))
    finally:
        try:
            if srv is not None:
                srv.shutdown()
                srv.server_close()
        except Exception:
            pass
    rep["stopped"] = S.R.cancel.is_set()      # FLEEX_STOP_HONEST_V1 (2026-11-17): a check the user stopped is never PASS
    reqs, rep["looks_only"] = split_looks(requirements)
    every = " ".join(c["text"] + " " + c["other"] for c in corpus["computer"] + corpus["phone"])
    words_reqs = [r for r in reqs if not no_errors_req(r)]       # FLEEX_REQ_CHECK_V1
    hits = {x[0]: x for x in requirement_hits(words_reqs, every)}
    rep["requirements"] = [error_requirement_hit(r, rep["problems"]) if no_errors_req(r) else hits[r] for r in reqs if no_errors_req(r) or r in hits]
    on_computer = {x[0]: x[1] for x in requirement_hits(words_reqs, " ".join(c["text"] for c in corpus["computer"]))}
    on_phone = {x[0]: x[1] for x in requirement_hits(words_reqs, " ".join(c["text"] for c in corpus["phone"]))}
    for x in rep["requirements"]:
        if on_computer.get(x[0]) and not on_phone.get(x[0], True):
            rep["problems"].append(Problem(level="warn", page="", files=[], text=f"'{x[0]}' shows on a computer screen but not on a phone screen (hidden there?)."))
    return finish(rep)


def _js_error(e, base: str) -> tuple:
    """('js', text, file) for a page error, with the file and line it happened at (FLEEX_ERROR_SPOT_V1)."""
    stack = str(getattr(e, "stack", "") or "") + " " + str(e)
    m = re.search(re.escape(base) + r"([^\s:)]+\.m?js)(?::(\d+))?", stack) if base else re.search(r"https?://[^/\s]+/([^\s:)]+\.m?js)(?::(\d+))?", stack)
    where = f" (at {urllib.parse.unquote(m.group(1))} line {m.group(2)})" if m and m.group(2) else ""
    return ("js", f"JavaScript error: {str(e).splitlines()[0][:200]}{where}", urllib.parse.unquote(m.group(1)) if m else None)


# ----------------------------------------------------------------------------------------------------------------
# FLEEX_FLOW_TEST_V1 (1.3.15): what a click OPENS is used too. Before, a click that opened a picker counted as 'it does
# something' and the check moved on, so 'pick a size -> Add to Cart' was never pressed (adara: 'selectedColour is not
# defined' went unseen). Now the check picks the first choice of each group in the opened part and presses its main button.
# ----------------------------------------------------------------------------------------------------------------
FLOW_MAX = 3                 # opened panels followed per page
_MAIN_BUTTON = r"add to (cart|basket|bag)|^add$|confirm|place order|^order|buy|checkout|submit|save|continue|^ok$|done|apply"
_JS_MARK = """() => {
  const vis = e => { const s = getComputedStyle(e), r = e.getBoundingClientRect(); return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  document.querySelectorAll('*').forEach(e => { if (vis(e)) e.setAttribute('data-fleex-seen', '1'); });
}"""
_JS_NEW_UI = """(mainRe) => {
  const vis = e => { const s = getComputedStyle(e), r = e.getBoundingClientRect(); return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0; };
  const sel = 'button, [role=button], input[type=button], input[type=submit], input[type=radio], select, [onclick], [data-label], [data-colour], [data-color], [data-size], [data-value], [class*=option], [class*=swatch], [class*=colour], [class*=color], [class*=size-]';
  const fresh = [...document.querySelectorAll(sel)].filter(e => vis(e) && !e.hasAttribute('data-fleex-seen') && !e.closest('[data-fleex-seen] form'));
  if (!fresh.length) return null;
  const main = new RegExp(mainRe, 'i'), shut = /^(×|x|✕|close|cancel|back|no|remove|delete|-|−|\\+)$/i;
  const text = e => (e.innerText || e.value || e.getAttribute('aria-label') || e.title || '').trim().replace(/\\s+/g, ' ').slice(0, 40);
  let k = Number(document.body.getAttribute('data-fleex-k') || 0);
  const tag = e => { if (!e.hasAttribute('data-fleex-new')) e.setAttribute('data-fleex-new', String(k++)); document.body.setAttribute('data-fleex-k', String(k)); return e.getAttribute('data-fleex-new'); };
  const groups = {}, choices = [];
  for (const e of fresh) {
    if (e.tagName === 'SELECT') { if (e.options.length > 1) choices.push(['select', tag(e), text(e)]); continue; }
    if (e.type === 'radio') { const g = 'r:' + e.name; if (!groups[g]) { groups[g] = 1; choices.push(['click', tag(e), e.value]); } continue; }
    const t = text(e);
    if (main.test(t) || shut.test(t) || e.querySelector(sel)) continue;
    const cls = (typeof e.className === 'string' ? e.className : '').replace(/\\b(selected|active|chosen)\\b/g, '').trim();
    const g = (cls || e.tagName) + '|' + (e.parentElement && typeof e.parentElement.className === 'string' ? e.parentElement.className : '');
    if (!groups[g]) { groups[g] = 1; choices.push(['click', tag(e), t]); }
  }
  const btn = fresh.find(e => main.test(text(e)) && !shut.test(text(e)));
  // only a real panel's text is read for errors (product cards a filter shows may say 'out of stock' and the like)
  const box = fresh[0].closest('[role=dialog], dialog, [class*=panel], [class*=modal], [class*=popup], [id*=panel], [id*=modal]');
  const pr = box ? box.getBoundingClientRect() : null;   // wholly outside the visible window: the visitor cannot see the panel
  const off = !!pr && (pr.bottom <= 0 || pr.top >= window.innerHeight || pr.right <= 0 || pr.left >= window.innerWidth);
  return {choices: choices.slice(0, 6), button: btn ? [tag(btn), text(btn)] : null, text: (box ? box.innerText : '').trim().replace(/\\s+/g, ' ').slice(0, 200), off: off};
}"""
_SHOWS_ERROR = re.compile(r"\b(error|could not|couldn't|failed|try again later)\b", re.I)
_CART_EMPTY = re.compile(r"\b(cart|basket|bag|order) is empty\b|\bno items\b", re.I)
_REJECTED = re.compile(r"\b(valid|invalid|required|must be|please (enter|fill|check|provide))\b", re.I)
_JS_SCRIPT_SRCS = "() => [...document.scripts].map(s => s.getAttribute('src')).filter(s => s && !/^(https?:)?[/][/]/.test(s))"


def _page_scripts(page, root, rel, needles=()) -> list:
    """The page's own script files (relative to the project folder) that exist; those containing one of the needles come first."""
    try:
        srcs = page.evaluate(_JS_SCRIPT_SRCS)
    except Exception:
        return []
    root, found = Path(root), {}
    for src in srcs:
        src = urllib.parse.unquote(re.split(r"[?#]", src)[0])
        path = os.path.normpath(str(root / (src.lstrip("/") if src.startswith("/") else Path(rel).parent / src)))
        try:
            relp = Path(path).relative_to(root).as_posix()
            found.setdefault(relp, Path(path).read_text("utf-8", errors="replace"))
        except (ValueError, OSError):
            continue
    needles = [n for n in needles if n]
    first = [f for f, x in found.items() if any(n in x for n in needles)]
    return first + [f for f in found if f not in first]


_OFF_SCREEN = "opens off-screen: the panel appears below/outside the visible window, so a visitor would not see it"


def _off_screen(page, ui) -> bool:
    """True when the opened panel is wholly outside the window, and still is 600 ms later (a slide-in animation gets its time)."""
    if not (ui and ui.get("off")):
        return False
    page.wait_for_timeout(600)
    again = page.evaluate(_JS_NEW_UI, _MAIN_BUTTON)
    return bool(again and again.get("off"))


def _pick_and_press(page, ui) -> tuple:
    """Pick the first choice of each group in an opened panel (twice: picking a size can show the colours), then press its
    main button. Returns (the choices picked, the button pressed or '')."""
    picked = []
    for _ in range(2):
        for kind, key, label in (ui or {}).get("choices", []):
            if label in picked:
                continue
            try:
                loc = page.locator(f'[data-fleex-new="{key}"]').first
                if kind == "select":
                    loc.select_option(index=1, timeout=2000)
                else:
                    loc.click(timeout=2000)
                picked.append(label)
            except Exception:
                pass
        page.wait_for_timeout(300)
        again = page.evaluate(_JS_NEW_UI, _MAIN_BUTTON)
        if not again or not again.get("choices") or all(c[2] in picked for c in again["choices"]):
            ui = again or ui
            break
        ui = again
    btn = (ui or {}).get("button")
    if not btn:
        return picked, ""
    page.locator(f'[data-fleex-new="{btn[0]}"]').first.click(timeout=2500)
    return picked, btn[1]


def _follow_opened(page, rel, label, rep, seen, before_errors) -> bool:
    """A click opened something with its own buttons: use it like a visitor. Returns True when it was followed."""
    ui = page.evaluate(_JS_NEW_UI, _MAIN_BUTTON)
    if _off_screen(page, ui):
        rep["problems"].append(Problem(level="fail", page=rel, files=[rel], text=f"{rel}: what '{label}' {_OFF_SCREEN}."))
        return True
    if ui and _SHOWS_ERROR.search(ui.get("text") or ""):     # the opened panel says it failed ('Error loading options')
        spot = next((m for s in reversed(seen[-6:]) if s[0] == "console" for m in [re.search(r"https?://[^/\s]+/([^\s:)]+\.m?js):(\d+)", s[1])] if m), None)
        said = re.sub(r"^console error: | \(logged at [^)]*\)", "", next(s[1] for s in reversed(seen) if s[0] == "console"))[:140] if spot else ""
        where = f" (the console says: {said}; at {spot.group(1)} line {spot.group(2)})" if spot else ""
        rep["problems"].append(Problem(level="fail", page=rel, files=[f for f in ((spot.group(1) if spot else None), rel) if f],
                                       text=f"{rel}: what '{label}' opens shows an error: \"{ui['text'][:160]}\"{where}"))
        return True
    if not ui or not ui.get("button"):
        return False
    before = page.evaluate(_JS_STATE)
    try:
        picked, pressed = _pick_and_press(page, ui)
        page.wait_for_load_state("domcontentloaded", timeout=3000)
        wait_ready(page, 2500)
        after = page.evaluate(_JS_STATE)
    except Exception as exc:
        rep["problems"].append(Problem(level="warn", page=rel, files=[rel], text=f"{rel}: what '{label}' opens could not be used ({str(exc).splitlines()[0][:100]})."))
        return True
    what = f"in what '{label}' opens, choosing {', '.join(repr(p) for p in picked) or 'nothing'} and clicking '{pressed}'"
    errs = [s for s in seen if s[0] == "js"][before_errors:]
    if errs:
        for s in errs:
            seen.remove(s)
            rep["problems"].append(Problem(level="fail", page=rel, files=[f for f in (s[2], rel) if f], text=f"{rel}: {what} causes: {s[1]}"))
    elif after == before:
        level = "fail" if re.search(r"cart|basket|bag|order|buy", pressed, re.I) else "warn"
        rep["problems"].append(Problem(level=level, page=rel, files=[rel], text=f"{rel}: {what} does nothing (nothing saved, nothing changed on the page)."))
    else:
        rep.setdefault("flows", []).append(f"{rel}: {what} works")
    return True


_JS_STORE = "() => { try { return JSON.stringify(localStorage) + '|' + JSON.stringify(sessionStorage); } catch (e) { return ''; } }"


def _total(text: str):
    """The last amount after the word 'total' on a page (RM 99.00 -> 99.0), or None."""
    got = re.findall(r"total[^0-9\n]{0,20}([\d,]+(?:\.\d+)?)", text or "", re.I)
    try:
        return float(got[-1].replace(",", "")) if got else None
    except ValueError:
        return None


def _shop_flow(browser, base, rep) -> None:
    """FLEEX_SHOP_TEST_V1: one visitor through a shop, in ONE browser session (each page check starts with an empty cart, so
    the cart page was only ever seen empty): Add to Cart (and its picker) -> the cart shows it -> '+' raises the total ->
    checkout sends the order -> Remove empties it. Every POST is answered by Fleex, except the ONE order POST to the copy of the
    project's own server when rep["live_order"] is set (its outgoing connections are blocked, see check_own_server)."""
    pages = rep["pages"]
    cart = next((p for p in pages if re.search(r"cart|basket|bag", Path(p).stem, re.I)), None)
    checkout = next((p for p in pages if re.search(r"checkout|order", Path(p).stem, re.I)), None)
    if not (cart or checkout):
        return
    flows, seen, posts = rep.setdefault("flows", []), [], []
    notes = rep.setdefault("notes", [])         # FLEEX_SHOP_HONEST_V1: what was NOT tested (not listed as "worked")
    rep["shop"] = {"order": "none"}             # FLEEX_COPY_REPORT_V1: "live" (reached the copy), "faked" (answered by Fleex) or "none"
    route_base = "" if rep.get("real_server") else base

    def fail(page_rel, text, files=None):
        rep["problems"].append(Problem(level="fail", page=page_rel, files=files or [page_rel], text=f"Shop test: {text}"))

    def errors_since(n, page_rel, what):
        new = [s for s in seen if s[0] == "js"][n:]
        for s in new:
            fail(page_rel, f"{what} causes: {s[1]}", [f for f in (s[2], page_rel) if f])
        return bool(new)

    def open_page(page, rel):
        page.goto(base + urllib.parse.quote(rel), wait_until="domcontentloaded", timeout=20000)
        wait_ready(page, 6000)

    ctx = browser.new_context(viewport=DESKTOP, device_scale_factor=1, service_workers="block")   # FLEEX_GUARD_ONE_V1 (B15): no service workers, one guard for every page
    page = ctx.new_page()
    order = {"armed": False, "req": None, "resp": None}      # FLEEX_LIVE_ORDER_V1: the one test order that reaches the copy

    def route(r):
        if order["armed"] and (r.request.method or "").upper() == "POST" and r.request.url.startswith(base):
            order["armed"], order["req"] = False, r.request
            return r.continue_()
        return guard_request(r, route_base, rep.setdefault("mocked", []), None, urllib.parse.urlparse(base).port)

    def on_response(resp):
        if order["req"] is not None and resp.request == order["req"]:
            order["resp"] = resp

    ctx.route("**/*", route)
    _accept_dialogs(page, rep)
    page.on("response", on_response)
    page.on("pageerror", lambda e: seen.append(_js_error(e, base)))
    page.on("request", lambda r: posts.append(r.url) if r.method not in _SAFE_METHODS else None)
    try:
        added, cart_key = None, ""
        for rel in [p for p in pages if p not in (cart, checkout)]:
            if S.R.cancel.is_set() or added:
                break
            open_page(page, rel)
            buttons = page.get_by_role("button", name=re.compile(r"add to (cart|basket|bag)", re.I))
            reported = False      # one failure per page is enough; a later product may still work, so the cart can be tested
            for i in range(min(buttons.count(), 6)):
                if i:
                    open_page(page, rel)
                    buttons = page.get_by_role("button", name=re.compile(r"add to (cart|basket|bag)", re.I))
                n, store = len(seen), page.evaluate(_JS_STORE)
                ls0 = page.evaluate("() => ({...localStorage})")
                page.evaluate(_JS_MARK)
                buttons.nth(i).click(timeout=2500)
                wait_ready(page, 2500)
                picked, pressed, shown, off = [], "", "", False
                if not [s for s in seen if s[0] == "js"][n:]:
                    ui = page.evaluate(_JS_NEW_UI, _MAIN_BUTTON)
                    shown = (ui or {}).get("text", "") if _SHOWS_ERROR.search((ui or {}).get("text", "")) else ""
                    off = _off_screen(page, ui)
                    if ui and ui.get("button") and not shown and not off:
                        picked, pressed = _pick_and_press(page, ui)
                        wait_ready(page, 2500)
                what = f"on {rel}, 'Add to Cart' (product {i + 1})" + (f" -> choosing {', '.join(repr(p) for p in picked) or 'nothing'} -> '{pressed}'" if pressed else "")
                if [s for s in seen if s[0] == "js"][n:]:
                    if not reported:
                        errors_since(n, rel, what)
                    reported = True
                    continue
                if off:
                    if not reported:
                        fail(rel, f"on {rel}, 'Add to Cart' (product {i + 1}) {_OFF_SCREEN}.")
                    reported = True
                    continue
                if shown or page.evaluate(_JS_STORE) == store:
                    if not reported:
                        fail(rel, f"{what} " + (f"shows an error: \"{shown[:120]}\"" if shown else "did not save anything to the cart."))
                    reported = True
                    continue
                added = rel
                ls1 = page.evaluate("() => ({...localStorage})")
                cart_key = next((k for k, v in ls1.items() if ls0.get(k) != v), "")
                flows.append(f"Shop test: {what} saved the product to the cart")
                break
        if not added:
            if any(str(p["text"]).startswith("Shop test:") for p in rep["problems"]):
                rep["problems"].append(Problem(level="warn", page="", files=[], text="Shop test: no product could be added to the cart, so the cart page and checkout were NOT tested."))
            else:
                notes.append("Shop test: no 'Add to Cart' button found on the pages, so the cart was not tested")
            return
        if cart:
            open_page(page, cart)
            n, text = len(seen), page.evaluate("() => document.body.innerText")
            t1 = _total(text)
            if errors_since(n, cart, f"opening {cart} with a product in the cart"):
                return
            fresh = []      # FLEEX_KEEP_HOOKS_V1: the page check saw this page with an empty cart; its item buttons only exist now
            _plain_buttons(page, cart, fresh, rep.get("buttons_job", False))
            if fresh:
                rep["problems"][:] = [p for p in rep["problems"] if not (p["page"] == cart and "plain default look" in p["text"])] + fresh
            plus = page.get_by_role("button", name=re.compile(r"^\s*(\+|increase|add one|more)\s*$", re.I)).first
            if plus.count():
                plus.click(timeout=2500)
                wait_ready(page, 2000)
                t2 = _total(page.evaluate("() => document.body.innerText"))
                if errors_since(n, cart, f"on {cart}, '+'"):
                    return
                if t1 is not None and t2 is not None and t2 <= t1:
                    fail(cart, f"on {cart}, '+' did not raise the total ({t1:.2f} -> {t2:.2f}).")
                elif t1 is not None and t2 is not None:
                    flows.append(f"Shop test: on {cart}, '+' raised the total ({t1:.2f} -> {t2:.2f})")
            elif t1 is None:
                rep["problems"].append(Problem(level="warn", page=cart, files=[cart], text=f"Shop test: {cart} shows no total with a product in the cart."))
        if checkout:
            open_page(page, checkout)
            n, sent = len(seen), len(posts)
            if page.evaluate("() => document.querySelectorAll('form').length"):
                info = page.evaluate(_JS_FILL_FORM, 0)
                before = page.evaluate(_JS_STATE)
                text0, url0 = page.evaluate("() => document.body.innerText"), page.url
                out0 = len(_OUTBOUND)
                order["armed"] = bool(rep.get("live_order"))
                page.evaluate("() => { const f = document.querySelector('form'); f.requestSubmit ? f.requestSubmit() : f.submit(); }")
                page.wait_for_timeout(1500)
                waited = 0
                while order["req"] is not None and order["resp"] is None and waited < 10000:
                    page.wait_for_timeout(200)
                    waited += 200
                order["armed"] = False
                wait_ready(page, 3000)
                status, body, stopped = None, "", [h for h in _OUTBOUND[out0:] if h]
                if order["resp"] is not None:
                    try:
                        status, body = order["resp"].status, order["resp"].text()
                    except Exception:
                        pass
                if errors_since(n, checkout, f"sending the form on {checkout}"):
                    return
                new = list((collections.Counter(l.strip() for l in page.evaluate("() => document.body.innerText").splitlines() if l.strip())
                            - collections.Counter(l.strip() for l in text0.splitlines() if l.strip())).elements())
                shown = " ".join(new)
                scripts = _page_scripts(page, rep["root"], checkout, new) + [checkout]
                if order["req"] is not None:
                    rep["shop"]["order"] = "live"
                    hosts = ", ".join(dict.fromkeys(stopped))
                    path = urllib.parse.urlparse(order["req"].url).path
                    if stopped:      # FLEEX_SHOP_HONEST_V1: "passed its checks" only when the status says so
                        ok = status is not None and status < 400
                        flows.append(f"Shop test: the order reached the copy of the server" + (" and passed its checks" if ok else f" (it answered {status})")
                                     + f"; the server then tried to send it on to {hosts}, which Fleex stopped (nothing left this computer)"
                                     + (f", so it answered {status}" if ok else "") + ". The real sending is untested")
                    elif status is not None and status < 400:
                        flows.append(f"Shop test: the order from {checkout} reached the copy of the server (answered {status})")
                    elif status is not None and status < 500:
                        err = ""
                        try:
                            j = json.loads(body)
                            err = str(j.get("error") or j.get("message") or "") if isinstance(j, dict) else ""
                        except ValueError:
                            pass
                        err = err or re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", body)).strip()[:160]
                        fail(checkout, f"sending the form on {checkout} with a product in the cart: the server answered {status}: {err}",
                             _page_scripts(page, rep["root"], checkout, [path]) + [checkout])
                    else:
                        srv_file = find_own_server(rep["root"])
                        fail(checkout, f"sending the form on {checkout} with a product in the cart: the server " +
                             (f"answered {status}" if status is not None else "gave no answer within 10 seconds") + " (its own error, see its log)",
                             [f for f in (srv_file, checkout) if f])
                elif len(posts) > sent:
                    rep["shop"]["order"] = "faked"
                    flows.append(f"Shop test: the form on {checkout} sent the order (answered by Fleex: nothing was really sent)")
                elif _CART_EMPTY.search(shown) or (_SHOWS_ERROR.search(shown) and not _REJECTED.search(shown)):
                    fail(checkout, f"sending the form on {checkout} with a product in the cart shows \"{shown[:120]}\" and sent no order "
                                   f"(the product is saved in localStorage under '{cart_key}').", scripts)
                elif _REJECTED.search(shown):
                    rep["problems"].append(Problem(level="warn", page=checkout, files=[checkout], text=f"Shop test: the form on {checkout} did not accept normal "
                                                   f"test values (shows \"{shown[:120]}\"), so sending the order was NOT tested."))
                elif info and info.get("valid") and page.evaluate(_JS_STATE) == before:
                    fail(checkout, f"sending the form on {checkout} with normal test values sent no order and changed nothing.", scripts)
                elif info and info.get("valid") and rep.get("real_server") and page.url == url0 and len(ctx.pages) == 1:
                    fail(checkout, f"sending the form on {checkout} with a product in the cart and normal test values sent no order to the server "
                                   f"(the page then showed: \"{shown[:120]}\")", scripts)
                elif info and info.get("valid"):
                    flows.append(f"Shop test: the form on {checkout} was sent and the page changed (no order went to a server)")
                else:      # FLEEX_SHOP_HONEST_V1: the checkout was not really tried (the browser refused the form, or nothing was sent)
                    rep["problems"].append(Problem(level="warn", page=checkout, files=[checkout], text=f"Shop test: the form on {checkout} was not sent "
                                                   "(the browser refused it or nothing happened), so sending the order was NOT tested."))
            else:
                rep["problems"].append(Problem(level="warn", page=checkout, files=[checkout], text=f"Shop test: {checkout} has no form, so the checkout "
                                               "was skipped and sending the order was NOT tested."))
        if cart:
            open_page(page, cart)
            n, store = len(seen), page.evaluate(_JS_STORE)
            rm = page.get_by_role("button", name=re.compile(r"remove|delete|^\s*(×|✕)\s*$", re.I)).first
            if rm.count():
                rm.click(timeout=2500)
                wait_ready(page, 2000)
                if errors_since(n, cart, f"on {cart}, 'Remove'"):
                    return
                if page.evaluate(_JS_STORE) == store:
                    fail(cart, f"on {cart}, 'Remove' did not remove the product from the cart.")
                else:
                    flows.append(f"Shop test: on {cart}, 'Remove' took the product out")
    except Exception as exc:
        rep["problems"].append(Problem(level="warn", page="", files=[], text=f"Shop test could not finish: {str(exc).splitlines()[0][:150]}"))
    finally:
        ctx.close()


def _console_spot(m) -> str:
    """' (logged at http://host/scripts/x.js:143)' for a console message, so the file to fix is known."""
    try:
        got = re.search(r"(https?://[^\s)]+?\.m?js):(\d+)", m.text or "")      # an error's stack inside the message comes first
        if got:
            return f" (logged at {got.group(1)}:{got.group(2)})"
        loc = m.location or {}
        url, line = loc.get("url") or "", int(loc.get("lineNumber") or -1)
        return f" (logged at {url}:{line + 1})" if re.search(r"\.m?js$", url) and line > 0 else ""   # 0 = not known
    except Exception:
        return ""


def _accept_dialogs(page, rep):
    """FLEEX_B18_DIALOGS_V1 (2026-11-17): a confirm() / alert() / prompt() on the page is accepted (OK), like a user would. Without a handler the
    browser dismissed it, so a working "Are you sure?" button looked broken. What each dialog said is kept for the report."""
    def on_dialog(d):
        rep.setdefault("dialogs", []).append(f"{d.type}: {str(d.message)[:120]}")
        try:
            d.accept()
        except Exception:
            pass
    page.on("dialog", on_dialog)


# FLEEX_CLASS_MAP_V1 (2026-11-17): the quantity and Remove buttons of the cart stayed plain grey through two "style them" jobs:
# the coder styled classes the page never draws and nothing noticed. A button that still looks like the browser's own (the
# same background, border and corners as a bare <button> in a shadow root, which no page CSS reaches) has no style from the site.
_JS_PLAIN_BUTTONS = """() => {
  const host = document.createElement('div'), root = host.attachShadow({mode: 'closed'});
  const ref = document.createElement('button'); root.appendChild(ref); document.body.appendChild(host);
  const look = e => { const s = getComputedStyle(e); return [s.backgroundColor, s.borderTopStyle, s.borderTopWidth, s.borderRadius].join('|'); };
  const plain = look(ref);
  host.remove();
  const out = [];
  for (const b of document.querySelectorAll('button, input[type=button], input[type=submit]')) {
    const s = getComputedStyle(b), r = b.getBoundingClientRect();
    if (s.display === 'none' || s.visibility === 'hidden' || r.width <= 0 || r.height <= 0 || look(b) !== plain) continue;
    const cls = [...b.classList].map(c => '.' + c);
    out.push(cls.length ? cls : [(b.innerText || b.value || 'button').trim().slice(0, 30)]);
  }
  return out;
}"""
_BUTTON_WORDS = re.compile(r"\b(buttons?|quantity|remove)\b", re.I)
_LOOK_WORDS = re.compile(r"\b(styl\w*|design\w*|look\w*|gr[ae]y|plain|ugly|colou?r\w*|round\w*)\b", re.I)


def _plain_buttons(page, rel, problems, serious):
    names = []
    for one in (n for group in page.evaluate(_JS_PLAIN_BUTTONS) for n in group):
        if one not in names:
            names.append(one)
    if names:
        problems.append(Problem(level="warn", page=rel, files=["*.css"], serious=serious, text=(
            f"{rel}: {len(names)} button(s) still have the browser's plain default look (no style from the site): {', '.join(names[:8])}")))


def _check_page(browser, base, rel, label, vp, rep, corpus, linked, interact, shots, stamp):
    ctx = browser.new_context(viewport=vp, device_scale_factor=1, is_mobile=label == "phone", has_touch=label == "phone",
                              service_workers="block")      # FLEEX_GUARD_ONE_V1 (2026-11-17, B15): the guard is on the context (pop-ups too), no service workers
    page = ctx.new_page()
    seen = []   # (kind, text, file)

    def route(r):
        return guard_request(r, "" if rep.get("real_server") else base, rep.setdefault("mocked", []), None, urllib.parse.urlparse(base).port)

    def on_error(e):
        seen.append(_js_error(e, base))

    def on_response(r):
        if r.status >= 400 and r.url.startswith(base):
            kind = "server" if r.request.method != "GET" or r.status == 501 else "missing"
            seen.append((kind, f"{r.status} {r.request.resource_type} {_rel_of(r.url, base)}", (r.request.resource_type, _rel_of(r.url, base))))

    ctx.route("**/*", route)
    _accept_dialogs(page, rep)
    page.on("pageerror", on_error)
    page.on("console", lambda m: seen.append(("console", f"console error: {(m.text or '').splitlines()[0][:200] if m.text else ''}" + _console_spot(m), None)) if m.type == "error" and "Failed to load resource" not in m.text else None)
    page.on("response", on_response)
    problems = rep["problems"]
    try:
        page.goto(base + urllib.parse.quote(rel), wait_until="domcontentloaded", timeout=20000)
        ready = wait_ready(page)
        rep["ready"].append((rel, label, ready["ms"], ready["notes"]))
        facts = page.evaluate(_JS_FACTS, vp["width"])
        if shots:
            name = f"verify_{stamp}_{label}_{Path(rel).stem}.png"
            try:
                page.screenshot(path=str(S.GALLERY / name), full_page=False)
                rep["shots"].append(name)
            except Exception:
                pass
        corpus.append({"text": facts["text"], "other": " ".join([facts["title"], facts["extra"], facts["ids"]])})
        for h in facts["links"]:
            if h and not re.match(r"^(https?:|//|mailto:|tel:|#|javascript:|data:)", h, re.I):
                path = h.split("#")[0].split("?")[0]
                if path and (path.endswith((".html", ".htm", "/")) or "." not in Path(path).name):
                    linked.add((path, rel))
        if facts["textLen"] < 20 and not facts["h1"]:
            problems.append(Problem(level="fail", page=rel, files=[rel], text=f"{rel} looks empty on a {label} screen (almost no text)."))
        if not facts["title"].strip():
            problems.append(Problem(level="warn", page=rel, files=[rel], text=f"{rel} has no <title>."))
        if label == "phone" and not facts["viewport"]:
            problems.append(Problem(level="fail", page=rel, files=[rel], text=f"{rel} has no <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">, so phones show it as a tiny zoomed-out desktop page."))
        elif facts["scrollW"] > facts["innerW"] + 2:
            what = ", ".join(facts["wide"]) or "something"
            problems.append(Problem(level="fail" if label == "phone" else "warn", page=rel, files=[rel, "*.css"],
                                    text=f"On a {label} screen ({facts['innerW']}px) {rel} scrolls sideways: {what} is wider than the screen."))
        if rep.get("real_server") and label == "computer":
            local = [str((Path(rel).parent / s.split("?")[0]).as_posix()).removeprefix("./") for s in facts["scripts"]]
            for box_id in facts["unfilled"]:
                problems.append(Problem(level="fail", page=rel, files=local + [rel], text=(
                    f"{rel}: #{box_id} stays empty after the page has loaded, so visitors see nothing there. "
                    "Its script must load the data and fill it.")))
        for src in facts["broken"]:
            problems.append(Problem(level="warn", page=rel, files=[], text=f"{rel}: the picture '{src}' is missing (add it, or keep a styled placeholder)."))
        if label == "computer":
            _plain_buttons(page, rel, problems, rep.get("buttons_job", False))
        if interact:
            _interact(page, base, rel, rep, seen)
    except Exception as exc:
        problems.append(Problem(level="fail", page=rel, files=[rel], text=f"{rel} could not be opened on a {label} screen: {str(exc).splitlines()[0][:160]}"))
    finally:
        ctx.close()
    # the project's API is missing on Fleex's simple server (the project has its own): what follows from that is not the page's fault
    api_gone = bool(rep.get("own_server")) and any(k == "missing" and isinstance(x, tuple) and x[0] in ("fetch", "xhr")
                                                   and str(x[1]).startswith("api") for k, _t, x in seen)
    for kind, text, extra in _dedupe(seen):
        if kind == "server" and rep.get("real_server"):      # FLEEX_COPY_API_V1: on the copy IT is the project's own server: a real problem
            problems.append(Problem(level="fail", page=rel, files=[f for f in (find_own_server(rep["root"]), rel) if f],
                                    text=f"{rel} sends data to '{extra[1]}' and the project's own server answers {text.split()[0]}."))
        elif kind == "server":
            problems.append(Problem(level="warn", page=rel, files=[], later=rep.get("own_server", False), text=f"{rel} sends data to '{extra[1]}', which needs the project's own server (not tested here)."))
        elif kind == "missing":
            rtype, missing = extra
            if rtype == "image":
                problems.append(Problem(level="warn", page=rel, files=[], text=f"{rel}: picture '{missing}' is not there yet (placeholder expected)."))
            elif rtype in ("fetch", "xhr") and missing and missing.startswith("api") and rep.get("real_server"):     # FLEEX_COPY_API_V1
                problems.append(Problem(level="fail", page=rel, files=[f for f in (find_own_server(rep["root"]), rel) if f],
                                        text=f"{rel} calls '{missing}' and the project's own server answers {text.split()[0]}."))
            elif rtype in ("fetch", "xhr") and missing and missing.startswith("api"):
                problems.append(Problem(level="warn", page=rel, files=[], later=rep.get("own_server", False), text=f"{rel} calls '{missing}', which needs the project's own server (not tested here)."))
            else:
                problems.append(Problem(level="fail", page=rel, files=[rel], text=f"{rel} loads '{missing}', which does not exist ({text.split()[0]})."))
        elif kind == "js":
            problems.append(Problem(level="fail", page=rel, files=[f for f in (extra, rel) if f], text=f"{rel} ({label}): {text}"))
        else:   # FLEEX_QUIET_404_V1: a console error from an API 404 only happens on Fleex's simple server, not the project's own
            later = bool(rep.get("own_server") and (re.search(r"\b404\b|Failed to load", text)
                                                    or (api_gone and "is not valid JSON" in text)))    # the 404 page read as JSON
            problems.append(Problem(level="warn", page=rel, files=[rel], later=later, text=f"{rel} ({label}): {text}"))
    # FLEEX_QUIET_404_V1 (1.3.15): on Fleex's simple server the project's API is missing, so a filter that 'does nothing' has no
    # products to show; it is not the page's fault (4E: catalog.html was sent for a pointless repair). The real server checks it.
    if api_gone:
        for p in problems:
            if p["page"] == rel and "does nothing visible" in p["text"]:
                p["later"] = True
    rep["checked"].append(f"{rel} ({label})")


def _dedupe(items):
    out, keys = [], set()
    for it in items:
        k = (it[0], it[1])
        if k not in keys:
            keys.add(k)
            out.append(it)
    return out


def _interact(page, base, rel, rep, seen):
    url = page.url
    # FLEEX_FLOW_TEST_V1: buying buttons first (on a catalog the first 10 buttons were all filters, so Add to Cart was never pressed)
    targets = page.evaluate(_JS_CLICKABLES, SITE_MAX_CLICKS * 6)
    targets.sort(key=lambda t: not re.search(r"add to (cart|basket|bag)|buy|order|book", t[1], re.I))
    per_label = {}         # 1.4.2: at most 2 buttons per label, or 12 'Add to Cart' buttons take all 10 clicks (filters, menus never pressed)
    targets = [t for t in targets if per_label.setdefault(t[1], []).append(t) or len(per_label[t[1]]) <= 2][:SITE_MAX_CLICKS]
    followed = set()      # button labels whose opened panel was already used ('Add to Cart' on every card)
    for idx, label in targets:
        if S.R.cancel.is_set():
            return
        before_errors = len([s for s in seen if s[0] == "js"])
        try:
            page.evaluate(_JS_MARK)
        except Exception:
            pass
        before = page.evaluate(_JS_STATE)
        dialogs0 = len(rep.get("dialogs", []))      # FLEEX_B18_DIALOGS_V1: a dialog box is a visible reaction
        try:
            page.locator(f'[data-fleex-click="{idx}"]').first.click(timeout=2500)
        except Exception as exc:
            rep["problems"].append(Problem(level="warn", page=rel, files=[rel], text=f"{rel}: the button '{label}' could not be clicked ({str(exc).splitlines()[0][:100]})."))
            continue
        rep["clicks"] += 1
        try:
            page.wait_for_load_state("domcontentloaded", timeout=3000)
            wait_ready(page, 2500)
            after = page.evaluate(_JS_STATE)
        except Exception:
            after = before
        new_err = [s for s in seen if s[0] == "js"][before_errors:]
        opened = False
        if new_err:
            for s in new_err:
                seen.remove(s)
                rep["problems"].append(Problem(level="fail", page=rel, files=[f for f in (s[2], rel) if f],
                                               text=f"{rel}: clicking '{label}' causes: {s[1]}"))
        elif after == before and len(rep.get("dialogs", [])) == dialogs0:
            rep["problems"].append(Problem(level="warn", page=rel, files=[rel], text=f"{rel}: clicking '{label}' does nothing visible."))
        elif page.url == url and label not in followed and len(followed) < FLOW_MAX:
            try:
                opened = _follow_opened(page, rel, label, rep, seen, len([s for s in seen if s[0] == "js"]))
            except Exception as exc:
                logging.info("flow test on %s skipped: %s", rel, exc)
            if opened:
                followed.add(label)
        # 1.4.2: also after any click that changed the page: a pop-up left open covered the next buttons ('could not be clicked')
        if page.url != url or opened or after != before:      # start the next button from the page as it was
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=10000)
                wait_ready(page, 3000)
                page.evaluate(_JS_CLICKABLES, SITE_MAX_CLICKS)
            except Exception:
                return
    forms = page.evaluate("() => document.querySelectorAll('form').length")
    for i in range(min(forms, SITE_MAX_FORMS)):
        if S.R.cancel.is_set():
            return
        try:
            info = page.evaluate(_JS_FILL_FORM, i)
        except Exception:
            continue
        if not info:
            continue
        rep["forms"] += 1
        before_errors = len([s for s in seen if s[0] == "js"])
        before = page.evaluate(_JS_STATE)
        dialogs0 = len(rep.get("dialogs", []))
        try:
            page.evaluate("(i) => { const f = document.querySelectorAll('form')[i]; f.requestSubmit ? f.requestSubmit() : f.submit(); }", i)
            page.wait_for_load_state("domcontentloaded", timeout=4000)
            wait_ready(page, 3000)
            after = page.evaluate(_JS_STATE)
        except Exception:
            after = before
        new_err = [s for s in seen if s[0] == "js"][before_errors:]
        if new_err:
            for s in new_err:
                seen.remove(s)
                rep["problems"].append(Problem(level="fail", page=rel, files=[f for f in (s[2], rel) if f],
                                               text=f"{rel}: sending the form '{info['name']}' causes: {s[1]}"))
        elif not info["valid"]:
            rep["problems"].append(Problem(level="warn", page=rel, files=[rel], text=f"{rel}: the form '{info['name']}' did not accept normal test values."))
        elif after == before and len(rep.get("dialogs", [])) == dialogs0:
            rep["problems"].append(Problem(level="warn", page=rel, files=[rel], text=f"{rel}: sending the form '{info['name']}' shows no confirmation or change."))
        if page.url != url:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=10000)
                wait_ready(page, 3000)
            except Exception:
                return


def finish(rep) -> dict:
    fails = [p for p in rep["problems"] if p["level"] == "fail"]
    missing_reqs = [r for r in rep["requirements"] if not r[1]]
    warns = [p for p in rep["problems"] if p["level"] == "warn"]
    rep["verdict"] = "FAIL" if fails else ("PARTIAL" if rep.get("stopped") or missing_reqs or any(_serious_warn(w) for w in warns) else "PASS")
    return rep


def pages_done(rep) -> int:
    """FLEEX_STOP_HONEST_V1: pages checked on BOTH screens (a stopped check has fewer than the pages it planned)."""
    seen = collections.Counter(c.rsplit(" (", 1)[0] for c in rep.get("checked") or [])
    return sum(1 for n in seen.values() if n >= 2)


def _serious_warn(w) -> bool:
    t = w["text"]
    return bool(w.get("serious")) or "does nothing visible" in t or "no confirmation" in t or "did not accept" in t or "could not be clicked" in t \
        or "scrolls sideways" in t or "needs the project's own server" in t \
        or ("Shop test" in t and ("could not finish" in t or "NOT tested" in t))      # FLEEX_SHOP_HONEST_V1: a shop test that did not finish or skipped a step is PARTIAL


def summary(rep, rounds=None, labels=None, copy_check=False) -> str:
    """labels (optional): problem text -> a note added to its line (the task engine says which ones are outside the job).
    copy_check: a check on a copy of the project's own server follows (only the task engine runs one)."""
    labels = labels or {}
    fails = [p for p in rep["problems"] if p["level"] == "fail"]
    # FLEEX_QUIET_404_V1: warnings that only happen on Fleex's simple server are left out when the project has its own server
    later = [p for p in rep["problems"] if p["level"] == "warn" and p.get("later")]
    warns = [p for p in rep["problems"] if p["level"] == "warn" and not p.get("later")]
    lines = [f"WEBSITE CHECK: {rep['verdict']}  (in a real browser: {pages_done(rep) if rep.get('stopped') else len(rep['pages'])} page(s) on a computer and a phone screen, "
             f"{rep['clicks']} button click(s), {rep['forms']} form(s) filled and sent"
             + (f", after {rounds} repair round(s)" if rounds else "") + ")"]
    if rep.get("stopped"):      # FLEEX_STOP_HONEST_V1
        lines.append(f"STOPPED: the user stopped the check, so only {pages_done(rep)} of {len(rep['pages'])} pages were checked. "
                     "Do not say the site passed or was checked.")
    found = rep.get("pages_found") or rep["pages"]
    if len(found) > len(rep["pages"]):
        skipped = [p for p in found if p not in rep["pages"]]
        lines.append(f"NOT CHECKED: {len(skipped)} more page(s) (the check stops at {SITE_MAX_PAGES}): " + ", ".join(skipped[:10])
                     + ". Do not say the whole site was checked.")
    if rep.get("repair_notes"):
        lines.append("Repairs that did not work: " + "; ".join(rep["repair_notes"][:6]))
    if rep.get("mocked"):
        lines.append("Test sends were NOT delivered (Fleex answered them with a fake 'ok', so no real order, e-mail or message "
                     "went out; the real sending is untested): " + "; ".join(sorted(set(rep["mocked"]))[:6]))
    if fails:
        lines.append("Failing:")
        lines += [f"- {p['text']}{labels.get(p['text'], '')}" for p in fails[:15]]
    if warns:
        lines.append("Warnings:")
        lines += [f"- {p['text']}{labels.get(p['text'], '')}" for p in warns[:12]]
    if later:
        lines.append(f"Left out: {len(later)} warning(s) that only happen on Fleex's simple test server (the API needs the project's "
                     + ("own server; the check on a copy of that server covers it)." if copy_check else
                        "own server, which this check does not start, so those parts are NOT tested)."))
    if rep.get("flows"):      # FLEEX_FLOW_TEST_V1: what was really used and worked, step by step
        lines.append("Tested by using it (worked):")
        lines += [f"- {f}" for f in rep["flows"][:10]]
    if rep.get("dialogs"):      # FLEEX_B18_DIALOGS_V1: dialog boxes the page showed; Fleex clicked OK
        lines.append("The page showed dialog box(es) while it was used (Fleex clicked OK on each, as a user would): "
                     + "; ".join(sorted(set(rep["dialogs"]))[:6]))
    if rep.get("notes"):      # FLEEX_SHOP_HONEST_V1: what was NOT tested is not listed as 'worked'
        lines.append("Not tested:")
        lines += [f"- {f}" for f in rep["notes"][:10]]
    if rep["requirements"]:
        # FLEEX_NO_FALSE_FOUND_V1: 'found' only means its words are on a page; with errors on the pages it is not confirmed
        found = "found in the page text, but NOT confirmed working (the pages have errors)" if fails else "found"
        lines.append("Requested features (looked for on the pages):")
        lines += [f"- {'confirmed (the browser saw no console or JavaScript errors)' if no_errors_req(x[0]) and x[1] else ('confirmed (the text is not on the pages)' if absent_phrases(x[0]) and not fails else found) if x[1] else 'NOT CONFIRMED'}: {x[0]}"
                  + ("" if x[1] else f" ({', '.join(x[2][:5])})" if absent_phrases(x[0]) or no_errors_req(x[0]) else f" (not on any page: {', '.join(x[2][:5])})") for x in rep["requirements"]]
    if rep.get("looks_only"):
        lines.append("Not checked here (about colours or looks; reading the page text cannot show them, so look at the pages yourself):")
        lines += [f"- {r}" for r in rep["looks_only"]]
    slow = [f"{r} ({l}): {', '.join(n)}" for r, l, ms, n in rep["ready"] if n]
    if slow:
        lines.append("Did not fully settle: " + "; ".join(slow[:5]))
    return "\n".join(lines)


# ----------------------------------------------------------------------------------------------------------------
# 3. repair loop
# ----------------------------------------------------------------------------------------------------------------
def _site_files(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix.lower() in (".html", ".htm", ".css", ".js", ".mjs", ".json") and p.stat().st_size < 400_000 \
                and not (set(p.relative_to(root).parts) & {"node_modules", ".git", "backups"}):
            try:
                out[str(p.relative_to(root)).replace("\\", "/")] = p.read_text("utf-8", errors="replace")
            except Exception:
                pass
    return out


def problems_by_file(rep, files: dict, focus=()) -> dict:
    """{file: [problem texts]} for the hard problems. Missing requested features are only sent when nothing hard is left,
    to the page whose name matches the feature ('catalog' -> catalog.html), else to a focus page, else the main page."""
    out = {}
    css = [f for f in files if f.endswith(".css")]
    for p in rep["problems"]:
        if p["level"] != "fail" and not _serious_warn(p):
            continue
        if p.get("later"):   # FLEEX_NO_FALSE_SERVER_REPAIR_V1: the project's own server is tested on a copy afterwards; no page can fix this
            continue
        named = p["files"] or [p["page"]]
        if "JavaScript error" in p["text"] and any(f != p["page"] and f.endswith((".js", ".mjs")) and f in files for f in named):
            named = [f for f in named if f != p["page"]]     # the error is in one of the project's scripts: the page cannot fix it
        for f in named:
            targets = css if f == "*.css" else [f]
            for t in targets:
                if t in files:
                    out.setdefault(t, [])
                    if p["text"] not in out[t]:
                        out[t].append(p["text"])
    missing = [x[0] for x in rep["requirements"] if not x[1] and x[3] == 0]   # clearly absent: none of its words on any page
    if missing and rep["pages"] and not out:
        focus_pages = [f for f in focus if f in rep["pages"]]
        for need in missing:
            words = _words(need)
            page = next((pg for pg in rep["pages"] if _words(Path(pg).stem.replace("-", " ").replace("_", " ")) & words), None) \
                or (focus_pages[0] if focus_pages else rep["pages"][0])
            out.setdefault(page, []).append("This requested feature is not visible on the page yet; add it: " + need)
    return out


# ----------------------------------------------------------------------------------------------------------------
# FLEEX_OWN_SERVER_CHECK_V1: the browser check uses Fleex's own simple server, so a project's server.py was never really
# run. This starts a throw-away COPY of the project with fake settings and sends GET requests only: pages must load, and
# private files must stay private. The real config.json is never copied, and no order or message leaves this computer (the one test order goes to the copy, whose outgoing connections are blocked).
# ----------------------------------------------------------------------------------------------------------------
SERVER_SIGNS = re.compile(r"http\.server|socketserver|HTTPServer|Flask\(|FastAPI\(|uvicorn\.run", re.I)
SERVER_NAMES = ("server.py", "app.py", "main.py")
SERVER_START_WAIT = 10        # seconds the copy may take to start
_PROBE = "FLEEX-PROBE-NOT-A-REAL-SECRET"
_COPY_SKIP_DIRS = {"node_modules", ".git", "__pycache__", "venv", ".venv", "backups", "dist", "build"}
_COPY_SKIP_FILES = {"config.json", ".env", ".env.local"}


def _scrub_file(n: str) -> bool:
    """FLEEX_SECRET_FILES_V1 (2026-11-17): the shared secret-file rule (fleex_task.secret_file), but only for settings and key files:
    a code file called credentials.py or tokens.js is the site's own module and the copy needs it."""
    import fleex_task
    return n in _COPY_SKIP_FILES or (fleex_task.secret_file(n) and Path(n).suffix.lower() not in fleex_task.CODE_EXT - {".json", ".yml", ".yaml", ".toml"})


def find_own_server(root) -> str:
    """The project's own Python server file ('' when it has none)."""
    for name in SERVER_NAMES:
        p = Path(root) / name
        try:
            if p.is_file() and SERVER_SIGNS.search(p.read_text("utf-8", errors="replace")):
                return name
        except OSError:
            pass
    return ""


def _fake_settings(root: Path, box: Path) -> None:
    """A config.json with the same names as config.example.json, and no real value in it. FLEEX_COPY_ISOLATED_V1 (2026-11-17, B14): every
    other settings .json the copy skipped (secret_file) gets the same treatment, from its <name>.example.json when there is one."""
    def fake(v):
        if isinstance(v, dict):
            return {k: fake(x) for k, x in v.items()}
        if isinstance(v, list):
            return [fake(x) for x in v]
        return _PROBE if isinstance(v, str) else v
    def blank(v):       # a real file's shape only: every string a probe, every number 0
        if isinstance(v, dict):
            return {k: blank(x) for k, x in v.items()}
        if isinstance(v, list):
            return [blank(x) for x in v]
        return _PROBE if isinstance(v, str) else (0 if isinstance(v, (int, float)) and not isinstance(v, bool) else v)
    def make(example: Path, dest: Path, probe: bool, real: Path = None) -> None:
        data = None
        for src, fn in ((example, fake), (real, blank)):      # the example's names, else the names of the real file (no value is kept)
            try:
                if src is not None and data is None:
                    data = fn(json.loads(src.read_text("utf-8")))
            except (OSError, ValueError):
                pass
        data = data if isinstance(data, dict) else {}
        if probe:
            data.setdefault("fleex_probe", _PROBE)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(data), "utf-8")
    make(root / "config.example.json", box / "config.json", True)      # as before: the example's names only (no example = fleex_probe alone)
    import fleex_task
    for dirpath, dirnames, names in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _COPY_SKIP_DIRS and not _is_link(Path(dirpath) / d)]
        for n in names:
            p = Path(dirpath) / n
            if p.suffix.lower() == ".json" and p != root / "config.json" and not n.lower().endswith(".example.json") and _scrub_file(n) \
                    and fleex_task.secret_file(n) and not _is_link(p):
                make(p.with_name(p.stem + ".example.json"), box / p.relative_to(root), False, p)


def _is_link(p) -> bool:
    """A symlink or a Windows junction / reparse point (file or folder): the copy never follows these (fleex_task.is_link)."""
    import fleex_task
    return fleex_task.is_link(p)


def _copy_project(root: Path, box: Path) -> None:
    def skip(folder, names):
        out = []
        for n in names:
            p = Path(folder) / n
            try:
                if _is_link(p):      # FLEEX_NO_LINKS_V1 (2026-11-17): symlinks and junctions are never copied
                    out.append(n)
                elif p.is_dir():
                    if n in _COPY_SKIP_DIRS:
                        out.append(n)
                elif _scrub_file(n) or p.stat().st_size > 2_000_000:
                    out.append(n)
            except OSError:
                out.append(n)
        return out
    shutil.copytree(root, box, ignore=skip)


_OUTBOUND = []        # hosts the copy of the server tried to reach (only a sink answered), see check_own_server
_OUTBOUND_CODE = re.compile(r"\b(smtplib|ftplib|http\.client|aiohttp|urllib3|websockets?|socket\.(socket|create_connection)|subprocess|os\.system)\b")
# FLEEX_COPY_ISOLATED_V1 (2026-11-17, B14): names whose value the copy never gets (KEY, TOKEN, SECRET, PASSWORD, PASS, PWD, URI as a word, and the usual
# connection settings); the name stays with a probe as value, so the copy still starts and a leak of it is noticed
_SECRET_ENV = re.compile(r"token|secret|pass|pwd|key|chat_?id|webhook|(?:^|[^a-z0-9])uri(?:$|[^a-z0-9])|^database_url$|^smtp_|^mongo|^redis_url$", re.I)


class _Sink(socketserver.StreamRequestHandler):
    """Stands in for the internet while the copy runs: notes the host asked for and refuses."""
    def handle(self):
        try:
            parts = self.rfile.readline(4096).decode("latin-1").split()
            target = parts[1] if len(parts) > 1 else ""
            host = target.rsplit(":", 1)[0] if parts and parts[0].upper() == "CONNECT" else (urllib.parse.urlparse(target).hostname or target)
            _OUTBOUND.append(host or "?")
            self.wfile.write(b"HTTP/1.0 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        except OSError:
            pass


def _copy_py_files(box: Path):
    return [p for p in box.rglob("*.py") if not (set(p.relative_to(box).parts) & _COPY_SKIP_DIRS)]


def _raw_get(port: int, path: str) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(f"GET {urllib.parse.quote(path)} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        data = b""
        try:
            while len(data) < 3_000_000:
                c = s.recv(65536)
                if not c:
                    break
                data += c
        except OSError:
            pass
    return data


def _status(raw: bytes):
    m = re.match(rb"HTTP/\d(?:\.\d)? (\d{3})", raw)
    return int(m.group(1)) if m else None


def _describe(raw: bytes) -> str:
    if not raw:
        return "the server closed the connection without answering"
    if _status(raw) is None:
        return ("the answer is not valid HTTP: it does not start with a status line (headers were sent before "
                f"send_response?). It starts with: {raw[:60].decode('utf-8', 'replace')!r}")
    return f"status {_status(raw)}"


def _blocks_inline(raw: bytes) -> bool:
    m = re.search(rb"(?im)^content-security-policy:\s*(.+)$", raw[:6000])
    if not m:
        return False
    policy = m.group(1).decode("utf-8", "replace").lower()
    rule = re.search(r"script-src[^;]*", policy) or re.search(r"default-src[^;]*", policy)
    return bool(rule) and "'unsafe-inline'" not in rule.group(0) and "nonce-" not in rule.group(0) and "sha256-" not in rule.group(0)


_WANTED_TYPE = {".html": "text/html", ".htm": "text/html", ".css": "text/css", ".js": "javascript", ".mjs": "javascript"}
_BROWSER_FINDING = re.compile(r"JavaScript error|loads '|looks empty|could not be opened|stays empty|Shop test|nothing saved|did not (save|raise|remove)|shows an error|opens off-screen|project's own server answers")
_NOT_TESTED = re.compile(r"NOT tested|not tested|could not finish", re.I)      # FLEEX_COPY_REPORT_V1: warnings that say a part was not tested


def _wrong_type(rel: str, raw: bytes) -> str:
    """FLEEX_REAL_SERVER_CHECK_V1: without the right Content-Type a browser shows a page as plain text and refuses a script."""
    want = _WANTED_TYPE.get(Path(rel).suffix.lower())
    if not want:
        return ""
    m = re.search(rb"(?im)^content-type:\s*([^\r\n;]+)", raw[:6000])
    got = m.group(1).decode("utf-8", "replace").strip() if m else ""
    return "" if want in got.lower() else (got or "no Content-Type at all")


def _browser_on_server(box: Path, port: int, out: dict, shots=(), live=False) -> None:
    """Open the pages through the copy of the project's own server: this is what a visitor gets. Anything but GET is answered by
    Fleex (guard_request), except (live) the shop test's one order POST to the copy, whose outgoing connections are blocked.
    out["elsewhere"]: problem -> the file to repair (None: report only)."""
    rep = inspect_site(box, real_server=f"http://127.0.0.1:{port}/", shots=list(shots), live_order=live)
    out["flows"] = rep.get("flows", [])       # FLEEX_FLOW_TEST_V1: what worked when used on the real server
    out["shots"] = rep.get("shots", [])       # FLEEX_LOOK_CHECKS_V1: screenshots of these pages, with the real products in them
    out["browser_ran"], out["shop"] = True, rep.get("shop")      # FLEEX_COPY_REPORT_V1: what the report may claim
    out["not_tested"] = list(dict.fromkeys(rep.get("notes", []) + [p["text"] for p in rep["problems"] if p["level"] == "warn" and _NOT_TESTED.search(p["text"])]))
    styles = []
    for p in rep["problems"]:
        text = p["text"]
        if "Content Security Policy" in text:
            if "style" in text.lower() and p["page"] not in styles:
                styles.append(p["page"])
        elif _BROWSER_FINDING.search(text) and p["level"] == "fail":
            line = "On the real server: " + text
            if line not in out["problems"]:
                out["problems"].append(line)
                out["elsewhere"][line] = next((f for f in p["files"] if "*" not in f), None)
                out.setdefault("files", {})[line] = [f for f in p["files"] if "*" not in f]
    if styles:
        line = (f"The Content-Security-Policy blocks style=\"...\" attributes on {', '.join(styles[:6])}. Keep the policy: move those styles "
                "into the stylesheet as classes.")
        out["problems"].append(line)
        out["elsewhere"][line] = None


def check_own_server(root, name: str = "", shots=()) -> dict:
    """{"ran", "note", "problems": [...], "checked": n, "elsewhere": {...}}. Start a copy of the project's server, look at what it
    really sends, then open its pages in a real browser."""
    root = Path(root)
    name = name or find_own_server(root)
    out = {"ran": False, "note": "", "problems": [], "checked": 0, "elsewhere": {}, "probed": [], "live": False, "browser_ran": False,
           "browser_skip": "", "shop": None, "not_tested": []}      # FLEEX_COPY_REPORT_V1: the facts the report is built from
    if not name:
        out["note"] = "the project has no Python server"
        return out
    text = (root / name).read_text("utf-8", errors="replace")
    if re.search(r"0\.0\.0\.0|\(\s*['\"]{2}\s*,\s*\w", text):
        out["problems"].append(f"{name} listens on all network interfaces: use 127.0.0.1 only.")
    tmp = Path(tempfile.mkdtemp(prefix="fleex_servercheck_"))
    box = tmp / "site"
    proc, sink, live = None, None, False
    try:
        _copy_project(root, box)
        _fake_settings(root, box)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        project_port = getattr(S, "PROJECT_PORT", 9000)
        patched, n1 = re.subn(r"(?m)^(\s*PORT\s*=\s*)\d+", rf"\g<1>{port}", text)
        patched, n2 = re.subn(rf"\b{project_port}\b", str(port), patched)
        if not (n1 or n2 or "environ" in text):
            out["note"] = f"could not find which port {name} uses"
            return out
        (box / name).write_text(patched, "utf-8")
        env = {**os.environ, "PORT": str(port)}
        shop_pages = [p for p in _pages(box) if re.search(r"cart|basket|bag|checkout|order", Path(p).stem, re.I)]
        out["live"] = live = bool(shop_pages) and not any(_OUTBOUND_CODE.search(p.read_text("utf-8", errors="replace")) for p in _copy_py_files(box))
        # FLEEX_LIVE_ORDER_V1 + FLEEX_COPY_ISOLATED_V1 (2026-11-17, B14): the copy ALWAYS gets no internet (every proxy points at a sink) and
        # no real secret in its environment; "live" only decides whether the shop test's one order POST goes to the copy
        del _OUTBOUND[:]
        sink = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Sink)
        sink.daemon_threads = True
        threading.Thread(target=sink.serve_forever, daemon=True).start()
        proxy = f"http://127.0.0.1:{sink.server_address[1]}"
        for k in list(env):
            if k.lower() == "no_proxy":
                del env[k]
            elif k.upper() != "PORT" and _SECRET_ENV.search(k):
                env[k] = _PROBE
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            env[k] = env[k.lower()] = proxy
        log = open(tmp / "server.log", "wb")
        try:
            proc = subprocess.Popen([sys.executable, name], cwd=str(box), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    env=env,
                                    **({"creationflags": 0x08000000} if sys.platform == "win32" else {}))
        finally:
            log.close()
        end = time.monotonic() + SERVER_START_WAIT
        up = False
        while time.monotonic() < end and proc.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                up = True
                break
            except OSError:
                time.sleep(0.2)
        if not up:
            tail = (tmp / "server.log").read_bytes()[-400:].decode("utf-8", "replace")
            out["ran"] = True
            out["problems"].append(f"{name} did not start: {tail or 'no error text'}")
            return out
        out["ran"] = True
        pages = _pages(box)
        assets = [str(p.relative_to(box)).replace("\\", "/") for p in sorted(box.rglob("*"))
                  if p.suffix.lower() in (".css", ".js", ".mjs") and not (set(p.relative_to(box).parts) & _COPY_SKIP_DIRS)][:4]
        assets += [str(p.relative_to(box)).replace("\\", "/") for p in sorted((box / "data").glob("*.json"))][:2] if (box / "data").is_dir() else []
        inline, types = [], []
        for rel in pages + assets:
            try:
                raw = _raw_get(port, "/" + rel)
            except OSError as exc:
                raw = b""
                logging.info("own server check: %s: %s", rel, exc)
            out["checked"] += 1
            if _status(raw) != 200:
                out["problems"].append(f"{name}: GET /{rel} does not work on the real server: {_describe(raw)}.")
            else:
                if _wrong_type(rel, raw):
                    types.append(f"{rel} ({_wrong_type(rel, raw)})")
                if rel in pages and _blocks_inline(raw):
                    body = (box / rel).read_text("utf-8", errors="replace")
                    if re.search(r"<script\b(?![^>]*\bsrc=)[^>]*>\s*\S", body, re.I):
                        inline.append(rel)
            if proc.poll() is not None:
                out["problems"].append(f"{name} crashed while answering GET /{rel}.")
                return out
        served = not [p for p in out["problems"] if "listens on all network interfaces" not in p] and not types     # FLEEX_COPY_REPORT_V1 (B2): that static note alone must not skip the browser run
        if types:
            out["problems"].append(f"{name} sends the wrong Content-Type, so browsers show pages as plain text and refuse scripts: "
                                   f"{', '.join(types[:6])}. Send the right one for every file, e.g. self.send_header('Content-type', "
                                   "self.guess_type(path)), or let SimpleHTTPRequestHandler serve the files.")
        if inline:
            line = (f"{name}: the Content-Security-Policy blocks the inline scripts of {', '.join(inline[:6])}, so they will not "
                    "run on the real server. Keep the policy: move those scripts, unchanged, into external .js files.")
            out["problems"].append(line)
            out["elsewhere"][line] = None      # the pages and new script files must change together: a job for the planner
        for rel in ("config.json", name, "FLEEX.md"):
            if not (box / rel).exists():
                continue
            out["probed"].append(rel)      # FLEEX_COPY_REPORT_V1 (B21): the report names the files that were really asked for
            try:
                raw = _raw_get(port, "/" + rel)
            except OSError:
                continue
            start = (box / rel).read_bytes()[:200].strip()
            if _status(raw) == 200 or _PROBE.encode() in raw or (start and start in raw):
                out["problems"].append(f"{name}: anyone can download {rel}: it must never be served (secrets or source code). "
                                       "Block it by exact name, whatever its file type.")
        if served and pages and proc.poll() is None:
            _browser_on_server(box, port, out, shots, live)
        else:
            out["browser_skip"] = ("the copy already had problems (above)" if not served else "the project has no page" if not pages else "the copy stopped")
    except OSError as exc:
        out["note"] = f"the copy could not be run ({str(exc)[:150]})"
    finally:
        if sink is not None:
            try:
                sink.shutdown()
                sink.server_close()
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
            else:
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
    return out


def size_to_keep(rel: str, text: str) -> int:
    """What a rewrite must roughly keep. Inline scripts and styles do not count in a page: moving them out is a normal change."""
    if not rel.lower().endswith((".html", ".htm")):
        return len(text)
    return len(re.sub(r"<(script|style)\b(?![^>]*\bsrc=)[^>]*>.*?</\1\s*>", "", text, flags=re.I | re.S))


SITE_REPAIR_CONTEXT = 18000   # FLEEX_SMALL_PROMPTS_V2: other files shown in full during a repair; the rest as outlines


def _repair_others(rel: str, files: dict) -> dict:
    """The other files, least useful first: _build_context shows the LAST ones in full. The files this one loads come last."""
    body = files.get(rel, "")
    near = lambda name: name in body or Path(name).name in body
    code = lambda name: name.endswith((".js", ".mjs", ".ts", ".json"))
    names = sorted((k for k in files if k != rel), key=lambda k: (near(k), code(k), k))
    return {k: files[k] for k in names}


SITE_REPAIR_FILES = 6       # files one repair round sends to the coder


def repair(root: Path, request: str, plan: dict, todo: dict, model: str, say, notes: list = None) -> list:
    """The coder repairs each file that has problems with exact edits (seeing the other files' outlines); a version with a
    syntax error is not used. notes (optional) collects why a repair was not used, for the report."""
    notes = notes if notes is not None else []
    files = _site_files(root)
    purposes = {str((f or {}).get("path", "")): str((f or {}).get("purpose", "")) for f in (plan or {}).get("files", []) if isinstance(f, dict)}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    fixed = []
    import fleex_task
    for rel, probs in list(todo.items())[:SITE_REPAIR_FILES]:
        if S.R.cancel.is_set() or rel not in files or fleex_task.job_halted():      # FLEEX_JOB_JOURNAL_V1: a halted job writes nothing more
            continue
        why = fleex_task.scope_refusal(root, rel)      # FLEEX_APPROVED_SCOPE_V1: only the approved files, in the approved version
        if why:
            notes.append(why)
            continue
        say(f"Coder ({model}) is repairing {rel}: {probs[0][:70]}")
        task = ("A check of the finished site in a real browser found these problems; fix them all, keep everything that "
                "already works:\n- " + "\n- ".join(probs))
        try:
            # FLEEX_EDITS_ALWAYS_V1: exact edits for every file (a whole new copy of a small file lost half its code)
            code, edits, skipped = S.edit_file(rel, files[rel], task, model, context=f"Project request:\n{request[:3000]}"
                                               + (f"\nWhat {rel} is for: {purposes[rel][:300]}" if purposes.get(rel) else ""), files=files, say=say)
            if not edits:
                notes.append(f"{rel}: the coder returned the file unchanged (no exact edits it could make"
                             + (f": {'; '.join(skipped[:2])[:160]}" if skipped else "") + "), so it was NOT repaired")
                continue
        except Exception as exc:
            logging.info("site repair of %s failed: %s", rel, exc)
            notes.append(f"{rel}: the repair failed ({str(exc)[:100]})")
            continue
        # FLEEX_REPAIR_REPORT_V1: a repair that is not used is reported, never dropped silently
        if not code.strip():
            notes.append(f"{rel}: the coder returned nothing, so it was NOT repaired")
            continue
        if code.strip() == files[rel].strip():
            notes.append(f"{rel}: the coder returned the file unchanged, so it was NOT repaired")
            continue
        err = S._build_syntax(root / rel, code)
        if err:
            notes.append(f"{rel}: the coder's repair had a syntax error ({str(err)[:100]}), so it was NOT used")
            continue
        if len(files[rel]) > 2000 and len(code) < size_to_keep(rel, files[rel]) * 0.5 and not S.moved_out(rel, files[rel], code, files, task):
            logging.info("site repair of %s refused: it would shrink from %d to %d characters", rel, len(files[rel]), len(code))
            notes.append(f"{rel}: the coder's repair was less than half the old size, so it was NOT used")
            continue
        why = fleex_task.scope_refusal(root, rel)
        if why:
            notes.append(why)
            continue
        if fleex_task.job_active():      # FLEEX_JOB_JOURNAL_V1: the job's record keeps the backup and the write (text mode, as before)
            done, why = fleex_task.journal_write(root, rel, code, None, "site_repair")
            if not done:
                notes.append(why)
                continue
        else:
            bdir = S.BACKUP_DIR / f"verify_{stamp}" / Path(rel).parent
            bdir.mkdir(parents=True, exist_ok=True)
            (bdir / Path(rel).name).write_text(files[rel], "utf-8")
            tmp = (root / rel).with_name(f".{Path(rel).name}.fleex-tmp")
            tmp.write_text(code, "utf-8")
            os.replace(tmp, root / rel)
        fleex_task.scope_wrote(root, rel)
        files[rel] = code
        fixed.append(rel)
    return fixed


def verify_and_repair(root, request: str = "", plan=None, requirements=(), rounds: int = SITE_REPAIR_ROUNDS, say=None, focus=(),
                      allowed=None, owners_for=None):
    """Check -> repair -> check again, until PASS or the rounds are used up. Returns (report, repaired files, rounds used).
    allowed (optional): the only files that may be repaired (a job's own files); problems elsewhere are only reported.
    owners_for (optional, FLEEX_JOB_SCOPE_V1): (page, problem) -> the job's changed scripts / stylesheets that page runs; a new problem on
    a page that is not allowed goes to the first of those that is."""
    say = say or S._say
    rep = inspect_site(root, requirements, shots=True, say=say, look_text=request + " " + " ".join(map(str, requirements)))
    all_fixed, used = [], 0
    model = None
    tried = {}      # file -> problems already sent to the coder: the same problem is not sent again (no endless loop)
    notes = []      # repairs that were not used, for the report
    while rep["verdict"] != "PASS" and used < rounds and not S.R.cancel.is_set():
        todo = problems_by_file(rep, _site_files(Path(root)), focus)
        if allowed is not None and owners_for:
            for f in [f for f in todo if f not in allowed]:
                for t in todo.pop(f):
                    to = next((o for o in owners_for(f, t) if o in allowed), None)
                    if to:
                        todo.setdefault(to, []).append(t)
        if allowed is not None:     # FLEEX_JOB_SCOPE_V1: 'change no other file' holds for repairs too
            todo = {f: p for f, p in todo.items() if f in allowed}
        for f in list(todo):
            fresh = [p for p in todo[f] if p not in tried.get(f, set())]
            if fresh:
                todo[f] = fresh
            else:
                del todo[f]
                logging.info("site repair: %s still has the same problem(s) after a repair; not sent again", f)
        todo = dict(list(todo.items())[:SITE_REPAIR_FILES])     # the rest waits for the next round (it was marked as tried and never sent)
        for f, probs in todo.items():
            tried.setdefault(f, set()).update(probs)
        if not todo:
            break
        model = model or S.pick_coder(S.qa.MODEL_NAME)
        fixed = repair(Path(root), request, plan, todo, model, say, notes)
        used += 1
        if not fixed:
            break
        all_fixed += [f for f in fixed if f not in all_fixed]
        rep = inspect_site(root, requirements, shots=True, say=say, look_text=request + " " + " ".join(map(str, requirements)))
    rep["repair_notes"] = notes
    if model:
        try:
            S._free_model(model)
        except Exception:
            pass
    return rep, all_fixed, used


# ----------------------------------------------------------------------------------------------------------------
# 4. tools
# ----------------------------------------------------------------------------------------------------------------
SITES = {}   # chat id -> {"root", "verdict", "stamp": newest file time at the last check, "nudged"}


def _newest(root: Path) -> float:
    try:
        return max((p.stat().st_mtime for p in Path(root).rglob("*") if p.is_file() and p.suffix.lower() in (".html", ".htm", ".css", ".js", ".mjs", ".json")), default=0.0)
    except Exception:
        return 0.0


def _remember(root, rep):
    SITES[str(S.R.cid)] = {"root": str(root), "verdict": rep["verdict"], "stamp": _newest(Path(root)), "nudged": False}
    ev = S.R.q
    if ev is not None:
        icon = {"PASS": "✅", "PARTIAL": "⚠️", "FAIL": "❌"}[rep["verdict"]]
        fails = [p for p in rep["problems"] if p["level"] == "fail"]
        ev.put({"type": "info", "text": f"{icon} Website check: {rep['verdict']} ({pages_done(rep) if rep.get('stopped') else len(rep['pages'])} page(s)"
                                        + (f" of {len(rep['pages'])}, stopped" if rep.get("stopped") else "") + ", computer + phone, "
                                        f"{rep['clicks']} click(s), {rep['forms']} form(s))" + (f". Still failing: {fails[0]['text']}" if fails else "")})


def verify_site(folder: str, requirements: str = "") -> str:
    """CHECK a website folder in a real browser and get an honest PASS / PARTIAL / FAIL: every page on a computer and a
    phone screen, JavaScript errors, missing files, broken links, sideways scrolling on phones, every button clicked and
    every form filled and sent, and the requested features looked for. It changes nothing. requirements: the requested
    features separated by ';' (empty = the ones from the build). Call it after you fix a website, and report its result."""
    root = S.qa.clean_path(folder)
    if root.is_file():
        root = root.parent
    if not root.is_dir():
        return f"Folder not found: '{root}'"
    reqs = [r.strip() for r in (requirements or "").split(";") if r.strip()]
    if not reqs:
        plan = (getattr(S, "_LAST_PLAN", {}) or {}).get("plan") or {}
        reqs = [str(x) for x in (plan.get("requirements") or [])][:15]
    rep = inspect_site(root, reqs, shots=True, say=S._say)
    _remember(root, rep)
    return summary(rep) + "".join(f"\n[[image:{s}]]" for s in rep["shots"][:2])


def wrap_build(func):
    """build_project, then the real check and repair loop; the result says PASS / PARTIAL / FAIL from the checks."""
    def run(request: str, folder: str, style: str = "") -> str:
        result = func(request=request, folder=folder, style=style)
        m = re.search(r"^Built '[^']*' in (.+?) with ", result, re.M)
        if not m or S.R.cancel.is_set():
            return result
        root = Path(m.group(1))
        plan = (getattr(S, "_LAST_PLAN", {}) or {}).get("plan") or {}
        reqs = [str(x).strip()[:160] for x in (plan.get("requirements") or []) if str(x).strip()][:15]
        S._say("Checking the finished site in a real browser (every page, computer and phone, buttons and forms)")
        try:
            rep, fixed, used = verify_and_repair(root, request, plan, reqs)
        except Exception as exc:
            logging.info("site verification failed: %s", exc)
            return result + f"\n\nWEBSITE CHECK: could not run ({str(exc)[:200]}). Do not say the site is verified."
        _remember(root, rep)
        result = re.sub(r"\n\nNext: the previews above were already taken\..*\Z", "", result, flags=re.S)
        verdict = rep["verdict"]
        tail = {"PASS": "The site passed every check. Tell the user what was built and how to run it, and that it was checked "
                        "in a real browser on a computer and a phone screen.",
                "PARTIAL": "The site works but not everything was confirmed (see the warnings and features above). Tell the user "
                           "plainly what is not confirmed yet; do not call it finished.",
                "FAIL": "The site still FAILS the checks listed above. Do NOT tell the user it is finished or working. Tell them "
                        "exactly what still fails. You may call fix_code on the folder with these exact problems and then "
                        "verify_site again."}[verdict]
        return (result + "\n\n" + summary(rep, used) + (f"\nRepaired automatically: {', '.join(fixed)}." if fixed else "")
                + f"\n\nNext: {tail}" + "".join(f"\n[[image:{s}]]" for s in rep["shots"][:2]))
    run._fleex_site = True
    return run


def site_needs_recheck():
    """A site checked in this chat whose files changed after its last check (or was never re-checked after a FAIL)."""
    s = SITES.get(str(S.R.cid))
    if not s or s["nudged"]:
        return None
    if _newest(Path(s["root"])) > s["stamp"] + 0.5:
        return s
    return None


def recheck_prompt(s) -> str:
    s["nudged"] = True
    return (f"You changed files of the website in {s['root']} after its last check ({s['verdict']}). Before you finish, call "
            "verify_site on that folder and report its result honestly (PASS, PARTIAL or FAIL, and what still fails).")


# ----------------------------------------------------------------------------------------------------------------
# 5. preview_page: the same tool, but it waits until the page is ready (instead of a fixed 800 ms)
# ----------------------------------------------------------------------------------------------------------------
def preview_page_ready(target: str, question: str = "", mobile: bool = False, click: str = "") -> str:
    url, problem = S._preview_url(target)
    if problem:
        return problem
    local_srv = None
    own = find_own_server(url.parent) if isinstance(url, Path) else ""
    if isinstance(url, Path):
        try:
            local_srv, base = S._serve_folder(url.parent)
            url = base + urllib.parse.quote(url.name)
        except Exception as exc:
            url = url.as_uri()
            logging.info("preview: no temporary server (%s), opening the file directly", exc)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "preview_page needs Playwright: run  pip install playwright  (it uses Microsoft Edge, nothing else to download)."
    errors, blocked, shots, ready = [], set(), [], {}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    S._say("Opening the page in a hidden browser")
    try:
        with sync_playwright() as pw:
            browser = S._launch(pw)
            try:
                width = S.PREVIEW_MOBILE_WIDTH if mobile else S.PREVIEW_WIDTH
                view_h = 844 if mobile else 800
                ctx = browser.new_context(viewport={"width": width, "height": view_h}, device_scale_factor=1,
                                          is_mobile=bool(mobile), has_touch=bool(mobile), service_workers="block")   # FLEEX_GUARD_ONE_V1 (B15)
                page = ctx.new_page()
                site_port = urllib.parse.urlparse(str(url)).port if str(url).startswith("http") else None

                def route(r):
                    u = r.request.url
                    if u.startswith("file:"):
                        return r.continue_()
                    if (r.request.method or "GET").upper() not in _SAFE_METHODS or _is_local_host(urllib.parse.urlparse(u).hostname):
                        return guard_request(r, "", None, S.PREVIEW_ALLOW_WEB, site_port)   # sends nothing real; fake 'ok' answer
                    if S.PREVIEW_ALLOW_WEB and r.request.resource_type in ("stylesheet", "font", "image", "script", "media"):
                        return r.continue_()
                    blocked.add(urllib.parse.urlparse(u).netloc or u[:60])
                    return r.abort()

                ctx.route("**/*", route)
                page.on("console", lambda m: errors.append(f"console {m.type}: {m.text}"[:300]) if m.type in ("error", "warning") and "Failed to load resource" not in m.text else None)
                page.on("pageerror", lambda e: errors.append(f"JavaScript error: {e}"[:300]))
                page.on("requestfailed", lambda r: errors.append(f"could not load {r.url[-80:]} ({r.failure})"[:300])
                        if urllib.parse.urlparse(r.url).netloc not in blocked else None)
                def on_response(r):
                    if r.status >= 400 and urllib.parse.urlparse(r.url).hostname in ("localhost", "127.0.0.1"):
                        if own and r.request.resource_type in ("fetch", "xhr"):
                            errors.append(f"not in this preview: the project's own server answers this ({r.status}): {r.url[-80:]}"[:300])
                        else:
                            errors.append(f"missing file ({r.status}): {r.url[-80:]}"[:300])

                page.on("response", on_response)
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
                ready = wait_ready(page)
                for label in [c.strip() for c in (click or "").split("|") if c.strip()][:5]:
                    try:
                        page.get_by_text(label, exact=False).first.click(timeout=4000)
                        wait_ready(page, 3000)
                        errors.append(f"(clicked '{label}')")
                    except Exception as exc:
                        errors.append(f"could not click '{label}': {str(exc).splitlines()[0][:120]}")
                height = page.evaluate("() => Math.max(document.body ? document.body.scrollHeight : 0, document.documentElement.scrollHeight)") or view_h
                tops = list(range(0, int(height), view_h))[:S.PREVIEW_MAX_SHOTS]
                for i, top in enumerate(tops or [0]):
                    page.evaluate(f"window.scrollTo(0, {top})")
                    try:   # pictures that only start loading when scrolled to (loading=lazy) get their chance
                        page.evaluate(_JS_IMAGES, 2000)
                        page.evaluate(_JS_STABLE, 1500)
                    except Exception:
                        page.wait_for_timeout(250)
                    name = f"preview_{stamp}_{'phone' if mobile else 'desktop'}_{i + 1}.png"
                    page.screenshot(path=str(S.GALLERY / name))
                    shots.append(name)
            finally:
                browser.close()
    except Exception as exc:
        return f"Could not open the page: {str(exc)[:300]}"
    finally:
        if local_srv is not None:
            local_srv.shutdown()
            local_srv.server_close()
    model = S.pick_vision(S.R.model or S.qa.MODEL_NAME)
    seen = "(no vision model installed, so only the browser messages are reported)"
    if model:
        S._say(f"{model} is looking at the page ({len(shots)} screenshot(s))")
        ask = ("These are screenshots of a web page, from top to bottom" + (" on a phone-sized screen" if mobile else "") + ". "
               "Describe the layout and design, and list every visual problem: broken or missing pictures, overlapping or cut-off "
               "text, things outside the screen, unreadable colours, empty areas, elements that look unfinished or out of place. "
               + (f"Also check: {question}" if question else ""))
        try:
            imgs = [(S.GALLERY / s).read_bytes() for s in shots]
            resp = S._vision_chat(model, ask, imgs)
            seen = S.THINK.sub("", resp["message"]["content"]).strip()
        except Exception as exc:
            seen = f"(the vision model failed: {str(exc)[:150]})"
    real_errors = [e for e in errors if not e.startswith("(clicked")]
    logging.info("preview_page: %s, ready after %d ms, %d shot(s), %d browser message(s)", str(url)[:120], ready.get("ms", 0), len(shots), len(real_errors))
    served = (" (served from a temporary local server, like a real website; note: opening the .html file directly in a "
              "browser blocks 'type=module' scripts, so the site must be served, e.g. by the project's server)") if local_srv else ""
    settle = (f"Page ready after {ready.get('ms', 0) / 1000:.1f} s" + (f" (not fully settled: {', '.join(ready['notes'])})" if ready.get("notes") else "")) if ready else ""
    return (f"Preview of {url}{served} ({'phone' if mobile else 'desktop'}, {len(shots)} screenshot(s) shown to the user). {settle}\n"
            f"Browser messages: {'; '.join(errors[:15]) if errors else 'none - no JavaScript errors and no missing files'}\n"
            + (f"Blocked internet resources (not loaded on purpose): {', '.join(sorted(blocked))[:300]}\n" if blocked else "")
            + (f"This preview does not start the project's own server ({own}), so empty parts that its API would fill are not a fault.\n" if own else "")
            + f"What the page looks like (seen by {model}): {seen}\n"
            + "(A preview is not a test: for a website, verify_site checks every page, button and form and gives PASS/PARTIAL/FAIL.)\n"
            + "".join(f"\n[[image:{s}]]" for s in shots))


def install(server):
    """Wire the website checks into the server (called by fleex_core.install)."""
    global S
    S = server
    from langchain_core.tools import StructuredTool
    for i, t in enumerate(server.AGENT_TOOLS):
        if t.name == "build_project" and not getattr(t.func, "_fleex_site", False):
            server.AGENT_TOOLS[i] = t.model_copy(update={"func": wrap_build(t.func)})
    if not any(t.name == "verify_site" for t in server.AGENT_TOOLS):
        server.AGENT_TOOLS.append(StructuredTool.from_function(verify_site))
