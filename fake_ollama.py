"""A stand-in for Ollama, for Fleex's acceptance tests: same HTTP API (tags, show, chat with streaming and tool calls, embed),
but the "model" is a small script, so runs are repeatable and need no graphics card. Nothing here is used by Fleex itself.

Each test scenario is chosen by a tag such as [T1] in the user's message. The fake model records every request it gets in
CALLS, so a test can check what Fleex really sent (which model, how big the prompt was, whether the task was still in it)."""
import json
import re
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODELS = ["defiant9b", "thinking9b", "qwen2.5-coder:7b", "bge-m3", "huihui_ai/gpt-oss-abliterated:20b-v2-q4_K_M"]
CALLS = []          # {"model", "chars", "has_task", "tools", "last", "use_mmap"}
LOADED = {}         # P1.6: the models Ollama has loaded right now (chat, embed and generate-with-prompt load; keep_alive 0 unloads)
ALL_OPTS = []       # P1.6: (path, options.use_mmap) of every call that loads a model, never cleared
STATE = {"down": False, "fail_chat": False}


def _scenario(messages):
    """The tag of the user's latest real message (Fleex adds '[time now: ...]' to those; its own reminders have none)."""
    real = [str(m.get("content", "")) for m in messages if m.get("role") == "user" and "[time now:" in str(m.get("content", ""))]
    if not real:
        real = [str(m.get("content", "")) for m in messages if m.get("role") == "user"][:1]
    if not real:
        return None, ""
    g = re.search(r"\[(T\d+[a-z]?)\]", real[-1])
    if not g and "CATALOG_2025_AI_READABLE" in real[-1]:
        return "T15", real[-1]
    if not g and ("getting leaked" in real[-1] or "shop-api" in real[-1]):
        return "T17", real[-1]
    return (g.group(1), real[-1]) if g else (None, real[-1])


def _last_tool(messages):
    for m in reversed(messages):
        if m.get("role") == "tool":
            return str(m.get("content", ""))
        if m.get("role") == "user":
            return None
    return None


def _last_user(messages):
    for m in reversed(messages):
        if m.get("role") == "user":
            return str(m.get("content", ""))
    return ""


def _tool_names(messages):
    out = []
    for m in messages:
        for t in m.get("tool_calls") or []:
            out.append(t["function"]["name"])
    return out


def call(name, **args):
    return {"tool_calls": [{"function": {"name": name, "arguments": args}}]}



# ---- the stand-in coder for the website demo (TEST 12): first versions have real-browser bugs, repairs fix them -----
_NAV = '<nav><a href="index.html">Home</a> <a href="about.html">About</a> <a href="contact.html">Contact</a></nav>'
_HEAD = '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{t}</title><link rel="stylesheet" href="style.css"></head><body>'
DEMO_GOOD = {
    "index.html": _HEAD.format(t="Bloom Flowers") + _NAV + '<h1>Bloom Flowers</h1><section class="products"><div class="card"><h2>Red roses bouquet</h2><p class="price">RM 89</p><button id="add-roses">Add to cart</button></div><div class="card"><h2>Sunflower basket</h2><p class="price">RM 65</p></div></section><p>Cart: <span id="cart-count">0</span> item(s)</p><script src="app.js"></script></body></html>\n',
    "about.html": _HEAD.format(t="About Bloom") + _NAV + '<h1>Our story</h1><p>Bloom is a family florist in Kuala Lumpur, founded in 1999. Fresh flowers every morning.</p><div class="banner"></div></body></html>\n',
    "contact.html": _HEAD.format(t="Contact Bloom") + _NAV + '<h1>Contact us</h1><form id="contact-form"><label>Your email <input type="email" name="email" required></label><label>Message <textarea name="message" required></textarea></label><button type="submit">Send</button></form><p id="thanks" hidden>Thank you! We will reply within a day.</p><script src="app.js"></script></body></html>\n',
    "style.css": "body{font-family:system-ui,sans-serif;margin:0;padding:0 16px}nav a{margin-right:12px}.products{display:flex;flex-wrap:wrap;gap:12px}.card{border:1px solid #ddd;border-radius:8px;padding:12px;max-width:100%}.banner{width:100%;max-width:900px;height:24px;background:#f9c}.price{font-weight:bold}\n",
    "app.js": "const add = document.getElementById('add-roses');\nlet cart = [];\nif (add) add.addEventListener('click', () => { cart.push('roses'); document.getElementById('cart-count').textContent = cart.length; });\nconst form = document.getElementById('contact-form');\nif (form) form.addEventListener('submit', e => { e.preventDefault(); document.getElementById('thanks').hidden = false; });\n",
}
DEMO_GOOD["privacy.html"] = _HEAD.format(t="Privacy") + _NAV + '<h1>Privacy</h1><p>We only use your email to answer your message.</p></body></html>\n'      # P2.4b (2.0.41): the engine's legal check wants a privacy page for a form
DEMO_GOOD["contact.html"] = DEMO_GOOD["contact.html"].replace("</body>", '<p><a href="privacy.html">Privacy</a></p></body>')
DEMO_FIRST = dict(DEMO_GOOD)
DEMO_FIRST["app.js"] = DEMO_GOOD["app.js"].replace("let cart = [];", "let cart;")
DEMO_FIRST["style.css"] = DEMO_GOOD["style.css"].replace(".banner{width:100%;max-width:900px;", ".banner{width:900px;")
DEMO_PLAN = {"name": "Bloom Flowers", "design": "soft pink and white, rounded cards", "files": [
    {"path": "style.css", "purpose": "shared styles"}, {"path": "index.html", "purpose": "home page with products and the cart counter"},
    {"path": "about.html", "purpose": "the shop's story"}, {"path": "contact.html", "purpose": "contact form"},
    {"path": "app.js", "purpose": "cart button and contact form"}, {"path": "privacy.html", "purpose": "privacy page"}],
    "contract": "ids: add-roses, cart-count, contact-form, thanks", "requirements": [
    "Home page with product cards and prices", "Add to cart button with a cart counter", "About page with the shop's story",
    "Contact page with a contact form"], "run": "python -m http.server 9000", "notes_for_user": "Add real photos later."}
CODER_LOG = []

# ---- TEST 20 (P2.4b, 2.0.41): a NEW shop built in steps; the plan and the pages the stand-in coder writes (the data file is written from the catalog in chunks) ----
_NP_HEAD = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{t}</title>'
            '<link rel="stylesheet" href="css/style.css"></head><body><nav><a href="index.html">Home</a> <a href="cart.html">Cart</a> <a href="checkout.html">Checkout</a> Cart: <span id="count">0</span></nav>')
NP20_JS = ("const ORDER_URL = '/api/order';\n"
           "const saved = () => JSON.parse(localStorage.getItem('cart') || '[]');\n"
           "const save = c => { localStorage.setItem('cart', JSON.stringify(c)); const n = document.getElementById('count'); if (n) n.textContent = c.length; };\n"
           "fetch('data/products.json').then(r => r.json()).then(items => {\n"
           "  const g = document.getElementById('grid');\n"
           "  if (g) { g.innerHTML = items.map((p, i) => '<div class=\"card\"><h2>' + p.name + '</h2>' + (p.price == null ? '<p>price to fill in</p>' : '<p>RM ' + Number(p.price).toFixed(2) + '</p><button class=\"buy\" data-i=\"' + i + '\">Add to Cart</button>') + '</div>').join('');\n"
           "    g.querySelectorAll('.buy').forEach(b => b.addEventListener('click', () => { const p = items[b.dataset.i]; const c = saved(); c.push({name: p.name, price: p.price, qty: 1}); save(c); })); }\n"
           "});\n"
           "const list = document.getElementById('cart');\n"
           "if (list) { const draw = () => { const c = saved(); list.innerHTML = c.map((x, i) => '<div>' + x.name + ' x' + x.qty + ' <button data-plus=\"' + i + '\">+</button> <button data-rm=\"' + i + '\">Remove</button></div>').join('');\n"
           "    document.getElementById('total').textContent = 'Total: RM ' + c.reduce((t, x) => t + x.price * x.qty, 0).toFixed(2);\n"
           "    list.querySelectorAll('[data-plus]').forEach(b => b.addEventListener('click', () => { const c2 = saved(); c2[b.dataset.plus].qty++; save(c2); draw(); }));\n"
           "    list.querySelectorAll('[data-rm]').forEach(b => b.addEventListener('click', () => { const c2 = saved(); c2.splice(b.dataset.rm, 1); save(c2); draw(); })); };\n"
           "  draw(); }\n"
           "const form = document.getElementById('order');\n"
           "if (form) form.addEventListener('submit', e => { e.preventDefault(); fetch(ORDER_URL, {method: 'POST', body: JSON.stringify(saved())}).finally(() => { document.getElementById('thanks').hidden = false; }); });\n")
NP20_FILES = {
    "css/style.css": "body{font-family:system-ui,sans-serif;margin:0;padding:0 16px}nav a{margin-right:12px}.card{border:1px solid #ddd;border-radius:8px;padding:8px;margin:6px 0}.buy{margin-top:4px}button{padding:4px 8px;background:#f9c;border:1px solid #c69;border-radius:4px}\n",
    "index.html": _NP_HEAD.format(t="Bloom shop") + '<h1>Bloom shop</h1><div id="grid"></div><script src="js/shop.js"></script></body></html>\n',
    "cart.html": _NP_HEAD.format(t="Your cart") + '<h1>Your cart</h1><div id="cart"></div><p id="total"></p><script src="js/shop.js"></script></body></html>\n',
    "checkout.html": _NP_HEAD.format(t="Checkout") + '<h1>Checkout</h1><form id="order"><label>Email <input type="email" name="email" required></label><button type="submit">Place order</button></form><p id="thanks" hidden>Thank you for your order.</p><p><a href="privacy.html">Privacy</a></p><script src="js/shop.js"></script></body></html>\n',
    "privacy.html": _NP_HEAD.format(t="Privacy") + '<h1>Privacy</h1><p>We only use your email to process your order.</p></body></html>\n',
    "js/shop.js": NP20_JS,
    "server.py": ("import http.server, socketserver, time\nPORT = 9000\nHITS = []\nRATE_LIMIT = 100  # POSTs a minute\nPUBLIC = (\".html\", \".css\", \".js\", \".json\")\n"
                  "class H(http.server.SimpleHTTPRequestHandler):\n    def do_GET(self):\n        path = self.path.split(\"?\")[0]\n"
                  "        if (path != \"/\" and not path.endswith(PUBLIC)) or path.endswith(\"config.json\"):\n            self.send_error(404)\n            return\n        super().do_GET()\n"
                  "    def do_POST(self):\n        self.rfile.read(int(self.headers.get('Content-Length') or 0))\n        HITS[:] = [t for t in HITS if time.time() - t < 60] + [time.time()]\n        if len(HITS) > RATE_LIMIT:\n            self.send_error(429)\n            return\n        self.send_response(200)\n"
                  "        self.send_header('Content-Type', 'application/json')\n        self.end_headers()\n        self.wfile.write(b'{\"ok\": true}')\n"
                  "with socketserver.TCPServer((\"127.0.0.1\", PORT), H) as h:\n    h.serve_forever()\n")}
NP20_PLAN = {"name": "Bloom Catalog Shop", "design": "soft pink and white, rounded cards", "contract": "ids: grid, cart, total, order, thanks; data/products.json is a list of name, price, category",
             "requirements": ["Shop page with a product card for every item", "Add to Cart button with a cart counter", "Cart page with a total", "Checkout form that sends the order"],
             "files": [{"path": "css/style.css", "purpose": "shared styles"}, {"path": "data/products.json", "purpose": "the products"}, {"path": "index.html", "purpose": "shop page, loads data/products.json"},
                       {"path": "cart.html", "purpose": "cart"}, {"path": "privacy.html", "purpose": "privacy page"}, {"path": "checkout.html", "purpose": "checkout form"}, {"path": "js/shop.js", "purpose": "loads data/products.json, cart and checkout"},
                       {"path": "server.py", "purpose": "serves the files and answers POST /api/order"}],
             "run": "python server.py"}


CATALOG_ITEMS = [
    {"id": 1, "name": "Fresh Flower Bouquet", "price": 120, "category": "Fresh Flowers", "image": "images/fresh.jpeg"},
    {"id": 2, "name": "Soap Rose Box", "price": 75, "category": "Soap Roses", "image": "images/soap.jpeg"},
    {"id": 3, "name": "Money Bouquet", "price": 150, "category": "Bouquets", "image": "images/money.jpeg"},
    {"id": 4, "name": "Fruit Basket", "price": 180, "category": "Hampers", "image": "images/fruit.jpeg"},
    {"id": 5, "name": "Gift Hamper Deluxe", "price": 260, "category": "Hampers", "image": "images/hamper.jpeg"}]
_CAT_HEAD = '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Catalog - Adara</title><link rel="stylesheet" href="style.css"></head><body><nav><a href="index.html">Home</a> <a href="catalog.html">Catalog</a></nav><h1>Our catalog</h1><div id="grid"></div>'
CATALOG_HTML_FIRST = _CAT_HEAD + "<script>fetch('data/products.json').then(r=>r.json()).then(d=>{d.items.forEach(p=>{const c=document.createElement('div');c.className='card';c.textContent=p.name+' RM '+p.price;document.getElementById('grid').append(c)})})</script></body></html>\n"
CATALOG_HTML_GOOD = _CAT_HEAD + "<script>fetch('data/products.json').then(r=>r.json()).then(d=>{d.forEach(p=>{const c=document.createElement('div');c.className='card';const h=document.createElement('h2');h.textContent=p.name;const pr=document.createElement('p');pr.textContent='RM '+p.price+' - '+p.category;c.append(h,pr);document.getElementById('grid').append(c)})})</script></body></html>\n"
PLANS = {
    "T15": {"kind": "job", "goal": "Use the 2025 catalog as the website's catalog", "job_type": "add_content",
            "steps": [{"title": "Put the catalog in the product data", "who": "coder", "files": ["data/products.json"],
                       "instruction": "Replace the products with every item from CATALOG_2025_AI_READABLE.md (name, price in RM, category, image)."},
                      {"title": "Show the catalog on the catalog page", "who": "coder", "files": ["catalog.html"],
                       "instruction": "Render every product from data/products.json as a card with its name, price and category."}],
            "acceptance": ["the catalog page lists Money Bouquet", "the catalog page lists Gift Hamper Deluxe", "prices are shown in RM"]},
    "T15b": {"kind": "job", "goal": "Use the big catalog as the website's product data", "job_type": "add_content",
             "steps": [{"title": "Put the catalog in the product data", "who": "coder", "files": ["data/products.json"],
                        "instruction": "Put every item of the attached catalog in data/products.json (name, price in RM, category)."}],
             "acceptance": ["every catalog item is in data/products.json"]},
    "T16": {"kind": "needs_info", "question": "Which colours would you like instead of the pink?", "goal": "change the colours",
            "job_type": "change_design", "steps": [], "acceptance": []},
}
PLANS["T17"] = {"kind": "job", "goal": "Stop the app sending users' passwords", "job_type": "security",
                "steps": [{"title": "Never send the password field", "who": "coder", "files": ["server.py"],
                           "instruction": "list_users must return users without their password; keep everything else."}],
                "acceptance": ["no password in any user list", "the tests pass"]}
LEAKY_SERVER = ('''USERS = [{"id": 1, "name": "Aina", "email": "aina@example.com", "password": "hunter2"},
         {"id": 2, "name": "Badrul", "email": "badrul@example.com", "password": "rahsia99"}]


def list_users():
    return USERS


if __name__ == "__main__":
    import flask
    app = flask.Flask(__name__)
    app.run(debug=True)
''')
SERVER_FIRST = LEAKY_SERVER.replace("    return USERS", "    return [{k: v for k, v in u.items() if k != \"pass\"} for u in USERS]")   # wrong key: still leaks
SERVER_GOOD = LEAKY_SERVER.replace("    return USERS", "    return [{k: v for k, v in u.items() if k != \"password\"} for u in USERS]").replace("debug=True", "debug=False")
PLANS["T19"] = {"kind": "job", "goal": "Add a testimonials section to the home page", "job_type": "add_content",
                "steps": [{"title": "Testimonials on the home page", "who": "coder", "files": ["index.html"],
                           "instruction": "Add a short testimonials section under the heading."}],
                "acceptance": ["the home page shows testimonials"]}
T19_PAGE = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Tasky</title></head><body><h1>Tasky planner</h1><p>Plan your week.</p>'
            '<section class="testimonials"><h2>Testimonials</h2><p>"Changed my life!" - John Doe</p></section></body></html>\n')
PLANNER_LOG = []
T15_ROOT = [""]


CHUNK_LOG = []      # P2.4a: (part number, rows answered) of every catalog chunk prompt


def coder(text):
    mc = re.search(r"^FLEEX CATALOG CHUNK (\d+)/(\d+)", text, re.M)
    if mc:      # P2.4a (2.0.19): a chunk of catalog rows ("c037 | name | variant | price | category", ? = no price): one add per row, a variant in brackets after the name
        add = []
        for _rid, name, var, price, cat in re.findall(r"^(c\d+) \| (.*?) \| (.*?) \| (.*?) \| (.*)$", text, re.M):
            add.append({"name": name + (f" ({var})" if var != "-" else ""), "price": None if price == "?" else float(price), "category": None if cat == "-" else cat})
        CHUNK_LOG.append((int(mc.group(1)), len(add)))
        return {"content": "```json\n" + json.dumps({"add": add}) + "\n```"}
    if "[T20]" in text:      # P2.4b (2.0.41): a new shop in steps: the project plan, then the files of the style and pages steps
        if "Plan a complete, working project" in text and "Now write" not in text:
            return {"content": "```json\n" + json.dumps(NP20_PLAN) + "\n```"}
        mf = re.search(r"Now write (" + "|".join(re.escape(k) for k in NP20_FILES) + "):", text)
        if mf:
            CODER_LOG.append(("write", mf.group(1)))
            return {"content": "```\n" + NP20_FILES[mf.group(1)] + "```"}
    # 1.3.14: Fleex asks for exact edits of an existing file ('You are changing X, lines a-b of n ... OLD/NEW'). The stand-in
    # works out the whole file it would have written and answers with one edit: the part shown -> that whole file.
    m = re.search(r"You are changing (\S+?), lines \d+-\d+ of \d+", text)
    if m:
        rel = m.group(1)
        after = text[m.end():]
        part = after.split("\n\n```\n", 1)[1].split("\n```\n\nMake only the changes", 1)[0] if "\n\n```\n" in after else ""
        whole = coder(text[:m.start()] + f"Now write {rel}:" + after + f"\nCurrent version of {rel}:\n```\n{part}\n```")
        block = re.search(r"```[\w]*\n(.*?)\n?```\s*$", (whole or {}).get("content", ""), re.S)
        new = block.group(1) if block else ""
        if not new.strip() or new.strip() == part.strip():
            return {"content": "NO CHANGES"}
        return {"content": f"OLD:\n```\n{part}\n```\nNEW:\n```\n{new.rstrip(chr(10))}\n```\nWHY: stand-in edit\n"}
    if "You plan jobs for Fleex" in text:
        tag = (re.search(r"\[(T\d+[a-z]?)\]", text) or [None, ""])[1] or ("T15" if "CATALOG_2025" in text else "") \
            or ("T17" if "getting leaked" in text and "shop-api" in text else "")
        PLANNER_LOG.append(tag)
        if tag in PLANS:
            return {"content": "Here is the plan.\n```json\n" + json.dumps(PLANS[tag]) + "\n```"}
        return {"content": "```json\n{\"kind\": \"question\"}\n```"}
    m6 = re.search(r"T6FILE<<(.*?)>>", text, re.S)
    if m6:
        return {"content": "```\n" + m6.group(1) + "\n```"}
    if re.search(r"Now write server\.py:", text) and "getting leaked" in text:
        fixing = "The checks after your change found" in text
        CODER_LOG.append(("repair" if fixing else "write", "server.py"))
        if fixing and "Security scan" in text.split("The checks after your change found", 1)[1][:200]:
            return {"content": "```python\n" + SERVER_FIRST.replace("debug=True", "debug=False") + "```"}   # only the scan's finding
        return {"content": "```python\n" + (SERVER_GOOD if fixing else SERVER_FIRST) + "```"}
    if re.search(r"Now write index\.html:", text) and "[T19]" in text:
        CODER_LOG.append(("write", "index.html"))
        CODER_LOG.append(("rules", "Honest claims, reviews, trust signals" in text))
        return {"content": "```html\n" + T19_PAGE + "```"}
    other = re.search(r"Now write (\S+):", text)
    if other and "CATALOG_2025" in text and other.group(1) not in ("data/products.json", "catalog.html"):
        cur = re.search(r"Current version of \S+:\n```\n(.*?)\n```", text, re.S)
        CODER_LOG.append(("untouched", other.group(1)))
        return {"content": "```\n" + (cur.group(1) if cur else "") + "\n```"}
    m15 = re.search(r"Now write (data/products\.json|catalog\.html):", text)
    if m15 and "CATALOG_2025" in text:
        rel, fixing = m15.group(1), "found these problems" in text
        CODER_LOG.append(("repair" if fixing else "write", rel))
        if rel == "data/products.json":
            old = json.loads((Path(T15_ROOT[0]) / "data" / "products.json").read_text(encoding="utf-8"))
            used = {str(p.get("id")) for p in old}
            next_id = 1
            added = []
            for product in CATALOG_ITEMS:
                while str(next_id) in used:
                    next_id += 1
                added.append({**product, "id": next_id})
                used.add(str(next_id))
            return {"content": "```json\n" + json.dumps(old + added, indent=1) + "\n```"}
        return {"content": "```html\n" + (CATALOG_HTML_GOOD if fixing else CATALOG_HTML_FIRST) + "```"}
    if "Plan a complete, working project" in text and "Now write" not in text:
        return {"content": "```json\n" + json.dumps(DEMO_PLAN) + "\n```"}
    m = re.search(r"Now write (\S+):", text)
    if m and m.group(1) in DEMO_GOOD:
        rel = m.group(1)
        fixing = "found these problems" in text
        CODER_LOG.append(("repair" if fixing else "write", rel))
        return {"content": "```\n" + (DEMO_GOOD if fixing else DEMO_FIRST)[rel] + "```"}
    return None


def brain(model, messages, tools):
    """Returns {"content": text} or {"tool_calls": [...]} (and optionally {"slow": seconds per word})."""
    tag, task = _scenario(messages)
    names = {t["function"]["name"] for t in tools or []}
    # Fleex 2: after a job the chat model reports WITHOUT tools; that call is still the chat model talking, not a helper
    report = any(m.get("role") == "system" and "You have NO tools in this reply" in str(m.get("content", "")) for m in messages)
    if not tools and not report:         # helper calls (memory, summaries, second look, coder): short and harmless
        text = "\n".join(str(m.get("content", "")) for m in messages)
        if "Answer two questions about the message." in text:      # P246 (2.0.46): the router check confirms every change (= the test_fleex stand-in)
            return {"content": '{"edit": "yes", "exact": "yes"}'}
        if "Does the user ask for the items in that file to be added to the shop as products now?" in text:      # P247 (2.0.47): the import check says no (= the test_fleex stand-in, = 2.0.46)
            return {"content": '{"import": "no"}'}
        made = coder(text)
        if made:
            return made
        if "second reviewer" in text.lower() or "review" in text.lower()[:400]:
            return {"content": "No problems found."}
        if "```" in text or "write the complete" in text.lower() or "complete code" in text.lower():
            return {"content": "```python\nprint('hello from the coder')\n```"}
        return {"content": "[]"}
    last = _last_tool(messages)
    user = _last_user(messages)
    path = (re.search(r"file: (\S+)", task) or [None, ""])[1]
    # the routine's reminders ("test it", "a second reviewer says", "go through the checklist")
    if last is None and "has not passed a test yet" in user and "test_code" in names:
        written = [t["function"]["arguments"] for m in messages for t in (m.get("tool_calls") or [])
                   if t["function"]["name"] in ("write_file", "write_code", "patch_file", "fix_code")]
        target = next((a.get("file_path") or (f"{a['folder']}/{a['filename']}" if a.get("folder") and a.get("filename") else a.get("filename")) or a.get("path") for a in reversed(written)), "")
        return call("test_code", path=target)
    if last is None and ("second reviewer" in user or "checklist" in user.lower()):
        return {"content": "Checked: the change is fine."}

    if tag == "T17":
        if "[Fleex task engine]" in user:
            if "Ask the user exactly this" in user:
                return {"content": user.split("do nothing else:", 1)[1].strip()}
            v = re.search(r"RESULT: (\w+)", user)
            return {"content": f"Fixed: the app no longer sends passwords. Result: {v.group(1) if v else '?'}."}
        return {"content": "Which app do you mean?"}
    if tag == "T19":
        if "[Fleex task engine]" in user:
            v = re.search(r"RESULT: (\w+)", user)
            new = user.split("NEW since this job", 1)[1].split("Already open", 1)[0] if "NEW since this job" in user else ""
            old = user.split("Already open before this job", 1)[1][:3000] if "Already open before this job" in user else ""
            return {"content": f"Added the testimonials. new-fake-reviews={'Made-up reviews' in new} old-soc2={'SOC 2' in old} "
                               f"soc2-blamed={'SOC 2' in new}. Result: {v.group(1) if v else '?'}."}
        return {"content": "ok"}
    if tag in ("T15", "T15b", "T16", "T20"):
        if "[Fleex task engine]" in user:   # the engine did the job (or says what to ask): just report
            if "Ask the user exactly this" in user:
                return {"content": user.split("do nothing else:", 1)[1].strip()}
            v = re.search(r"RESULT: (\w+)", user)
            return {"content": f"Done: the catalog is now on the website. Result: {v.group(1) if v else '?'}."}
        # without the engine: what brain-9b did on its own (reads the file, writes the data itself, says done)
        if last is None:
            return call("read_file", file_path=(re.search(r"\[([^\]]+\.md)\]", task) or [None, ""])[1])
        if "products.json" not in " ".join(_tool_names(messages)) and not any(
                t["function"]["name"] == "write_file" for m in messages for t in (m.get("tool_calls") or [])):
            return call("write_file", file_path=f"{T15_ROOT[0]}/data/products.json", content='[{"name": "Money Bouquet"}]')
        return {"content": "I added the catalog to the website."}
    if tag == "T12":  # a complete multi-page website, from the request to the final check
        if "[Fleex task engine]" in user:   # P2.4b (2.0.41): a new website takes the new-project route: the engine asked its question or built it; just report
            if "Ask the user exactly this" in user:
                return {"content": user.split("do nothing else:", 1)[1].strip()}
            v = re.search(r"RESULT: (\w+)", user)
            return {"content": f"I built the Bloom website (home, about and contact pages). Result: {v.group(1) if v else '?'}."}
        if last is None and "[time now:" in user:
            return call("build_project", request=task.split("folder:")[0].replace("[T12]", "").strip(), folder="bloom-demo")
        if last is not None:
            v = re.search(r"WEBSITE CHECK: (\w+)", last)
            return {"content": f"I built the Bloom website (home, about and contact pages). Website check: {v.group(1) if v else 'not run'}."}
        return {"content": "Checked: the change is fine."}
    if tag == "T14":
        return {"content": " ".join(f"word{i}" for i in range(40)) + " END-OF-T2", "slow": 0.6}
    if tag == "T11":  # behaves like brain-9b did: one read, then an answer about "the last function"
        tool_results = [str(m.get("content", "")) for m in messages if m.get("role") == "tool"]
        if "you only saw part of a file" in user and last is None:
            return call("file_outline", file_path=path)
        if last is not None and last.startswith("Outline of"):
            line = re.search(r"Last entry: line (\d+)", last)
            return call("read_file", file_path=path, start_line=int(line.group(1)) if line else 1)
        if last is None:
            return call("read_file", file_path=path)
        outline = next((r for r in tool_results if r.startswith("Outline of")), "")
        if outline:
            name = re.search(r"Last entry: line \d+ function (\w+)", outline)
            return {"content": f"The last function is {name.group(1) if name else '?'}."}
        names = re.findall(r"^\d+: def (\w+)", last, re.M)
        return {"content": f"The last function is {names[-1] if names else '?'}."}
    if tag == "T1b":  # reads a huge file one chunk after another and never stops by itself
        m = re.search(r"start_line=(\d+)", last or "")
        return call("read_file", file_path=path, **({"start_line": int(m.group(1))} if m else {}))
    if tag == "T1":   # read a long file to the end, then report the word on its last line
        if last is None:
            return call("read_file", file_path=path)
        m = re.search(r"start_line=(\d+)", last)
        if m and "[End of file" not in last:
            return call("read_file", file_path=path, start_line=int(m.group(1)))
        word = re.findall(r"CODEWORD=(\w+)", last)
        return {"content": f"The last line holds the code word {word[-1] if word else '(not found)'}."}
    if tag == "T2":   # a slow answer, so the user can switch chats while it is written
        return {"content": " ".join(f"word{i}" for i in range(40)) + " END-OF-T2", "slow": 0.12}
    if tag in ("T3", "T10b"):   # needs a shell command (asks for approval)
        if last is None:
            cmd = "echo approved-123" if tag == "T3" else "del important.txt"
            return call("execute_shell_command", command=cmd)
        return {"content": "Shell said: " + last[:200]}
    if tag == "T10a":  # auto-approve on: a plain command, then a destructive one
        done = _tool_names(messages)
        if not done:
            return call("execute_shell_command", command="echo plain-ok")
        if len(done) == 1:
            return call("execute_shell_command", command="del important.txt")
        return {"content": "Results: " + " | ".join(str(m.get('content', ''))[:60] for m in messages if m.get("role") == "tool")}
    if tag == "T10c":  # tries to overwrite Fleex's own data file
        if last is None:
            return call("write_file", file_path=path, content="reset by the agent")
        return {"content": "write_file said: " + last[:200]}
    if tag == "T4":   # makes a picture (the options card appears)
        if last is None:
            return call("make_image", prompt="a red apple on a table")
        return {"content": "Done: " + last[:300]}
    if tag == "T6":   # a small multi-file website, then the test the routine asks for
        folder = (re.search(r"folder: (\S+)", task) or [None, ""])[1]
        files = {"index.html": "<!doctype html><html><head><link rel=\"stylesheet\" href=\"style.css\"></head><body><h1 id=t>Shop</h1><script src=\"app.js\"></script></body></html>\n",
                 "style.css": "body{font-family:sans-serif}\nh1{color:#333}\n",
                 "app.js": "document.getElementById('t').textContent='Shop ready';\n"}
        done = [t["function"]["arguments"].get("filename") for m in messages for t in (m.get("tool_calls") or [])
                if t["function"]["name"] == "write_code"]
        if last is None:
            return call("write_file", file_path=f"{folder}/index.html", content=files["index.html"])
        if len(done) < 3:
            name = list(files)[len(done)]
            return call("write_code", task=f"Create {name} exactly with this content. T6FILE<<{files[name]}>>", filename=name, folder=folder)
        return {"content": f"Made index.html, style.css and app.js in {folder}."}
    if tag == "T7":   # asks the coder (whose configured model is not installed)
        if last is None:
            folder = (re.search(r"folder: (\S+)", task) or [None, ""])[1]
            return call("write_code", task="print hello", filename=f"{folder}/hello.py")
        return {"content": "Coder said: " + last[:200]}
    if tag == "T8":   # first only announces the step; does it after the nudge
        if last is None and "Go on" not in user:
            return {"content": "Let me read the file now."}
        if last is None:
            return call("read_file", file_path=path)
        return {"content": "The file says: " + last[:80]}
    if tag == "T8b":  # keeps announcing and never does it
        return {"content": "Let me check that file next."}
    if tag == "T9":   # the model server fails in the middle of the run
        if last is None:
            return call("list_directory", dir_path=".")
        return {"fail": True}
    return {"content": "Hello! [plain answer]"}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def do_GET(self):
        if STATE["down"]:
            self.close_connection = True
            return
        if self.path.startswith("/api/tags"):
            return self._json({"models": [{"name": m, "model": m, "size": 5_000_000_000, "details": {}} for m in MODELS]})
        if self.path.startswith("/api/ps"):
            return self._json({"models": [{"name": m + ":latest", "model": m + ":latest", "size": 5_000_000_000,
                                           "size_vram": 5_000_000_000, "details": {}} for m in list(LOADED)]})
        if self.path.startswith("/api/version"):
            return self._json({"version": "0.0-fake"})
        return self._json({}, 404)

    def do_POST(self):
        b = self._body()
        if STATE["down"]:
            return self._json({"error": "fake ollama is down"}, 503)
        if self.path.startswith("/api/show"):
            return self._json({"capabilities": ["completion", "tools"], "model_info": {}, "details": {}})
        if self.path.startswith("/api/embed"):
            inp = b.get("input") or []
            inp = [inp] if isinstance(inp, str) else inp
            LOADED[str(b.get("model", "")).removesuffix(":latest")] = True
            ALL_OPTS.append((self.path, (b.get("options") or {}).get("use_mmap", "missing")))
            return self._json({"embeddings": [[(hash(w) % 7) / 7.0 for w in (str(t) + " a b c d e f g h").split()[:8]] for t in inp]})
        if self.path.startswith("/api/generate"):
            name = str(b.get("model", "")).removesuffix(":latest")
            if b.get("prompt"):
                LOADED[name] = True
                ALL_OPTS.append((self.path, (b.get("options") or {}).get("use_mmap", "missing")))
            elif b.get("keep_alive") in (0, "0", "0s"):
                LOADED.pop(name, None)
            return self._json({"response": "", "done": True})
        if self.path.startswith("/api/pull") or self.path.startswith("/api/delete"):
            return self._json({"status": "success"})
        if not self.path.startswith("/api/chat"):
            return self._json({}, 404)
        model, msgs, tools = b.get("model"), b.get("messages") or [], b.get("tools") or []
        tag, task = _scenario(msgs)
        chars = sum(len(str(m.get("content", ""))) for m in msgs)
        CALLS.append({"model": model, "chars": chars, "tag": tag, "tools": len(tools),
                      "has_task": bool(task) and any(task[:60] in str(m.get("content", "")) for m in msgs),
                      "num_ctx": (b.get("options") or {}).get("num_ctx"), "use_mmap": (b.get("options") or {}).get("use_mmap", "missing")})
        ALL_OPTS.append((self.path, CALLS[-1]["use_mmap"]))
        if model not in MODELS and model.removesuffix(":latest") not in MODELS:
            return self._json({"error": f"model '{model}' not found, try pulling it first"}, 404)
        LOADED[model.removesuffix(":latest")] = True
        if STATE["fail_chat"]:
            STATE["fail_chat"] = False
            return self._json({"error": "llama runner process has terminated: exit status 2"}, 500)
        out = brain(model, msgs, tools)
        if out.get("fail"):
            return self._json({"error": "llama runner process has terminated: exit status 2"}, 500)
        if any("[Big file" in str(m.get("content", "")) for m in msgs if m.get("role") == "tool"):
            CALLS[-1]["saw_hint"] = True
        if any("You plan jobs for Fleex" in str(m.get("content", "")) for m in msgs):
            CALLS[-1]["planner"] = True
        if any("left out to save memory" in str(m.get("content", "")) for m in msgs if m.get("role") == "tool"):
            CALLS[-1]["shortened"] = True
        stream = b.get("stream", True)
        base = {"model": model, "created_at": "2026-11-02T00:00:00Z"}
        final = {**base, "message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop",
                 "total_duration": 1, "load_duration": 1, "prompt_eval_count": chars // 3, "prompt_eval_duration": 1,
                 "eval_count": 10, "eval_duration": 10_000_000}
        if not stream:
            msg = {"role": "assistant", "content": out.get("content", "")}
            if out.get("tool_calls"):
                msg["tool_calls"] = out["tool_calls"]
            return self._json({**final, "message": msg})
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def send(obj):
            data = (json.dumps(obj) + "\n").encode()
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()

        try:
            if out.get("tool_calls"):
                send({**base, "message": {"role": "assistant", "content": "", "tool_calls": out["tool_calls"]}, "done": False})
            else:
                words = out.get("content", "").split(" ")
                for i, w in enumerate(words):
                    send({**base, "message": {"role": "assistant", "content": w + (" " if i < len(words) - 1 else "")}, "done": False})
                    if out.get("slow"):
                        time.sleep(out["slow"])
            send(final)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


def start(port):
    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__":
    import sys
    start(int(sys.argv[1]) if len(sys.argv) > 1 else 11555)
    print("fake ollama running; Ctrl+C to stop")
    while True:
        time.sleep(3600)
