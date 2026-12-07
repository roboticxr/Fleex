"""Website checks of Fleex in a REAL browser (Playwright + Chromium/Edge): page readiness, screenshots, clicks, forms,
missing files, phone layout, the repair loop and the final verdict.   Run:  python test_site.py
Runs on a temporary copy of the program; your data is never opened. The coding model is a stand-in (scripted)."""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

if os.environ.get("FLEEX_TEST_COPY") != "1":
    here = Path(__file__).resolve().parent
    box = Path(tempfile.mkdtemp(prefix="fleex_sitetest_"))
    for n in ("server.py", "qwen_agent.py", "fleex_core.py", "fleex_site.py", "fleex_task.py", "fleex_catalog.py", "fleex_legal.py", "fleex_watch.py", "index.html"):
        if (here / n).exists():
            shutil.copy2(here / n, box / n)
    if (here / "parts").is_dir():       # Fleex 2: the server's program is in parts/NN_name.py
        shutil.copytree(here / "parts", box / "parts", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(Path(__file__).resolve(), box / "test_site.py")
    code = subprocess.call([sys.executable, "-W", "ignore", str(box / "test_site.py")], cwd=str(box), env={**os.environ, "FLEEX_TEST_COPY": "1"})
    shutil.rmtree(box, ignore_errors=True)
    sys.exit(code)

sys.path.insert(0, str(Path(__file__).parent))
os.environ["OLLAMA_HOST"] = "http://127.0.0.1:9"
import server as s  # noqa: E402
import fleex_site as fs  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="fleex_sites_"))
s.GALLERY = TMP / "gallery"
s.GALLERY.mkdir()
s.BACKUP_DIR = TMP / "backups"
sys.modules["fleex_task"].JOBS_DIR = TMP / "jobs"      # P2.1: no test writes into the real Fleex 2\jobs
s.pick_vision = lambda m: None          # no vision model here: only the browser checks
s._free_model = lambda m: None
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS  " if ok else "FAIL  ") + name + (f"   [{detail}]" if detail and not ok else ""))


try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("NOT TESTED: Playwright is not installed (pip install playwright, then python -m playwright install chromium)")
    sys.exit(0)

# ---- 1. readiness: a page whose font, picture and content arrive late -----------------------------------------------
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\r"
       b"IDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\xa5\x9d\x8a\xb5\x00\x00\x00\x00IEND\xaeB`\x82")
SLOW = """<!doctype html><html lang=en><head><title>slow</title><style>
@font-face{font-family:Slow;src:url(/slow-font.woff2)} body{font-family:Slow,sans-serif}</style></head>
<body><h1>Shop</h1><img id=pic src="/slow.png" width=50 height=50>
<script>fetch('/products.json').then(r=>r.json()).then(d=>{const e=document.createElement('div');e.id='late';e.textContent=d.name;e.style.height='300px';document.body.append(e)})</script>
</body></html>"""
MOVING = """<!doctype html><html><head><title>m</title></head><body><div id=b style="height:10px">x</div>
<script>let h=10;setInterval(()=>{h+=7;document.getElementById('b').style.height=h+'px'},100)</script></body></html>"""


class Slow(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/slow-font"):
            time.sleep(1.5)
            body, ctype = b"\x00" * 64, "font/woff2"
        elif self.path.startswith("/slow.png"):
            time.sleep(1.2)
            body, ctype = PNG, "image/png"
        elif self.path.startswith("/products.json"):
            time.sleep(2.5)
            body, ctype = b'{"name": "Products loaded"}', "application/json"
        elif self.path.startswith("/moving"):
            body, ctype = MOVING.encode(), "text/html"
        else:
            body, ctype = SLOW.encode(), "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_port}/"
with sync_playwright() as pw:
    b = s._launch(pw)
    pg = b.new_page()
    pg.goto(url, wait_until="load")
    pg.wait_for_timeout(800)                     # what preview_page did before
    old_way = pg.evaluate("() => !!document.getElementById('late')")
    pg2 = b.new_page()
    t0 = time.monotonic()
    pg2.goto(url, wait_until="domcontentloaded")
    r = fs.wait_ready(pg2)
    state = pg2.evaluate("() => [!!document.getElementById('late'), document.getElementById('pic').complete, document.fonts.status]")
    check("before: a screenshot 800 ms after load misses content the page fetches", old_way is False)
    check("wait_ready waits for the fetched content, the picture and the web font", state[0] and state[1] and state[2] == "loaded", str((state, r)))
    check("... and does not wait longer than needed", time.monotonic() - t0 < 8, f"{time.monotonic() - t0:.1f}s")
    pg3 = b.new_page()
    pg3.goto(url + "moving", wait_until="domcontentloaded")
    t0 = time.monotonic()
    r3 = fs.wait_ready(pg3, 6000)
    check("a page that never stops moving is still checked, within the time limit", time.monotonic() - t0 < 7.5 and "the layout kept moving" in r3["notes"], str(r3))
    b.close()
srv.shutdown()

# ---- 2. a good site and a broken site --------------------------------------------------------------------------------
CSS = "body{font-family:system-ui,sans-serif;margin:0} nav a{margin:0 8px} .card{padding:12px;border:1px solid #ddd;max-width:100%}\n"
NAV = '<nav><a href="index.html">Home</a><a href="about.html">About</a><a href="contact.html">Contact</a></nav>'
GOOD = {
    "index.html": f'<!doctype html><html lang="en"><head><meta name=viewport content="width=device-width"><title>Bloom Shop</title><link rel="stylesheet" href="style.css"></head><body>{NAV}<h1>Bloom flower shop</h1><div class=card><h2>Red roses bouquet</h2><p>RM 89</p><button id="add">Add to cart</button> Cart: <span id="count">0</span></div><script src="app.js"></script></body></html>',
    "about.html": f'<!doctype html><html lang="en"><head><meta name=viewport content="width=device-width"><title>About Bloom</title><link rel="stylesheet" href="style.css"></head><body>{NAV}<h1>About us</h1><p>Family florist in Kuala Lumpur since 1999, fresh flowers every morning.</p></body></html>',
    "contact.html": f'<!doctype html><html lang="en"><head><meta name=viewport content="width=device-width"><title>Contact Bloom</title><link rel="stylesheet" href="style.css"></head><body>{NAV}<h1>Contact</h1><form id="contact"><label>Email <input type="email" name="email" required></label><label>Message <textarea name="msg" required></textarea></label><button type="submit">Send message</button></form><p id="thanks" hidden>Thank you, we will reply soon.</p><script src="app.js"></script></body></html>',
    "style.css": CSS,
    "app.js": "const add=document.getElementById('add');if(add){let n=0;add.addEventListener('click',()=>{n++;document.getElementById('count').textContent=n})}\n"
              "const f=document.getElementById('contact');if(f){f.addEventListener('submit',e=>{e.preventDefault();document.getElementById('thanks').hidden=false})}\n",
}
BROKEN = dict(GOOD)
BROKEN["index.html"] = GOOD["index.html"].replace('href="style.css"', 'href="style.css"><link rel="stylesheet" href="theme.css"').replace(
    "</nav>", '<a href="menu.html">Menu</a></nav>')
BROKEN["style.css"] = CSS + ".banner{width:900px;height:20px;background:pink}\n"
BROKEN["about.html"] = GOOD["about.html"].replace("<h1>About us</h1>", "<h1>About us</h1><div class=banner></div>")
BROKEN["app.js"] = "let cart;const add=document.getElementById('add');if(add){add.addEventListener('click',()=>{cart.push(1);document.getElementById('count').textContent=cart.length})}\n" \
                   "const f=document.getElementById('contact');if(f){f.addEventListener('submit',e=>{e.preventDefault();document.getElementById('thanks').hidden=false})}\n"
REQS = ["Product cards with prices", "Add to cart button with a cart counter", "About page with the shop's story", "Contact form"]


def make(name, files):
    root = TMP / name
    root.mkdir()
    for rel, text in files.items():
        (root / rel).write_text(text, "utf-8")
    return root


good = make("good", GOOD)
rep = fs.inspect_site(good, REQS, shots=True)
check("a working 3-page site: PASS", rep["verdict"] == "PASS", fs.summary(rep))
check("... every page was opened on a computer and a phone screen", len(rep["checked"]) == 6)
check("... its button was clicked and its form was filled and sent", rep["clicks"] >= 1 and rep["forms"] == 1, f"{rep['clicks']} {rep['forms']}")
check("... every requested feature was found on the pages", all(x[1] for x in rep["requirements"]), str(rep["requirements"]))
check("... screenshots were taken after the page was ready", len(rep["shots"]) == 2 and all((s.GALLERY / x).stat().st_size > 1000 for x in rep["shots"]))
bad = make("bad", BROKEN)
rep = fs.inspect_site(bad, REQS)
texts = " | ".join(p["text"] for p in rep["problems"] if p["level"] == "fail")
check("a broken site: FAIL", rep["verdict"] == "FAIL")
check("... the missing stylesheet is found", "theme.css" in texts, texts)
check("... the broken link is found", "menu.html" in texts, texts)
check("... the JavaScript error when clicking 'Add to cart' is found", "clicking 'Add to cart' causes" in texts and "cart" in texts, texts)
check("... with the file and line it happened at (1.3.14)", "(at app.js line 1)" in texts, texts)
check("... the sideways scrolling on a phone is found", "scrolls sideways" in texts and "about.html" in texts, texts)
todo = fs.problems_by_file(rep, fs._site_files(bad))
check("... and each problem points at the file to repair", "app.js" in todo and "index.html" in todo and "style.css" in todo, str(list(todo)))

rep = fs.inspect_site(good, REQS + ["Online payment with Stripe checkout"])
x = [r for r in rep["requirements"] if r[0].startswith("Online payment")][0]
check("a requested feature that is not on the site is reported (PARTIAL, not PASS)", rep["verdict"] == "PARTIAL" and not x[1], str(x))
dead = make("dead", {"index.html": '<!doctype html><html lang=en><head><meta name=viewport content="width=device-width"><title>d</title></head><body><h1>Shop</h1><p>Some text here for the page.</p><button>Buy now</button></body></html>'})
rep = fs.inspect_site(dead, [])
nometa = make("nometa", {"index.html": '<!doctype html><html lang=en><head><title>d</title></head><body><h1>Shop</h1><p>Some text here for the page.</p></body></html>'})
rep2 = fs.inspect_site(nometa, [])
check("a page without a phone viewport tag FAILS on the phone check", rep2["verdict"] == "FAIL" and any("viewport" in p["text"] for p in rep2["problems"]))
posting = make("posting", {"index.html": '<!doctype html><html lang=en><head><meta name=viewport content="width=device-width"><title>p</title></head><body><h1>Order</h1><p>Order flowers here today.</p><form method="post" action="/api/order"><input name="email" type="email" required><button>Order</button></form></body></html>'})
rep3 = fs.inspect_site(posting, [])
check("a form that needs the project's own server is reported as not tested (PARTIAL), not as broken",
      rep3["verdict"] == "PARTIAL" and any("needs the project's own server" in p["text"] for p in rep3["problems"]), fs.summary(rep3))
hidden = make("hidden", {"index.html": '<!doctype html><html lang=en><head><meta name=viewport content="width=device-width"><title>h</title><style>@media (max-width:600px){.gal{display:none}}</style></head><body><h1>Studio</h1><p>Our work and more text here.</p><section class=gal><h2>Photo gallery</h2><p>Wedding portfolio pictures</p></section></body></html>'})
rep4 = fs.inspect_site(hidden, ["Photo gallery with wedding portfolio"])
check("desktop and phone are compared: a feature hidden on phones is reported",
      any("not on a phone screen" in p["text"] for p in rep4["problems"]), fs.summary(rep4))
check("a button that does nothing is reported (PARTIAL)", rep["verdict"] == "PARTIAL" and any("does nothing visible" in p["text"] for p in rep["problems"]))
# B18 (Phase 5b): confirm() / alert() dialogs are accepted (OK), count as a reaction, and their text is in the report
dlg = make("dlg", {"index.html": '<!doctype html><html lang=en><head><meta name=viewport content="width=device-width"><title>d</title></head><body><h1>Shop</h1><p id=o>Some text here for the page.</p>'
                   '<button onclick="alert(\'Saved to your list!\')">Save</button>'
                   '<button onclick="if(confirm(\'Really delete?\')){document.getElementById(\'o\').textContent=\'deleted now\'}">Delete</button></body></html>'})
repd = fs.inspect_site(dlg, [])
sumd = fs.summary(repd)
check("P5b B18: a working confirm() / alert() button is not reported as doing nothing, and the dialog text is in the report",
      not any("does nothing visible" in p["text"] for p in repd["problems"]) and "Saved to your list!" in sumd and "Really delete?" in sumd and "dialog box" in sumd, sumd[:600])

# ---- 3. the repair loop with a stand-in coder ------------------------------------------------------------------------
asked = []


def _editing(prompt):
    """The file a repair prompt edits ('You are changing app.js, lines ...') and the part of it shown."""
    after = prompt.split("You are changing ", 1)[1]
    rel = after.split(",", 1)[0].strip()
    part = after.split("\n\n```\n", 1)[1].split("\n```\n\nMake only the changes", 1)[0]
    return rel, part


def coder(model, prompt):          # 1.3.14: repairs are exact edits; this stand-in replaces the whole broken part with GOOD
    rel, part = _editing(prompt)
    asked.append(rel)
    return f"OLD:\n```\n{part}\n```\nNEW:\n```\n{GOOD[rel].rstrip(chr(10))}\n```\nWHY: repair\n"


s._coder_call = coder
s.pick_coder = lambda fb: "coder-model"
rep, fixed, used = fs.verify_and_repair(bad, "A flower shop site with a cart and a contact form", {"files": [{"path": k, "purpose": "x"} for k in GOOD]}, REQS)
check("repair: the coder gets exactly the broken files", sorted(set(asked)) == sorted(fixed) and {"app.js", "index.html", "style.css"} <= set(fixed), f"{asked} {fixed}")
check("... after the repair the check runs again and the site PASSES", rep["verdict"] == "PASS" and used == 1, fs.summary(rep))
check("... the broken versions were backed up first", any(s.BACKUP_DIR.rglob("app.js")))
only = make("only", BROKEN)
asked.clear()
rep, fixed, used = fs.verify_and_repair(only, "x", {"files": []}, REQS, allowed={"app.js"})
check("1.3.14: with a job's files given, only those files are repaired (the others are only reported)",
      set(asked) == {"app.js"} and fixed == ["app.js"] and "menu.html" in fs.summary(rep, used), f"{asked} {fixed}")
stubborn = make("stubborn", BROKEN)
s._coder_call = lambda model, prompt: (lambda r_p: f"OLD:\n```\n{r_p[1]}\n```\nNEW:\n```\n{r_p[1]}\n// tried\n```\nWHY: x\n")(_editing(prompt))
rep, fixed, used = fs.verify_and_repair(stubborn, "x", {"files": []}, REQS)
check("a coder that cannot fix it: the same problem is not sent again (no wasted round), then an honest FAIL",
      rep["verdict"] == "FAIL" and used == 1, f"{rep['verdict']} {used}")
check("... and the summary says what still fails", "WEBSITE CHECK: FAIL" in fs.summary(rep, used) and "menu.html" in fs.summary(rep, used))

# ---- 4. preview_page now waits for the page ------------------------------------------------------------------------------
late = make("late", {"index.html": '<!doctype html><html lang=en><head><meta name=viewport content="width=device-width"><title>t</title></head><body><h1>Hi</h1><script>'
                                   'setTimeout(()=>{document.body.insertAdjacentHTML("beforeend","<p id=late>Late content</p>")},1500)</script></body></html>'})
out = s.preview_page.func(str(late / "index.html"))
check("preview_page (the tool) waits until the page is ready", "Page ready after" in out and "screenshot" in out, out[:300])
check("... and points to verify_site for a real test", "verify_site" in out)

# ---- 4b. a project with its own server: its API is not in the preview, which is not a fault --------------------------------
API_PAGE = ('<!doctype html><html lang=en><head><meta name=viewport content="width=device-width"><title>t</title></head><body><h1>Shop</h1>'
            '<script>fetch("/api/products").then(r=>r.json()).catch(()=>{})</script></body></html>')
withsrv = make("withsrv", {"index.html": API_PAGE, "server.py": "import http.server\nhttp.server.HTTPServer(('', 8000), None)\n"})
out = s.preview_page.func(str(withsrv / "index.html"))
check("preview: a project with its own server.py: a failing /api fetch is 'not in this preview', not 'missing file (404)'",
      "not in this preview" in out and "/api/products" in out and "missing file (404)" not in out, out[:500])
check("... and the result says the preview does not start the project's own server", "does not start the project's own server" in out, out[:500])
nosrv = make("nosrv", {"index.html": API_PAGE})
out = s.preview_page.func(str(nosrv / "index.html"))
check("preview: a folder without server.py is unchanged (missing file (404), no extra line)",
      "missing file (404)" in out and "/api/products" in out and "not in this preview" not in out and "own server" not in out, out[:500])

# ---- 5. a repair that is not used is reported; repair prompts stay small ---------------------------------------------------
same = make("same", {"index.html": '<!doctype html><html lang=en><head><meta name=viewport content="width=device-width"><title>d</title></head><body><h1>Shop</h1><p>Some text here for the page.</p><button>Buy now</button></body></html>',
                     "big.js": "// " + "x" * 40000 + "\n", "other.css": "/* " + "y" * 40000 + " */\n"})
page = (same / "index.html").read_text()
seen = []


def same_coder(model, prompt):
    seen.append(len(prompt))
    return "NO CHANGES"


s._coder_call = same_coder
rep, fixed, used = fs.verify_and_repair(same, "x", {"files": []}, [])
check("a repair the coder returned unchanged is named in the report, not dropped silently", not fixed and "returned the file unchanged" in fs.summary(rep, used), fs.summary(rep, used)[:400])
check("repair prompts show the other files only as short outlines (1.3.14: never their whole text)", seen and max(seen) < 16000, str(seen))
check("... and a coder that changes nothing is asked once more before giving up", len(seen) == 2, str(len(seen)))
order = list(fs._repair_others("a.html", {"a.html": '<script src="z.js"></script>', "b.html": "x", "z.js": "y"}))
check("... and the files the page really loads are shown first", order[-1] == "z.js", str(order))

# ---- 6. the project's own server is really started (a copy, fake settings, GET only) ----------------------------------------
PAGE = '<!doctype html><html lang=en><head><title>t</title></head><body><h1>Shop</h1><script>document.title="x"</script></body></html>'
BAD_SERVER = '''import http.server, socketserver, os
PORT = 9000
class H(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'")
        super().end_headers()
    def do_GET(self):
        self.end_headers()
        super().do_GET()
with socketserver.TCPServer(("127.0.0.1", PORT), H) as h:
    h.serve_forever()
'''
LEAKY_SERVER = '''import http.server, socketserver
PORT = 9000
with socketserver.TCPServer(("0.0.0.0", PORT), http.server.SimpleHTTPRequestHandler) as h:
    h.serve_forever()
'''
GOOD_SERVER = '''import http.server, socketserver
PORT = 9000
PUBLIC = (".html", ".css", ".js")
class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if not path.endswith(PUBLIC) or path.endswith("config.json"):
            self.send_error(404)
            return
        super().do_GET()
with socketserver.TCPServer(("127.0.0.1", PORT), H) as h:
    h.serve_forever()
'''
EXAMPLE = '{"telegram_bot_token": "YOUR_TOKEN", "telegram_chat_id": "1"}'
real_secret = "REAL-SECRET-MUST-NOT-BE-COPIED"
badsrv = make("badsrv", {"index.html": PAGE, "server.py": BAD_SERVER, "config.example.json": EXAMPLE, "config.json": real_secret})
check("a project's own Python server is found", fs.find_own_server(badsrv) == "server.py" and fs.find_own_server(good) == "")
res = fs.check_own_server(badsrv)
text = " ".join(res["problems"])
check("headers sent before the status line are caught", res["ran"] and "not valid HTTP" in text, text[:300])
check("... and a readable config.json is caught, from a copy with fake settings only", "download config.json" in text and real_secret not in text, text[:300])
check("... and server.py itself being readable is caught", "download server.py" in text, text[:300])
leak = make("leaksrv", {"index.html": PAGE, "server.py": LEAKY_SERVER})
text = " ".join(fs.check_own_server(leak)["problems"])
check("a server listening on all interfaces and sending everything is caught", "all network interfaces" in text and "download config.json" in text, text[:300])
csp = make("cspsrv", {"index.html": PAGE, "server.py": GOOD_SERVER.replace("class H(", 'class H(').replace(
    "    def do_GET(self):", "    def end_headers(self):\n        self.send_header('Content-Security-Policy', \"script-src 'self'\")\n        super().end_headers()\n    def do_GET(self):")})
text = " ".join(fs.check_own_server(csp)["problems"])
check("a security policy that blocks the page's inline scripts is caught", "blocks the inline scripts" in text, text[:300])
oksrv = make("oksrv", {"index.html": PAGE, "style.css": "body{color:red}", "server.py": GOOD_SERVER, "config.example.json": EXAMPLE})
res = fs.check_own_server(oksrv)
check("a correct server passes", res["ran"] and not res["problems"] and res["checked"] >= 2, str(res))
dead_srv = make("deadsrv", {"index.html": PAGE, "server.py": "import http.server\nPORT = 9000\nraise SystemExit('no config.json')\n"})
text = " ".join(fs.check_own_server(dead_srv)["problems"])
check("a server that cannot start is reported with its error", "did not start" in text and "no config.json" in text, text[:300])
check("the real project folder is left as it was", (badsrv / "config.json").read_text() == real_secret and "PORT = 9000" in (badsrv / "server.py").read_text())

# ---- patch 1.3.9: the project's own server, as a browser sees it ------------------------------------------------------
NO_TYPE = """import http.server, socketserver
PORT = 9000
class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if not self.path.endswith((".html", ".js", ".css")):
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(open(self.translate_path(self.path), "rb").read())
with socketserver.TCPServer(("127.0.0.1", PORT), H) as h:
    h.serve_forever()
"""
notype = make("notype", {"index.html": PAGE, "app.js": "let a = 1;", "server.py": NO_TYPE})
text = " ".join(fs.check_own_server(notype)["problems"])
check("a server that sends pages without a Content-Type is caught", "wrong Content-Type" in text and "index.html" in text and "app.js" in text, text[:300])
STRICT = GOOD_SERVER.replace("    def do_GET(self):", "    def end_headers(self):\n        self.send_header('Content-Security-Policy', \"default-src 'self'\")\n        super().end_headers()\n    def do_GET(self):")
head = '<!doctype html><html lang=en><head><title>t</title></head><body><h1>Shop</h1>'
empty = make("emptybox", {"index.html": head + '<div id="featured-products"></div><script src="app.js"></script></body></html>', "app.js": "let products = window.products || [];", "server.py": STRICT})
res = fs.check_own_server(empty)
text = " ".join(res["problems"])
check("a product area that stays empty on the real server is caught", "#featured-products stays empty" in text, text[:300])
check("... and goes to the script that should fill it, not to the server", list(res["elsewhere"].values()) == ["app.js"], str(res["elsewhere"]))
broken = make("jserror", {"index.html": head + '<script src="app.js"></script></body></html>', "app.js": "missingFunction();", "server.py": STRICT})
text = " ".join(fs.check_own_server(broken)["problems"])
check("a script that crashes on the real server is caught", "JavaScript error" in text, text[:300])
styled = make("styleattr", {"index.html": head + '<p style="color:red">x</p></body></html>', "server.py": STRICT})
res = fs.check_own_server(styled)
text = " ".join(res["problems"])
check("style attributes blocked by the policy are caught", "style=" in text and "index.html" in text and None in res["elsewhere"].values(), text[:300])
RECORDS = STRICT.replace("    def do_GET(self):", "    def do_POST(self):\n        open('POST_REACHED_SERVER', 'w').close()\n        print('POST', flush=True)\n        self.send_response(200)\n        self.end_headers()\n    def do_GET(self):", 1)
seen_post = TMP / "post_seen.txt"
RECORDS = RECORDS.replace("open('POST_REACHED_SERVER', 'w')", f"open({str(seen_post)!r}, 'w')")
form = make("postform", {"index.html": head + '<form action="/api/order" method="post"><input name="n" required><button type="submit">Order</button></form><script src="app.js"></script></body></html>',
                         "app.js": "fetch('/api/order', {method: 'POST', body: '{}'});", "server.py": RECORDS})
fs.check_own_server(form)
check("no POST ever reaches the project's own server (no order can go out)", not seen_post.exists())
check("a page that moved its scripts out may shrink, a page that lost its content may not",
      fs.size_to_keep("a.html", "<p>hello</p><script>" + "x" * 9000 + "</script>") == 12 and fs.size_to_keep("a.js", "x" * 9000) == 9000
      and fs.size_to_keep("a.html", '<script src="a.js"></script>') > 20)

# ---- patch 1.3.11: no page repairs for "needs the project's own server" when the project has one ---------------------------
calls_api = '<!doctype html><html lang=en><head><title>t</title><meta name="viewport" content="width=device-width, initial-scale=1"></head><body><h1>Shop</h1><p>Flowers and gifts for every day.</p><script src="app.js"></script></body></html>'
api_js = "fetch('/api/products').then(r => r.json()).catch(() => {});"
with_srv = make("apiown", {"index.html": calls_api, "app.js": api_js, "server.py": GOOD_SERVER})
rep11 = fs.inspect_site(with_srv, interact=False)
check("a page calling the API of the project's own server is still reported (PARTIAL), but no page is sent for repair",
      rep11["verdict"] == "PARTIAL" and any("needs the project's own server" in p["text"] for p in rep11["problems"])
      and fs.problems_by_file(rep11, fs._site_files(with_srv)) == {}, fs.summary(rep11))
no_srv = make("apinone", {"index.html": calls_api, "app.js": api_js})
rep12 = fs.inspect_site(no_srv, interact=False)
check("... without its own server the warning is still repaired as before", fs.problems_by_file(rep12, fs._site_files(no_srv)) != {}, fs.summary(rep12))

# ---- patch 1.3.15: what a click opens is used, and a shop is tested as one visitor ----------------------------------------
SHOP_JS = r"""
const saved = () => JSON.parse(localStorage.getItem('cart') || '[]');
const save = c => { localStorage.setItem('cart', JSON.stringify(c)); const n = document.getElementById('count'); if (n) n.textContent = c.length; };
function addItem(name, size, price) { const c = saved(); c.push({name, size, price, qty: 1}); save(c); }
function openPicker(name) {
  const p = document.createElement('div'); p.className = 'picker-panel';
  if (PICKER_FAILS) { p.innerHTML = '<p>Error loading options</p><button class="close">Close</button>'; document.body.append(p); return; }
  p.innerHTML = '<h3>' + name + '</h3><div class="sizes"><div class="option-item" data-label="Small" data-price="10">Small RM10</div>'
    + '<div class="option-item" data-label="Large" data-price="20">Large RM20</div></div>'
    + '<div class="colours"><button class="colour-btn" data-colour="Red">Red</button><button class="colour-btn" data-colour="Pink">Pink</button></div>'
    + '<button id="addp">Add to Cart</button><button class="close">Close</button>';
  document.body.append(p);
  let size = null;
  p.querySelectorAll('.option-item').forEach(o => o.addEventListener('click', () => { size = o.dataset; }));
  p.querySelectorAll('.colour-btn').forEach(b => b.addEventListener('click', () => { BROKEN_SCOPE || (window.colour = b.dataset.colour); }));
  p.querySelector('#addp').addEventListener('click', () => { if (!size) return; if (BROKEN_SCOPE) { pickedColour.trim(); }
    addItem(name, size.label, Number(size.price)); p.remove(); });
}
document.querySelectorAll('.buy').forEach(b => b.addEventListener('click', () => openPicker(b.dataset.name)));
const list = document.getElementById('cart');
if (list) {
  const draw = () => { const c = saved(); list.innerHTML = c.map((x, i) => '<div>' + x.name + ' ' + x.size + ' x' + x.qty
      + ' <button data-plus="' + i + '">+</button> <button data-rm="' + i + '">Remove</button></div>').join('');
    document.getElementById('total').textContent = 'Total: RM ' + c.reduce((t, x) => t + x.price * x.qty, 0).toFixed(2);
    list.querySelectorAll('[data-plus]').forEach(b => b.addEventListener('click', () => { const c2 = saved(); c2[b.dataset.plus].qty++; save(c2); draw(); }));
    list.querySelectorAll('[data-rm]').forEach(b => b.addEventListener('click', () => { const c2 = saved(); c2.splice(b.dataset.rm, 1); save(c2); draw(); })); };
  draw();
}
const form = document.getElementById('order');
if (form) form.addEventListener('submit', e => { e.preventDefault();
  if (WRONG_KEY && !JSON.parse(localStorage.getItem('cartItems') || '[]').length) {
    const m = document.createElement('p'); m.setAttribute('role', 'alert'); m.textContent = 'Your cart is empty'; form.append(m); return; }
  if (!ORDER_URL) { document.getElementById('thanks').hidden = false; return; }
  fetch(ORDER_URL, {method: 'POST', body: JSON.stringify(saved())}).finally(() => { document.getElementById('thanks').hidden = false; }); });
"""
SHOP_HEAD = '<!doctype html><html lang="en"><head><meta name=viewport content="width=device-width"><title>Shop</title></head><body><nav><a href="index.html">Home</a> <a href="cart.html">Cart</a> <a href="checkout.html">Checkout</a> Cart: <span id="count">0</span></nav>'


def shop(name, broken_scope=False, picker_fails=False, order_url="https://shop.example.com/api/order", wrong_key=False, server=False):
    flags = (f"const BROKEN_SCOPE = {str(broken_scope).lower()}, PICKER_FAILS = {str(picker_fails).lower()}, "
             f"ORDER_URL = {json.dumps(order_url)}, WRONG_KEY = {str(wrong_key).lower()};\n")
    return make(name, {
        "index.html": SHOP_HEAD + '<h1>Roses shop</h1><div class="card"><h2>Red roses</h2><p>From RM10</p><button class="buy" data-name="Red roses">Add to Cart</button></div><script src="shop.js"></script></body></html>',
        "cart.html": SHOP_HEAD + '<h1>Your cart</h1><div id="cart"></div><p id="total"></p><script src="shop.js"></script></body></html>',
        "checkout.html": SHOP_HEAD + '<h1>Checkout</h1><form id="order"><label>Email <input type="email" name="email" required></label><button type="submit">Place order</button></form><p id="thanks" hidden>Thank you for your order.</p><script src="shop.js"></script></body></html>',
        "shop.js": flags + SHOP_JS, **({"server.py": server if isinstance(server, str) else GOOD_SERVER} if server else {})})


good15 = fs.inspect_site(shop("shop_good"))
flows15 = " | ".join(good15["flows"])
fails15 = [p["text"] for p in good15["problems"] if p["level"] == "fail"]
check("1.3.15: a picker that Add to Cart opens is used: a size and a colour are chosen and its own Add to Cart is pressed",
      "in what 'Add to Cart' opens, choosing" in flows15 and "'Add to Cart' works" in flows15, flows15)
check("... the shop is tested as one visitor: the product reaches the cart, '+' raises the total, checkout sends the order",
      "saved the product to the cart" in flows15 and "'+' raised the total (10.00 -> 20.00)" in flows15 and "sent the order" in flows15
      and not fails15, flows15 + " || " + " | ".join(fails15))
check("... and the report says what was tested by using it", "Tested by using it (worked):" in fs.summary(good15))
bad15 = fs.inspect_site(shop("shop_bad", broken_scope=True))
bad_texts = " | ".join(p["text"] for p in bad15["problems"] if p["level"] == "fail")
check("a picker whose Add to Cart throws an error is caught, with the file and line (it went unseen before 1.3.15)",
      "in what 'Add to Cart' opens" in bad_texts and "pickedColour is not defined" in bad_texts and "(at shop.js line" in bad_texts
      and any("shop.js" in p["files"] for p in bad15["problems"] if "pickedColour" in p["text"]), bad_texts[:400])
check("... and the shop test reports it too, and says the cart could not be tested", "Shop test:" in bad_texts
      and any("cart page and checkout were NOT tested" in p["text"] for p in bad15["problems"]), bad_texts[:400])
err15 = fs.inspect_site(shop("shop_err", picker_fails=True))
check("a picker that only shows 'Error loading options' is caught as a failure", any("shows an error" in p["text"] and p["level"] == "fail" for p in err15["problems"]),
      fs.summary(err15)[:400])

wrong15 = [p for p in fs.inspect_site(shop("shop_wrongkey", wrong_key=True))["problems"] if p["level"] == "fail"]
check("a checkout whose script reads the cart from another storage key is caught: 'Your cart is empty', no order, the key, the script first",
      len(wrong15) == 1 and all(w in wrong15[0]["text"] for w in ("Your cart is empty", "sent no order", "'cart'")) and wrong15[0]["files"][0] == "shop.js",
      " | ".join(p["text"] for p in wrong15))
nosend15 = [p["text"] for p in fs.inspect_site(shop("shop_nosend", order_url=""))["problems"] if p["level"] == "fail"]
check("... a checkout that shows 'Thank you' without sending is not called 'sent no order' on the preview server", not any("sent no order" in x for x in nosend15), " | ".join(nosend15))
wsrv = fs.check_own_server(shop("shop_wrongsrv", wrong_key=True, server=True))
wline = next((x for x in wsrv["problems"] if "sent no order" in x), "")
check("... on the copy of the project's own server it is a problem line pointing at the script",
      "Your cart is empty" in wline and wsrv["elsewhere"].get(wline) == "shop.js" and wsrv["files"][wline][0] == "shop.js", " | ".join(wsrv["problems"])[:400])

# ---- Part B: the shop test's one order reaches the copy of the server, whose internet is blocked --------------------------
order_count = TMP / "order_count.txt"


def order_srv(reply, before="", header=""):
    """GOOD_SERVER with a do_POST: counts the POSTs in a file, runs `before`, then `reply`."""
    post = ("    def do_POST(self):\n        self.rfile.read(int(self.headers.get('Content-Length') or 0))\n"
            f"        open({str(order_count)!r}, 'a').write('x')\n" + before + reply)
    return header + GOOD_SERVER.replace("    def do_GET(self):", post + "    def do_GET(self):", 1)


def answer(status, body):
    return (f"        self.send_response({status})\n        self.send_header('Content-Type', 'application/json')\n        self.end_headers()\n"
            f"        self.wfile.write({body!r}.encode())\n")


def order_run(name, src):
    order_count.unlink(missing_ok=True)
    res = fs.check_own_server(shop(name, order_url="/api/order", server=src))
    return res, (len(order_count.read_text()) if order_count.exists() else 0)


res_ok, n_ok = order_run("shop_order200", order_srv(answer(200, '{"ok": true}')))
check("Part B: an order the copy of the server accepts is reported, and exactly one POST arrived",
      n_ok == 1 and any("order from checkout.html reached the copy of the server (answered 200)" in f for f in res_ok.get("flows", []))
      and not res_ok["problems"], f"{n_ok} {res_ok.get('flows')} {res_ok['problems']}")
res_400, n_400 = order_run("shop_order400", order_srv(answer(400, '{"error": "Cart must contain items"}')))
line_400 = next((x for x in res_400["problems"] if "the server answered 400" in x), "")
check("Part B: a 400 from the copy is a problem line carrying the server's error, aimed at the script that sends the order",
      "Cart must contain items" in line_400 and res_400["elsewhere"].get(line_400) == "shop.js" and res_400["files"][line_400][0] == "shop.js" and n_400 == 1,
      f"{n_400} {res_400['problems']}")
OUT_CALL = ("        import urllib.request\n        try:\n            urllib.request.urlopen('https://example.invalid/send', timeout=5)\n"
            "        except Exception:\n            self.send_response(500)\n            self.end_headers()\n            return\n")
res_out, n_out = order_run("shop_orderout", order_srv(answer(200, '{"ok": true}'), before=OUT_CALL))
check("Part B: a server that tries to send the order on is stopped: no problem, and the flow names the host",
      n_out == 1 and not [x for x in res_out["problems"] if "Shop test" in x or "answered 500" in x]
      and any("example.invalid" in f and "Fleex stopped" in f for f in res_out.get("flows", [])), f"{n_out} {res_out.get('flows')} {res_out['problems']}")
res_500, n_500 = order_run("shop_order500", order_srv(answer(500, '{"error": "boom"}')))
line_500 = next((x for x in res_500["problems"] if "answered 500" in x), "")
check("Part B: a 500 with no outgoing call fails, aimed at server.py",
      line_500 and res_500["elsewhere"].get(line_500) == "server.py" and res_500["files"][line_500][0] == "server.py", f"{n_500} {res_500['problems']}")
res_mail, n_mail = order_run("shop_ordermail", order_srv(answer(200, '{"ok": true}'), header="# import smtplib\nimport smtplib\n"))
check("Part B: a server that opens its own connections gets no live order: zero POSTs, orders answered by Fleex as before",
      n_mail == 0 and any("answered by Fleex" in f for f in res_mail.get("flows", [])), f"{n_mail} {res_mail.get('flows')} {res_mail['problems']}")


def panel_site(name, css="", slide=False):
    """A tall page; a click appends a panel (role=dialog) at the very end of the body."""
    js = ("document.getElementById('open').addEventListener('click', () => { const p = document.createElement('div'); p.className = 'modal'; p.setAttribute('role', 'dialog');"
          "p.innerHTML = '<h3>Options</h3><button class=\"size-opt\" data-size=\"S\">Small</button><button id=\"ok\">Confirm</button>'; document.body.append(p);"
          + ("setTimeout(() => { p.style.left = '50px'; }, 50);" if slide else "")
          + "p.querySelector('#ok').addEventListener('click', () => { document.title = 'done'; p.remove(); }); });")
    return make(name, {"index.html": f'<!doctype html><html lang=en><head><meta name=viewport content="width=device-width"><title>p</title><style>{css}</style></head><body>'
                                     '<h1>Gifts</h1><button id="open">Show options</button><div style="height:3000px">Long page</div><script src="p.js"></script></body></html>',
                       "p.js": js})


off_rep = fs.inspect_site(panel_site("panel_off"))
off_fix = fs.inspect_site(panel_site("panel_fixed", css=".modal{position:fixed;top:60px;left:60px;background:#fff;border:1px solid #000}"))
off_slide = fs.inspect_site(panel_site("panel_slide", css=".modal{position:fixed;top:60px;left:-600px;transition:left .2s;background:#fff;border:1px solid #000}", slide=True))
has_off = lambda rep: [p for p in rep["problems"] if "opens off-screen" in p["text"] and p["level"] == "fail"]
check("a panel that opens far down a tall page (no CSS, appended at the end) is a FAIL: opens off-screen", len(has_off(off_rep)) == 1, fs.summary(off_rep)[:500])
check("... the same panel with position: fixed (visible) is not", not has_off(off_fix), fs.summary(off_fix)[:500])
check("... a panel that slides in within 600 ms is not", not has_off(off_slide), fs.summary(off_slide)[:500])
check("... and 'opens off-screen' is kept from the server copy (BROWSER_FINDING)", bool(fs._BROWSER_FINDING.search(has_off(off_rep)[0]["text"] if has_off(off_rep) else "")))

cards = make("cards15", {"index.html": '<!doctype html><html lang=en><head><meta name=viewport content="width=device-width"><title>c</title></head><body><h1>Gifts</h1>'
                         '<button id="f">Show gifts</button><div id="list"></div><p>Cart: <span id="n">0</span></p><script src="c.js"></script></body></html>',
                         "c.js": "document.getElementById('f').addEventListener('click', () => { document.getElementById('list').innerHTML = "
                                 "'<div class=\"card\"><h3>Bear</h3><p>Sorry, we could not deliver this one today.</p><button class=\"add\">Add to cart</button></div>';"
                                 " document.querySelector('.add').addEventListener('click', () => { document.getElementById('n').textContent = '1'; }); });"})
rep15c = fs.inspect_site(cards)
check("... but words like 'could not' on a product card a filter shows are not taken for a failing panel",
      not any("shows an error" in p["text"] for p in rep15c["problems"]), fs.summary(rep15c)[:400])
# ---- patch 1.4.2: a normal pop-up with a dark backdrop, on a page with many Add to Cart buttons ---------------------------
_cards = "".join(f'<article class="card"><h3>Product {i}</h3><button class="add" data-id="{i}">Add to Cart</button></article>' for i in range(1, 13))
modal = make("modal142", {"index.html": '<!doctype html><html lang="en"><head><meta name="viewport" content="width=device-width"><title>Shop</title><style>'
    '.modal{position:fixed;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center}.modal[hidden]{display:none}.box{background:#fff;padding:24px}'
    '</style></head><body><h1>Demo shop</h1><p>Cart: <span id="count">0</span></p><main>' + _cards + '</main>'
    '<button class="filter" data-cat="odd">Odd ones</button><button id="dead">Sale</button>'
    '<div id="picker" class="modal" role="dialog" hidden><div class="box"><h2>Choose a size</h2><button class="size-opt" data-size="Small">Small</button>'
    '<button class="size-opt" data-size="Large">Large</button><button id="confirm">Confirm</button><button id="close" aria-label="close">×</button></div></div>'
    '<script src="app.js"></script></body></html>',
    "app.js": """let chosen = null, size = null; const picker = document.getElementById('picker');
document.querySelectorAll('.add').forEach(b => b.addEventListener('click', () => { chosen = b.dataset.id; size = null; picker.hidden = false; }));
document.querySelectorAll('.size-opt').forEach(b => b.addEventListener('click', () => { size = b.dataset.size; }));
document.getElementById('confirm').addEventListener('click', () => { if (!size) return; const c = JSON.parse(localStorage.getItem('cart') || '[]'); c.push({id: chosen, size});
  localStorage.setItem('cart', JSON.stringify(c)); picker.hidden = true; document.getElementById('count').textContent = c.length; });
document.getElementById('close').addEventListener('click', () => { picker.hidden = true; });
document.querySelector('.filter').addEventListener('click', () => document.querySelectorAll('.card').forEach((c, i) => { c.hidden = i % 2 === 1; }));
"""})
rep142 = fs.inspect_site(modal)
texts142 = " | ".join(p["text"] for p in rep142["problems"])
check("1.4.2: a pop-up left open by one button does not make the next buttons 'could not be clicked'", "could not be clicked" not in texts142, texts142[:400])
check("... and with 12 Add to Cart buttons the other buttons are still clicked (a dead one is reported)", "clicking 'Sale' does nothing visible" in texts142, texts142[:400])
filt = make("apifilter", {"index.html": calls_api.replace("<h1>Shop</h1>", "<h1>Shop</h1><button id='all'>All</button>"), "app.js": api_js
                          + "\ndocument.getElementById('all').addEventListener('click', () => {});", "server.py": GOOD_SERVER})
rep15f = fs.inspect_site(filt)
check("a filter that 'does nothing' only because the API is missing on Fleex's simple server is not sent for repair",
      any("does nothing visible" in p["text"] and p.get("later") for p in rep15f["problems"])
      and "index.html" not in fs.problems_by_file(rep15f, fs._site_files(filt)), fs.summary(rep15f)[:400])

# ---- Fleex 2, stage 4, first batch (11 Nov) ------------------------------------------------------------------------
rep16 = {"problems": [fs.Problem(level="fail", page="index.html", files=["scripts/main.js", "index.html"], text="index.html (computer): JavaScript error: x is not defined (at scripts/main.js line 3)"),
                      fs.Problem(level="fail", page="index.html", files=["https://cdn.example/x.js", "index.html"], text="index.html (computer): JavaScript error in a script from outside")],
         "requirements": [], "pages": ["index.html"]}
todo16 = fs.problems_by_file(rep16, {"index.html": "", "scripts/main.js": ""})
check("stage 4: a JavaScript error in one of the project's scripts is sent to that script only (an outside script's error still goes to the page)",
      len(todo16.get("scripts/main.js", [])) == 1 and len(todo16.get("index.html", [])) == 1, str(todo16))
calls17, real17 = [], (fs.inspect_site, fs.problems_by_file, fs.repair, fs._site_files, s.pick_coder)
fs.inspect_site = lambda *a, **k: {"verdict": "FAIL", "problems": [], "requirements": [], "pages": []}
fs._site_files = lambda root: {f"p{i}.html": "" for i in range(8)}
fs.problems_by_file = lambda rep, files, focus=(): {f: ["broken"] for f in files}
fs.repair = lambda root, request, plan, todo, model, say, notes=None: calls17.append(list(todo)) or list(todo)
s.pick_coder = lambda m: "coder"
try:
    fs.verify_and_repair(TMP, rounds=3, say=lambda t: None)
finally:
    fs.inspect_site, fs.problems_by_file, fs.repair, fs._site_files, s.pick_coder = real17
check("stage 4: with 8 files to repair, the 7th and 8th are sent in the next round (they were marked as tried and never sent)",
      calls17 == [[f"p{i}.html" for i in range(6)], ["p6.html", "p7.html"]], str(calls17))

looks18 = ["The 'Proceed to Checkout' button in cart.html renders pink instead of blue.",
           "Category filter buttons (catalog page) use var(--primary-pink) for active/brand states rather than hard-coded #2563eb or similar blues.",
           "#eff6ff hover backgrounds have been swapped out for the light pink variant #FDE7F1 in CSS media queries."]
text18 = ["Flowers and gifts are offered on the home page", "A blue teddy bear is listed in the shop"]
check("stage 4: requested features about colours or looks are told apart from those the page text can show",
      hasattr(fs, "split_looks") and fs.split_looks(looks18 + text18) == (text18, looks18), str(getattr(fs, "split_looks", lambda r: None)(looks18 + text18)))
real_text18 = ["The catalog page renders 'Fresh baby breath' with options Medium RM65 / Large RM90.",
               "Choosing a colour and pressing Add to Cart successfully adds the item, confirming both visibility and cart logic work.",
               "on checkout summary the chosen option and colour are listed next to product name",
               "Cart page renders items as modern cards with image, title, price, quantity +/- controls.",
               "Clicking #add-to-cart-btn in the options panel adds the product"]
real_looks18 = ["All active filter states in category-filter buttons display pink branding consistently.",
                "Hover/focus effects on category filters use #FDE7F1 as the light-background highlight color (no longer sky-blue).",
                "Cart items display only solid brand-colour backgrounds, not inline SVG or background images.",
                "The design matches a professional florist shop: clean cards, clear CTAs, readable prices in RM currency with proper hierarchy."]
got18 = fs.split_looks(real_text18 + real_looks18)
check("... acceptance lines the real planner wrote: content checks ('renders ...', a product's colour, an id) stay content checks",
      got18 == (real_text18, real_looks18), "as text: " + str([r[:40] for r in got18[0]]) + " | as looks: " + str([r[:40] for r in got18[1]]))
rep18 = fs.inspect_site(no_srv, requirements=looks18 + text18[:1], interact=False)
check("... they are not searched for as words ('NOT CONFIRMED: ... renders pink instead of blue'); the report says they were not checked",
      [x[0] for x in rep18["requirements"]] == text18[:1] and "NOT CONFIRMED" not in fs.summary(rep18) and "Not checked here" in fs.summary(rep18)
      and looks18[0] in fs.summary(rep18), fs.summary(rep18)[-700:])
json_js = "fetch('/api/products').then(r => r.json()).catch(e => console.error('Error loading data: ' + e));"
rep19 = fs.inspect_site(make("apijson", {"index.html": calls_api, "app.js": json_js, "server.py": GOOD_SERVER}), interact=False)
rep19b = fs.inspect_site(make("apijsonnone", {"index.html": calls_api, "app.js": json_js}), interact=False)
bad19 = [p for p in rep19["problems"] if "not valid JSON" in p["text"]]
check("stage 4: 'not valid JSON' from an API that only Fleex's simple server lacks is left out when the project has its own server",
      bad19 and all(p.get("later") for p in bad19) and not any(p.get("later") for p in rep19b["problems"] if "not valid JSON" in p["text"]),
      " | ".join(p["text"] for p in rep19["problems"])[:400])

REQ_Q = '"Continue shopping" links go to catalog.html via <a href="catalog.html">'
rq1 = fs.requirement_hits([REQ_Q], "Your cart is empty. Continue browsing. Start shopping in the catalog. Your cart is empty")[0]
check("requirement_hits: a quoted phrase must be on the pages word for word (its words scattered do not count) and is named when missing",
      not rq1[1] and '"continue shopping"' in rq1[2], str(rq1))
rq2 = fs.requirement_hits([REQ_Q], "Your cart is empty.  Continue\n shopping   catalog links href html via")[0]
check("... found when the phrase is there (any case, any spacing)", rq2[1], str(rq2))
rq3 = fs.requirement_hits(['the button has class="btn btn-primary" and shows the cart'], "the button class shows the cart")[0]
check("... an attribute quote alone is ignored", rq3[1] and not any('"' in w for w in rq3[2]), str(rq3))
check("... single-quoted phrases count too, an apostrophe does not start one",
      not fs.requirement_hits(["it shows 'Add to cart' on each card"], "add card each cart shows")[0][1]
      and fs.requirement_hits(["it doesn't hide the 'Add to cart' button"], "Add to Cart button hide")[0][1])

# 13 Nov: only the task engine runs a check on a copy of the project's own server; verify_site in chat must not claim one
REP_L = {"verdict": "PARTIAL", "pages": ["index.html"], "clicks": 0, "forms": 0, "requirements": [], "ready": [],
         "problems": [fs.Problem(level="warn", page="index.html", files=[], later=True, text="index.html calls '/api/x', which needs the project's own server")]}
check("summary: without a copy check the left-out API warnings are said to be NOT tested",
      "this check does not start, so those parts are NOT tested" in fs.summary(REP_L) and "covers it" not in fs.summary(REP_L), fs.summary(REP_L))
check("... with the task engine's copy check it says the copy covers them", "the check on a copy of that server covers it" in fs.summary(REP_L, copy_check=True))

# ===== Phase 4: honest results (17 Nov) ======================================================================================
import fleex_task as p4_ft

# B1 / B21: the copy report is built from what really ran
check("P4 B1: the copy run records the files it asked for and that the order really reached the copy",
      "server.py" in res_ok["probed"] and (res_ok["shop"] or {}).get("order") == "live" and res_ok["browser_ran"] and res_ok["live"], str({k: res_ok.get(k) for k in ("probed", "shop", "browser_ran", "live")}))
p4_txt = p4_ft.copy_facts(res_ok)
check("P4 B1/B21: ... the sentence names those files and says one test order reached the copy", "private files asked for: " in p4_txt and "server.py" in p4_txt
      and "sent one test order to the copy itself" in p4_txt and "Real sending (e.g. Telegram) was NOT tested" in p4_txt, p4_txt)
check("P4 B1: a server whose code can reach outside gets a faked order, and the sentence says no order reached the copy",
      (res_mail["shop"] or {}).get("order") == "faked" and not res_mail["live"] and "answered by Fleex with a fake" in p4_ft.copy_facts(res_mail)
      and "sent one test order" not in p4_ft.copy_facts(res_mail), p4_ft.copy_facts(res_mail))
p4_plain = fs.check_own_server(oksrv)
check("P4 B1: a site with no cart or checkout page says no shop test ran and no order was sent",
      p4_plain["shop"] is None and "no shop test ran and no test order was sent" in p4_ft.copy_facts(p4_plain), p4_ft.copy_facts(p4_plain))
check("P4 B1: a copy run that never opened the browser says so", "NOT opened in a browser" in p4_ft.copy_facts({"problems": [], "probed": ["config.json"], "browser_skip": "the copy stopped"}))
p4_nt = p4_ft.copy_facts({"problems": [], "probed": [], "browser_ran": True, "shop": {"order": "none"}, "not_tested": ["Shop test: x has no form, so the checkout was skipped and sending the order was NOT tested."]})
check("P4 B1: the copy run's 'NOT tested' warnings are kept in the report", "Not tested on the copy:" in p4_nt and "was skipped" in p4_nt and "sent NO order" in p4_nt, p4_nt)
p4_shop_nf = shop("shop_noform")
p4_nf_html = SHOP_HEAD + '<h1>Checkout</h1><p>Call us to order.</p><script src="shop.js"></script></body></html>'
(p4_shop_nf / "checkout.html").write_text(p4_nf_html, "utf-8")
p4_nf2 = shop("shop_noform2", order_url="/api/order", server=order_srv(answer(200, '{"ok": true}')))
(p4_nf2 / "checkout.html").write_text(p4_nf_html, "utf-8")
p4_res_nf = fs.check_own_server(p4_nf2)
check("P4 B1: a checkout with no form on the copy: the 'NOT tested' warning reaches the report instead of being dropped",
      any("has no form" in t and "NOT tested" in t for t in p4_res_nf["not_tested"]) and p4_res_nf["shop"]["order"] == "none", str(p4_res_nf["not_tested"]) + str(p4_res_nf["shop"]))

# B2: the static "all interfaces" note alone does not skip the browser run
p4_leak = fs.check_own_server(leak)
check("P4 B2: a server that listens on all interfaces is still opened in the browser (the note does not skip it)",
      any("all network interfaces" in x for x in p4_leak["problems"]) and p4_leak["browser_ran"], str(p4_leak["problems"]) + str(p4_leak["browser_skip"]))
check("P4 B2: ... and when the browser run IS skipped (a real problem first) the report says why", "NOT opened in a browser" in p4_ft.copy_facts({"problems": ["x"], "browser_skip": "the copy already had problems (above)"})
      and "the copy already had problems (above)" in p4_ft.copy_facts({"problems": ["x"], "browser_skip": "the copy already had problems (above)"}))

# B3: on the copy a failing /api fetch is a real problem
p4_api = make("apifail", {"index.html": '<!doctype html><html lang=en><head><meta name=viewport content="width=device-width"><title>t</title></head><body><h1>Shop</h1>'
                          '<script>fetch("/api/items").then(r => r.json()).catch(() => {});</script></body></html>', "server.py": GOOD_SERVER})
p4_api_res = fs.check_own_server(p4_api)
p4_api_line = next((x for x in p4_api_res["problems"] if "api/items" in x), "")
check("P4 B3: on the copy, a /api fetch that answers 404 is a real problem, not 'needs the project's own server (not tested here)'",
      "project's own server answers 404" in p4_api_line and "not tested here" not in " ".join(p4_api_res["problems"]), str(p4_api_res["problems"]))
p4_api_plain = fs.inspect_site(make("apifail2", {"index.html": (p4_api / "index.html").read_text()}))
check("P4 B3: ... while on Fleex's simple server (no copy) the old 'needs the project's own server' warning stays",
      any("needs the project's own server" in p["text"] and p["level"] == "warn" for p in p4_api_plain["problems"]), fs.summary(p4_api_plain)[:300])

# B4: a stopped check is never PASS
s.R.cancel.set()
try:
    p4_stop = fs.inspect_site(good)
finally:
    s.R.cancel.clear()
check("P4 B4: a check the user stopped is PARTIAL, says 'stopped', and counts the pages really checked",
      p4_stop["verdict"] == "PARTIAL" and p4_stop["stopped"] and fs.pages_done(p4_stop) == 0
      and "STOPPED" in fs.summary(p4_stop) and "0 of 3 pages were checked" in fs.summary(p4_stop) and "(in a real browser: 0 page(s)" in fs.summary(p4_stop), fs.summary(p4_stop)[:300])
p4_rep = {"root": "x", "pages": ["a.html", "b.html", "c.html"], "problems": [], "requirements": [], "stopped": True, "clicks": 0, "forms": 0, "ready": [],
          "checked": ["a.html (computer)", "a.html (phone)", "b.html (computer)"]}
fs.finish(p4_rep)
check("P4 B4: ... after one page of three: 'stopped, 1 of 3 pages', PARTIAL; without the stop the same report is PASS",
      p4_rep["verdict"] == "PARTIAL" and "1 of 3 pages were checked" in fs.summary(p4_rep) and fs.finish({**p4_rep, "stopped": False})["verdict"] == "PASS")

# B5: the shop test's notes, checkout skips and unfinished tests
p4_noadd = make("noadd", {"index.html": SHOP_HEAD + "<h1>Roses</h1>", "cart.html": SHOP_HEAD + "<h1>Your cart</h1>", "checkout.html": SHOP_HEAD + "<h1>Checkout</h1>"})
p4_rep_na = fs.inspect_site(p4_noadd)
p4_sum_na = fs.summary(p4_rep_na)
check("P4 B5a: 'no Add to Cart button, so the cart was not tested' is under 'Not tested:', not 'Tested by using it (worked)'",
      "Not tested:" in p4_sum_na and "no 'Add to Cart' button found" in p4_sum_na and "Tested by using it (worked)" not in p4_sum_na
      and not any("no 'Add to Cart'" in f for f in p4_rep_na["flows"]), p4_sum_na[-500:])
p4_rep_nf = fs.inspect_site(p4_shop_nf)
check("P4 B5c: a checkout page with no form is said to be skipped, and the result is PARTIAL (not PASS)",
      p4_rep_nf["verdict"] == "PARTIAL" and any("has no form" in p["text"] and "NOT tested" in p["text"] for p in p4_rep_nf["problems"]), fs.summary(p4_rep_nf)[:500])
check("P4 B5d: 'Shop test could not finish' makes the result PARTIAL", fs._serious_warn({"text": "Shop test could not finish: boom"})
      and fs._serious_warn({"text": "Shop test: x has no form, so the checkout was skipped and sending the order was NOT tested."})
      and not fs._serious_warn({"text": "index.html has no <title>."}))
OUT_CALL_OK = OUT_CALL.replace("            self.send_response(500)\n            self.end_headers()\n            return\n", "            pass\n")
res_out_ok, _n = order_run("shop_orderout_ok", order_srv(answer(200, '{"ok": true}'), before=OUT_CALL_OK))
check("P4 B5b: a stopped outgoing call with a 500 answer is not called 'passed its checks'",
      any("example.invalid" in f and "(it answered 500)" in f and "passed its checks" not in f for f in res_out.get("flows", [])), str(res_out.get("flows")))
check("P4 B5b: ... and with a 200 answer it still is", any("example.invalid" in f and "passed its checks" in f and "so it answered 200" in f for f in res_out_ok.get("flows", [])), str(res_out_ok.get("flows")))

# ---- Phase 5a (17 Nov): the server copy is ALWAYS isolated; one request guard on the browser context ----------------------------
P5_DUMP_SERVER = '''import http.server, socketserver, os, json
PORT = 9000
d = {k: os.environ.get(k) for k in ("MY_API_KEY", "DATABASE_URL", "SMTP_HOST", "HTTP_PROXY", "PLAIN_VAR")}
for f in ("config.json", "settings.json", "sub/secrets.json", "linked/inside.txt"):
    try:
        d[f] = open(f).read()
    except OSError:
        d[f] = None
json.dump(d, open(os.environ["FLEEX_TEST_DUMP"], "w"))
PUBLIC = (".html", ".css", ".js")
class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if not self.path.split("?")[0].endswith(PUBLIC):
            self.send_error(404)
            return
        super().do_GET()
with socketserver.TCPServer(("127.0.0.1", PORT), H) as h:
    h.serve_forever()
'''
p5_dump = TMP / "p5_env_dump.json"
p5_old_env = {k: os.environ.get(k) for k in ("MY_API_KEY", "DATABASE_URL", "SMTP_HOST", "PLAIN_VAR", "FLEEX_TEST_DUMP")}
os.environ.update({"MY_API_KEY": "REAL-API-KEY-VALUE", "DATABASE_URL": "postgres://real:pw@db/prod", "SMTP_HOST": "mail.real.example",
                   "PLAIN_VAR": "plain-ok", "FLEEX_TEST_DUMP": str(p5_dump)})
p5_srv = make("p5envsrv", {"index.html": PAGE, "server.py": P5_DUMP_SERVER, "config.example.json": EXAMPLE,
                           "settings.json": '{"db_password": "REAL-DB-PASSWORD", "port": 5432}', "settings.example.json": '{"db_password": "YOUR_PASSWORD"}'})
(p5_srv / "sub").mkdir()
(p5_srv / "sub" / "secrets.json").write_text('{"token": "REAL-SUB-TOKEN"}')
p5_outside = TMP / "p5_outside_dir"
p5_outside.mkdir()
(p5_outside / "inside.txt").write_text("OUTSIDE-SECRET-VIA-LINK")
p5_junction = subprocess.run(["cmd", "/c", "mklink", "/J", str(p5_srv / "linked"), str(p5_outside)], capture_output=True).returncode == 0 if os.name == "nt" else False
if not p5_junction:
    try:
        os.symlink(p5_outside, p5_srv / "linked", target_is_directory=True)
        p5_junction = True
    except OSError:
        pass
p5_res = fs.check_own_server(p5_srv)
for k, v in p5_old_env.items():
    if v is None:
        os.environ.pop(k, None)
    else:
        os.environ[k] = v
try:
    p5_seen = json.loads(p5_dump.read_text("utf-8"))
except Exception:
    p5_seen = {}
check("P5 B14: the copy ran (no shop pages, so NOT the 'live order' mode) ", p5_res["ran"] and not p5_res["live"] and p5_seen, str(p5_res)[:300])
check("P5 B14: ... and still got no real secret in its environment (API key, DATABASE_URL, SMTP_*), only a probe; ordinary variables pass",
      p5_seen.get("MY_API_KEY") == "FLEEX-PROBE-NOT-A-REAL-SECRET" and p5_seen.get("DATABASE_URL") == "FLEEX-PROBE-NOT-A-REAL-SECRET"
      and p5_seen.get("SMTP_HOST") == "FLEEX-PROBE-NOT-A-REAL-SECRET" and p5_seen.get("PLAIN_VAR") == "plain-ok", str(p5_seen))
check("P5 B14: ... and every proxy setting points at the sink (a program that follows proxy settings reaches nothing, even when not 'live')", str(p5_seen.get("HTTP_PROXY", "")).startswith("http://127.0.0.1:"), str(p5_seen.get("HTTP_PROXY")))
check("P5 B14: ... every settings .json the copy skipped is faked (names kept, no real value), also in a sub folder",
      "REAL-DB-PASSWORD" not in str(p5_seen) and "REAL-SUB-TOKEN" not in str(p5_seen) and "db_password" in str(p5_seen.get("settings.json"))
      and "token" in str(p5_seen.get("sub/secrets.json")) and "REAL-API-KEY-VALUE" not in str(p5_seen) and real_secret not in str(p5_seen.get("config.json")), str(p5_seen))
check("P5 symlinks: a linked folder (junction or symlink) in the project is not in the copy", p5_junction and p5_seen.get("linked/inside.txt") is None
      and "OUTSIDE-SECRET-VIA-LINK" not in str(p5_seen), str(p5_seen.get("linked/inside.txt")))
check("P5 B14: the real project is untouched", "REAL-DB-PASSWORD" in (p5_srv / "settings.json").read_text("utf-8"))

# B15 / B16: the guard is on the CONTEXT, so a pop-up is guarded too, and service workers are off
p5_a_dir, p5_b_dir = TMP / "p5_site_a", TMP / "p5_site_b"
p5_a_dir.mkdir()
p5_b_dir.mkdir()
(p5_b_dir / "x.txt").write_text("from-b")
p5_srv_a, p5_base_a = s._serve_folder(p5_a_dir)
p5_srv_b, p5_base_b = s._serve_folder(p5_b_dir)
(p5_a_dir / "index.html").write_text(f'''<!doctype html><html lang=en><head><title>a</title></head><body><button id=b onclick="window.open('{p5_base_a}pop.html')">open</button></body></html>''')
(p5_a_dir / "pop.html").write_text(f"""<!doctype html><html lang=en><head><title>pop</title></head><body><script>
fetch('{p5_base_b}x.txt').then(r => r.text()).then(t => document.title = 'B-' + t).catch(() => document.title = 'B-blocked');
navigator.serviceWorker.register('/sw.js').catch(() => 0);
</script></body></html>""")
(p5_a_dir / "sw.js").write_text("self.addEventListener('fetch', () => {});")
p5_titles = {}
try:
    with sync_playwright() as pw:
        browser = s._launch(pw)
        try:
            ctx = browser.new_context(service_workers="block")
            ctx.route("**/*", lambda r: fs.guard_request(r, p5_base_a, None, False))
            page = ctx.new_page()
            page.goto(p5_base_a + "index.html")
            page.click("#b")
            for _ in range(40):
                pops = [p for p in ctx.pages if p is not page and p.url.endswith("pop.html")]
                if pops and pops[0].title().startswith("B-"):
                    break
                page.wait_for_timeout(250)      # (not time.sleep: the sync API handles the pop-up event only while it waits)
            page.wait_for_timeout(1500)
            p5_titles["popup"] = pops[0].title() if pops else None
            p5_titles["workers"] = len(ctx.service_workers)
        finally:
            browser.close()
finally:
    for srv_ in (p5_srv_a, p5_srv_b):
        srv_.shutdown()
        srv_.server_close()
check("P5 B15: a pop-up opened by the page is guarded too (another local port is blocked) and service workers are blocked",
      p5_titles.get("popup") == "B-blocked" and p5_titles.get("workers") == 0, str(p5_titles))

# FLEEX_REQ_CHECK_V1 (2026-11-17): 'no console errors' is decided by the browser's error watch, not by words on the page
ERR_REQ = "No console errors occur when loading or submitting the checkout page."
OK_PAGE = "<!doctype html><html><head><title>c</title></head><body><h1>Checkout</h1><p>Place Order</p></body></html>"
BAD_PAGE = OK_PAGE.replace("</body>", "<script>console.error('boom')</script></body>")
rep_e1 = fs.inspect_site(make("noerr_ok", {"index.html": OK_PAGE}), [ERR_REQ, "loads without JavaScript errors"], interact=False)
check("no-errors requirement: a page with no console error confirms it (the words 'console error loading' are not searched on the page)",
      len(rep_e1["requirements"]) == 2 and all(x[1] for x in rep_e1["requirements"]) and not any("error" in p["text"].lower() for p in rep_e1["problems"]), str(rep_e1["problems"]))
check("... the summary words it as seen by the browser, never 'not on any page'",
      "confirmed (the browser saw no console or JavaScript errors): " + ERR_REQ in fs.summary(rep_e1) and "not on any page" not in fs.summary(rep_e1), fs.summary(rep_e1))
check("... and it does not raise the 'shows on a computer but not on a phone' warning", not any("phone screen" in p["text"] for p in rep_e1["problems"]))
rep_e2 = fs.inspect_site(make("noerr_bad", {"index.html": BAD_PAGE}), [ERR_REQ], interact=False)
check("no-errors requirement: a real console error makes it NOT CONFIRMED and names the error and the page",
      rep_e2["requirements"][0][1] is False and rep_e2["requirements"][0][2] == ["console error on index.html"] and rep_e2["verdict"] == "FAIL"
      and "NOT CONFIRMED: " + ERR_REQ + " (console error on index.html)" in fs.summary(rep_e2), fs.summary(rep_e2))
check("... an error left out for the project's own server (later) does not count",
      fs.error_requirement_hit(ERR_REQ, [fs.Problem(level="warn", page="a.html", files=[], later=True, text="a.html (computer): console error: 404")])[1] is True)
check("... a requirement about an error MESSAGE on the page is still searched as text", not fs.no_errors_req("The form shows an error message when the phone number is empty"))

# FLEEX_CLASS_MAP_V1 (2026-11-17): a button that still has the browser's plain look is reported
PLAIN_PAGE = "<!doctype html><html><head><title>c</title><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"></head><body><h1>Cart</h1><button class=\"x\">Buy</button><button>Remove</button></body></html>"
rep_b1 = fs.inspect_site(make("btn_plain", {"index.html": PLAIN_PAGE}), [], interact=False)
warn_b1 = [p for p in rep_b1["problems"] if "plain default look" in p["text"]]
check("plain buttons: one warn per page names the class and the text of a class-less button, and it is not 'later'",
      len(warn_b1) == 1 and warn_b1[0]["level"] == "warn" and not warn_b1[0].get("later") and warn_b1[0]["text"].startswith("index.html: 2 button(s)")
      and warn_b1[0]["text"].endswith(".x, Remove"), str(rep_b1["problems"]))
check("... it does not keep an ordinary job from PASS", rep_b1["verdict"] == "PASS", rep_b1["verdict"])
rep_b2 = fs.inspect_site(make("btn_plain2", {"index.html": PLAIN_PAGE}), ["The quantity buttons are styled, not plain grey"], interact=False,
                         look_text="style the quantity buttons")
check("... a job about the look of buttons is PARTIAL because of it", rep_b2["verdict"] == "PARTIAL" and fs._serious_warn(
      [p for p in rep_b2["problems"] if "plain default look" in p["text"]][0]), rep_b2["verdict"])
STYLED_PAGE = PLAIN_PAGE.replace("</head>", "<style>.x{background:#c0392b;color:#fff;border:0;border-radius:6px}button{background:#222;color:#fff;border:1px solid #000}</style></head>")
rep_b3 = fs.inspect_site(make("btn_styled", {"index.html": STYLED_PAGE}), [], interact=False)
check("plain buttons: buttons with a background and border from the site's CSS give no warn",
      not any("plain default look" in p["text"] for p in rep_b3["problems"]), str(rep_b3["problems"]))
DRAWN_PAGE = ("<!doctype html><html><head><title>c</title><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"></head><body><h1>Cart</h1><div id=\"items\"></div>"
              "<script>document.getElementById('items').innerHTML = '<button class=\"remove-item\">Remove</button>';</script></body></html>")
rep_b4 = fs.inspect_site(make("btn_drawn", {"index.html": DRAWN_PAGE}), [], interact=False)
check("plain buttons: a button drawn by a script at load is caught",
      any("plain default look" in p["text"] and p["text"].endswith(".remove-item") for p in rep_b4["problems"]), str(rep_b4["problems"]))

# FLEEX_KEEP_HOOKS_V1 (2026-11-17): the cart page's item buttons exist only once the shop test has put a product in the cart
rep_b5 = fs.inspect_site(shop("shop_plain_items"))
warn_b5 = [p for p in rep_b5["problems"] if "plain default look" in p["text"] and p["page"] == "cart.html"]
check("plain buttons: a button that only appears once the cart has an item (Remove) is caught, once for the page",
      len(warn_b5) == 1 and "Remove" in warn_b5[0]["text"] and warn_b5[0]["level"] == "warn", str(rep_b5["problems"]))
check("... and the other pages still get their own single warn", len([p for p in rep_b5["problems"] if "plain default look" in p["text"] and p["page"] == "index.html"]) == 1)
STYLED_SHOP = shop("shop_styled_items")
(STYLED_SHOP / "cart.html").write_text((STYLED_SHOP / "cart.html").read_text().replace("<body>", "<style>button{background:#222;color:#fff;border:1px solid #000;border-radius:6px}</style><body>"))
rep_b6 = fs.inspect_site(STYLED_SHOP)
check("... a styled Remove button gives no warn for the cart page", not any("plain default look" in p["text"] and p["page"] == "cart.html" for p in rep_b6["problems"]), str(rep_b6["problems"]))

# FLEEX_JOB_SCOPE_V1 (2026-11-17): a new problem on a page goes to the job's changed script that page runs
vr_seen = {}
real_inspect, real_repair, real_pick, real_free, real_sf = fs.inspect_site, fs.repair, s.pick_coder, s._free_model, fs._site_files
vr_rep = lambda: {"verdict": "FAIL", "pages": ["catalog.html"], "clicks": 0, "forms": 0, "requirements": [], "ready": [], "mocked": [], "checked": [],
                  "problems": [{"level": "fail", "page": "catalog.html", "files": ["catalog.html"], "text": "catalog.html: Shop test: 'Add to Cart' did nothing"}]}
fs.inspect_site = lambda *a, **k: vr_rep()
fs.repair = lambda root, request, plan, todo, model, say, notes=None: vr_seen.__setitem__("todo", dict(todo)) or []
s.pick_coder, s._free_model = (lambda m: "m"), (lambda m: None)
fs._site_files = lambda root: {"catalog.html": "x", "scripts/catalog.js": "x"}
try:
    fs.verify_and_repair(TMP, "r", None, [], rounds=1, allowed={"scripts/catalog.js"}, owners_for=lambda page, text: ["scripts/catalog.js"] if page == "catalog.html" else [])
    sent = vr_seen.get("todo")
    vr_seen.clear()
    fs.verify_and_repair(TMP, "r", None, [], rounds=1, allowed={"scripts/catalog.js"})
    sent_none = vr_seen.get("todo")
finally:
    fs.inspect_site, fs.repair, s.pick_coder, s._free_model, fs._site_files = real_inspect, real_repair, real_pick, real_free, real_sf
check("verify_and_repair: a problem on catalog.html goes to scripts/catalog.js when that is the job's changed script it runs",
      sent == {"scripts/catalog.js": ["catalog.html: Shop test: 'Add to Cart' did nothing"]}, str(sent))
check("... and without owners_for it is not repaired (catalog.html is not an allowed file), as before", sent_none is None, str(sent_none))

# ---- P2.4b (2.0.41): the shop Fleex builds for a new project from a 150-entry data file (generated grid, null prices, a name at two prices) ----
NP_JS = r"""
const ORDER_URL = __ORDER__;
const saved = () => JSON.parse(localStorage.getItem('cart') || '[]');
const save = c => { localStorage.setItem('cart', JSON.stringify(c)); const n = document.getElementById('count'); if (n) n.textContent = c.length; };
fetch('data/products.json').then(r => r.json()).then(items => {
  const g = document.getElementById('grid');
  if (g) {
    g.innerHTML = items.map((p, i) => '<div class="card"><h2>' + p.name + '</h2>' + (p.price == null ? '<p>price to fill in</p>'
      : '<p>RM ' + Number(p.price).toFixed(2) + '</p><button class="buy" data-i="' + i + '">Add to Cart</button>') + '</div>').join('');
    g.querySelectorAll('.buy').forEach(b => b.addEventListener('click', () => { const p = items[b.dataset.i]; const c = saved(); c.push({name: p.name, size: '', price: p.price, qty: 1}); save(c); }));
  }
});
const list = document.getElementById('cart');
if (list) {
  const draw = () => { const c = saved(); list.innerHTML = c.map((x, i) => '<div>' + x.name + ' x' + x.qty
      + ' <button data-plus="' + i + '">+</button> <button data-rm="' + i + '">Remove</button></div>').join('');
    document.getElementById('total').textContent = 'Total: RM ' + c.reduce((t, x) => t + x.price * x.qty, 0).toFixed(2);
    list.querySelectorAll('[data-plus]').forEach(b => b.addEventListener('click', () => { const c2 = saved(); c2[b.dataset.plus].qty++; save(c2); draw(); }));
    list.querySelectorAll('[data-rm]').forEach(b => b.addEventListener('click', () => { const c2 = saved(); c2.splice(b.dataset.rm, 1); save(c2); draw(); })); };
  draw();
}
const form = document.getElementById('order');
if (form) form.addEventListener('submit', e => { e.preventDefault();
  fetch(ORDER_URL, {method: 'POST', body: JSON.stringify(saved())}).finally(() => { document.getElementById('thanks').hidden = false; }); });
"""


def np_shop(name, order_url="https://shop.example.com/api/order", server=False):
    root = make(name, {
        "index.html": SHOP_HEAD + '<h1>Generated shop</h1><div id="grid"></div><script src="shop.js"></script></body></html>',
        "cart.html": SHOP_HEAD + '<h1>Your cart</h1><div id="cart"></div><p id="total"></p><script src="shop.js"></script></body></html>',
        "checkout.html": SHOP_HEAD + '<h1>Checkout</h1><form id="order"><label>Email <input type="email" name="email" required></label><button type="submit">Place order</button></form><p id="thanks" hidden>Thank you for your order.</p><script src="shop.js"></script></body></html>',
        "shop.js": NP_JS.replace("__ORDER__", json.dumps(order_url)), **({"server.py": server if isinstance(server, str) else GOOD_SERVER} if server else {})})
    items = [{"id": f"c{i:03d}", "name": f"Bloom {i:03d}", "price": None if i % 7 == 0 else 20 + i % 5, "category": "Flowers", "variant": ""} for i in range(1, 151)]
    items[0]["price"] = 21
    items[10] = {"id": "c011", "name": "Tulip Bunch", "price": 15, "category": "Flowers", "variant": ""}
    items[11] = {"id": "c012", "name": "Tulip Bunch", "price": 25, "category": "Flowers", "variant": ""}
    (root / "data").mkdir()
    (root / "data" / "products.json").write_text(json.dumps(items), "utf-8")
    return root


np_good = fs.inspect_site(np_shop("np_shop_good"))
np_flows = " | ".join(np_good["flows"])
np_fails = [p["text"] for p in np_good["problems"] if p["level"] == "fail"]
check("P2.4b np_shop: a generated shop of 150 data entries (null prices, one name at two prices) passes the site check with no failure", not np_fails, " || ".join(np_fails)[:400])
check("P2.4b np_shop: the shop test adds an item from the generated grid and the cart holds it", "saved the product to the cart" in np_flows, np_flows)
check("P2.4b np_shop: '+' raises the total from the item's real price (21.00 -> 42.00), so a null-price entry was never added as RM0", "'+' raised the total (21.00 -> 42.00)" in np_flows, np_flows)
check("P2.4b np_shop: checkout sends the order", "sent the order" in np_flows, np_flows)
np_res = fs.check_own_server(np_shop("np_shop_srv", order_url="/api/order", server=order_srv(answer(200, '{"ok": true}')).replace('PUBLIC = (".html", ".css", ".js")', 'PUBLIC = (".html", ".css", ".js", ".json")')))
check("P2.4b np_shop: on the copy of its own server the order reaches the copy (answered 200) and nothing else fails",
      any("order from checkout.html reached the copy of the server (answered 200)" in f for f in np_res.get("flows", [])) and not np_res["problems"], f"{np_res.get('flows')} {np_res['problems']}")
np_nulls = [i for i in json.loads((TMP / "np_shop_good" / "data" / "products.json").read_text("utf-8")) if i["price"] is None]
check("P2.4b np_shop: the data really holds null-price entries and a name at two prices", len(np_nulls) >= 20 and sum(1 for i in json.loads((TMP / "np_shop_good" / "data" / "products.json").read_text("utf-8")) if i["name"] == "Tulip Bunch") == 2)

print(f"\n{sum(results)}/{len(results)} website checks passed")
sys.exit(0 if all(results) else 1)
