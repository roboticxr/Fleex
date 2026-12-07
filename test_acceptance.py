"""Fleex acceptance tests: the real server.py + fleex_core.py + index.html, driven end to end, with fake_ollama.py in place
of Ollama (so no graphics card and no real model is used). Run:  python test_acceptance.py
Needs:  pip install playwright  and  python -m playwright install chromium   (the UI tests are skipped without it).

Everything runs on a throw-away copy of the program in a temporary folder, on ports 8765 / 11555: your real chats,
memories, library and settings are never opened. Real-model behaviour (how well brain-9b plans) is NOT tested here."""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fake_ollama  # noqa: E402

PORT, OPORT = 8765, 11555
BASE = f"http://127.0.0.1:{PORT}"
RESULTS = []


def report(n, name, status, detail=""):
    RESULTS.append({"test": n, "name": name, "status": status, "detail": detail})
    print(f"{status:<11} TEST {n:<3} {name}" + (f"  -- {detail}" if detail else ""), flush=True)


# ------------------------------------------------------------------------------------------------ the server copy
BOX = Path(tempfile.mkdtemp(prefix="fleex_accept_"))
SRC = Path(os.environ.get("FLEEX_SRC") or HERE)   # FLEEX_SRC=<folder> tests another copy (e.g. the version before the overhaul)
for n in ("server.py", "qwen_agent.py", "fleex_core.py", "fleex_site.py", "fleex_task.py", "fleex_catalog.py", "fleex_legal.py", "fleex_watch.py", "index.html"):
    if (SRC / n).exists():
        shutil.copy2(SRC / n, BOX / n)
if (SRC / "parts").is_dir():       # Fleex 2: the server's program is in parts/NN_name.py
    shutil.copytree(SRC / "parts", BOX / "parts", ignore=shutil.ignore_patterns("__pycache__"))
WORK = BOX / "work"
WORK.mkdir()
SD = BOX / "sd"
(SD / "bin").mkdir(parents=True)
(SD / "models").mkdir()
FAKE_SD = r'''#!/usr/bin/env python3
import sys, time, zlib, struct
a = sys.argv[1:]
out = a[a.index("-o") + 1]
def png(w, h, v):
    raw = b"".join(b"\x00" + bytes([v]) * w for _ in range(h))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
for i in range(1, 9):
    sys.stdout.write("\r  |=====| %d/8 - 0.05s/it" % i); sys.stdout.flush(); time.sleep(0.03)
sys.stdout.write("\n")
W, H = int(a[a.index("-W") + 1]), int(a[a.index("-H") + 1])
open(out, "wb").write(png(W, H, 200))
'''
(BOX / "srv.py").write_text(f'''import sys, logging
sys.path.insert(0, r"{BOX}")
import server as s
import fleex_core; fleex_core.LEASE.read_ram_gb = lambda: 64.0   # P1.6: the lease never asks the real RAM
import os; fleex_core.NEW_PROJECT_ON = os.environ.get("FLEEX_TEST_NP") == "1"   # 2.0.42: the new-project route is off by default; the np tests start the server with it on
from pathlib import Path
s.ALLOWED_HOSTS.update({{"127.0.0.1:{PORT}"}})
s.CODE_DIR = Path(r"{WORK}")
s.qa.OWN_DIR = Path(r"{BOX}") / "parts"   # the projects folder (work) sits inside this copy, so only its program files count as Fleex's own
s.SD_DIR = r"{SD}"
for n in (s.SD_DIFFUSION, s.SD_LLM, s.SD_VAE):
    (Path(s.SD_DIR) / "models" / n).write_bytes(b"x")
exe = Path(s.SD_DIR) / "bin" / "sd-cli.exe"
exe.write_text("stand-in")                     # only has to exist; the stand-in below is what really runs
fake = Path(s.SD_DIR) / "bin" / "fake_sd.py"
fake.write_text({FAKE_SD!r})
_real_run_sd = s._run_sd
s._run_sd = lambda cmd, label="Drawing": _real_run_sd([sys.executable, str(fake)] + list(cmd[1:]), label)   # works on Windows too
s.unload_models = lambda: None
import uvicorn
uvicorn.run(s.app, host="127.0.0.1", port={PORT}, log_level="warning")
''')
PROC = {"p": None, "np": "0"}


def start_server():
    (BOX / "home" / "Downloads").mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "OLLAMA_HOST": f"http://127.0.0.1:{OPORT}", "PYTHONUNBUFFERED": "1",
           "HOME": str(BOX / "home"), "USERPROFILE": str(BOX / "home"), "FLEEX_TEST_NP": PROC["np"]}
    log = open(BOX / "server.log", "a")
    PROC["p"] = subprocess.Popen([sys.executable, "-W", "ignore", str(BOX / "srv.py")], cwd=str(BOX), env=env, stdout=log, stderr=log)
    for _ in range(300):
        try:
            if "chats" in get("/api/data"):
                return
        except Exception:
            time.sleep(0.2)
    raise SystemExit("the server did not start; see " + str(BOX / "server.log"))


def stop_server():
    p = PROC["p"]
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(10)
        except Exception:
            p.kill()


H = {"Origin": BASE, "Content-Type": "application/json"}


def get(path):
    with urllib.request.urlopen(urllib.request.Request(BASE + path, headers=H), timeout=20) as r:
        return json.loads(r.read() or b"{}")


def post(path, body, stream=False):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), headers=H, method="POST")
    try:
        r = urllib.request.urlopen(req, timeout=120)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")
    if not stream:
        return r.status, json.loads(r.read() or b"{}")
    events = []
    for line in r:
        line = line.decode().strip()
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return r.status, events


def chat(cid, text, auto=False, model="defiant9b"):
    return post("/api/chat", {"chat_id": cid, "text": text, "model": model, "auto": auto, "learn": False, "think": "off"}, stream=True)[1]


def answer_of(events):
    return "".join(e.get("text", "") for e in events if e["type"] == "delta")


def wait_free(t=30):
    for _ in range(int(t * 10)):
        if not get("/api/data").get("running"):
            return True
        time.sleep(0.1)
    return False


# ------------------------------------------------------------------------------------------------ tests (HTTP)
def t1_large_file():
    big = WORK / "big_file.py"
    rows = [f"line_{i} = '{'x' * 90}'  # filler {i}" for i in range(1, 1200)] + ["# CODEWORD=PINEAPPLE42"]
    big.write_text("\n".join(rows))
    fake_ollama.CALLS.clear()
    ev = chat("acc1", f"[T1] What code word is on the last line? file: {big}")
    reads = [e for e in ev if e["type"] == "tool" and e["name"] == "read_file"]
    calls = [c for c in fake_ollama.CALLS if c["tag"] == "T1" and c["tools"]]
    budget = (calls[0]["num_ctx"] or 16384) * 3.0 if calls else 0
    biggest = max(c["chars"] for c in calls) if calls else 0
    hint = any(c.get("saw_hint") for c in calls)
    ok = "PINEAPPLE42" in answer_of(ev) and all(c["has_task"] for c in calls) and biggest < budget and hint
    report(1, "Large-file inspection (read to the end)", "PASS" if ok else "FAIL",
           f"{len(reads)} read_file calls through a 1,200-line file (134 KB); biggest prompt {biggest:,} chars "
           f"(limit ~{int(budget):,}); task still in every call: {all(c['has_task'] for c in calls)}; big-file hint given: {hint}; "
           f"answer: {answer_of(ev)[-50:]!r}")
    huge = WORK / "huge_file.py"
    huge.write_text("\n".join(f"row_{i} = '{'y' * 100}'" for i in range(1, 6000)))
    ev = chat("acc1b", f"[T1b] Go through this whole file. file: {huge}")
    st = [e["state"] for e in ev if e["type"] == "state"][-1:]
    note = any(e["type"] == "info" and "step limit" in e.get("text", "") for e in ev)
    errors = [e for e in ev if e["type"] == "error"]
    ok = st == ["incomplete"] and note and not errors and wait_free(10)
    report("1b", "Large-file inspection (step limit reached)", "PASS" if ok else "FAIL",
           f"6,000-line file read chunk by chunk: run ended as {st} with an honest note={note}, no crash={not errors}")


def t11_last_function():
    big = WORK / "big_module.py"
    big.write_text("\n".join(f"def helper_{i}(x):\n    return x + {i}\n" for i in range(1, 2500)) + "\ndef the_real_last_one():\n    return 'end'\n")
    fake_ollama.CALLS.clear()
    ev = chat("acc11", f"[T11] What is the last function in big_module.py? file: {big}")
    tools = [e["name"] for e in ev if e["type"] == "tool"]
    calls = [c for c in fake_ollama.CALLS if c["tag"] == "T11" and c["tools"]]
    first_whole = not any(c.get("shortened") for c in calls)
    ctx = {c["num_ctx"] for c in calls}
    ok = "the_real_last_one" in answer_of(ev) and tools[:3] == ["read_file", "file_outline", "read_file"] and first_whole and ctx == {24576}
    report(11, "'What is the last function' (the real-model failure)", "PASS" if ok else "FAIL",
           f"tools: {tools}; nothing shortened: {first_whole}; chat context: {sorted(ctx)}; answer: {answer_of(ev)[-60:]!r}")


def _np_answer(cid, text):
    """P2.4b: send the answer to a new project's one question and approve every card that comes (a thread, like the catalog tests): (events, cards)."""
    import threading
    box, cards = [], []
    th = threading.Thread(target=lambda: box.append(chat(cid, text)))
    th.start()
    t_end = time.monotonic() + 600
    while th.is_alive() and time.monotonic() < t_end:
        try:
            card = get("/api/run/state").get("pending")
        except Exception:
            card = None
        if card and card.get("type") == "approval" and card["id"] not in [c["id"] for c in cards]:
            cards.append(card)
            post("/api/approve", {"ok": True, "id": card["id"]})
        time.sleep(0.2)
    th.join(30)
    return (box[0] if box else []), cards


def _np_records(folder):
    """The new-project parent record(s) in the server copy's jobs folder and their child records, oldest first."""
    metas = [json.loads(p.read_text("utf-8")) for p in sorted((BOX / "jobs").glob("*/job.json"))] if (BOX / "jobs").exists() else []
    parents = [m for m in metas if m.get("kind") == "new_project" and Path(m.get("root", "")).name == folder]
    return parents, [[m for m in metas if m.get("parent") == par["job_id"]] for par in parents]


def t12_website():
    fake_ollama.CODER_LOG.clear()
    t0 = time.monotonic()
    ev = chat("acc12", "[T12] Build me a website for my flower shop Bloom: a home page with flower products and prices and an add "
                       "to cart button with a cart counter, an about page with our story, and a contact page with a form. folder: bloom-demo")
    secs = time.monotonic() - t0
    root = WORK / "bloom-demo"
    result = next((e.get("text", "") for e in ev if e["type"] == "result" and "Built '" in e.get("text", "")), "")
    info = [e.get("text", "") for e in ev if e["type"] == "info" and "Website check" in e.get("text", "")]
    first_check = "WEBSITE CHECK" in result
    repaired = sorted({r for k, r in fake_ollama.CODER_LOG if k == "repair"})
    files_ok = all((root / n).read_text("utf-8") == fake_ollama.DEMO_GOOD[n] for n in ("app.js", "style.css"))
    saved = get("/api/chats/acc12")["msgs"][-1]
    ok = ("WEBSITE CHECK: PASS" in result and "after 1 repair round" in result and {"app.js", "style.css"} <= set(repaired)
          and files_ok and info and "PASS" in info[-1] and "Website check: PASS" in answer_of(ev)
          and any("Website check: PASS" in x.get("text", "") for x in saved.get("trace", [])))
    found = re.findall(r"- (found|NOT CONFIRMED): (.+)", result)
    report(12, "Multi-page website: request -> build -> real-browser check -> repair -> check -> PASS", "PASS" if ok else "FAIL",
           f"{len(list(root.glob('*.html')))} pages; first check found the bugs and the coder repaired {repaired}; final: "
           f"{(re.search(r'WEBSITE CHECK: [^\n]+', result) or [''])[0][:160]}; features: {found}; info shown: {info[-1:]}; {secs:.0f} s")




def t12np_website():
    """P2.4b (2.0.41; since 2.0.42 it runs with the route switched ON, see np_on), rewritten on purpose (D1): a new website request takes the new-project route. One question, the answer, ONE card (step 1 of 1, build),
    the engine's real-browser check and one repair round, RESULT: PASS, and a parent record with one child."""
    fake_ollama.CODER_LOG.clear()
    t0 = time.monotonic()
    first = chat("acc12b", "[T12] Build me a website for my flower shop Bloom: a home page with flower products (red roses bouquet RM 89, pink tulips RM 65) and an add "
                          "to cart button with a cart counter, an about page with our story, and a contact page with a form. folder: bloom-np12")
    asked = answer_of(first)
    ev, cards = _np_answer("acc12b", "[T12] Shop name is Bloom. Call 012-345 6789. Delivery in KL RM10. Customers pay by bank transfer. Use those two products.")
    secs = time.monotonic() - t0
    root = WORK / "bloom-np12"
    infos = "\n".join(e.get("text", "") for e in ev if e["type"] == "info")
    repaired = sorted({r for k, r in fake_ollama.CODER_LOG if k == "repair"})
    files_ok = all((root / n).exists() and (root / n).read_text("utf-8") == fake_ollama.DEMO_GOOD[n] for n in ("app.js", "style.css"))
    parents, kids = _np_records("bloom-np12")
    ok = ("phone number or email" not in asked and "how customers pay" not in asked and "what you sell" in asked   # P265 D2: only the products are asked (prices that are no readable list); the shop details show on the card
          and len(cards) == 1 and "step 1 of 1 (build)" in cards[0]["command"] and files_ok and {"app.js", "style.css"} <= set(repaired)
          and "Job result: PASS" in infos and "Result: PASS" in answer_of(ev) and len(parents) == 1 and parents[0]["state"] == "done" and len(kids[0]) == 1)
    if not ok:
        print("T12 DIAGNOSTIC INFO EVENTS:" + chr(10) + infos + chr(10) + answer_of(ev)[-600:], flush=True)
    report("12b", "Multi-page website: new-project route -> one question -> ONE card -> build -> real-browser check -> repair -> PASS (P2.4b)", "PASS" if ok else "FAIL",
           f"question: {asked[-160:]!r}; cards {len(cards)}; repaired {repaired}; result: {[l for l in infos.splitlines() if 'Job result' in l][-1:]}; "
           f"parents {len(parents)}, children {[len(k) for k in kids]}; {secs:.0f} s")


def np_on_server(on):
    """2.0.42: restart the server copy with the new-project route on or off (state on disk stays; the tests use their own chats and folders)."""
    stop_server()
    if on:
        shutil.rmtree(WORK / "bloom-demo", ignore_errors=True)   # the flag-off T12 leaves a Bloom shop; a second 'Bloom' request would otherwise count as an edit of that existing project
    PROC["np"] = "1" if on else "0"
    start_server()


def t20_new_project():
    """P2.4b (2.0.41): a NEW shop with a 150-row catalog over the whole route: one question, the answer, three cards (scaffold, data, pages), the data file written in
    chunks with exact coverage, the pages checked in a real browser; a parent record with three children."""
    pad = "".join(f"word{j:02d} " for j in range(36))
    rows = [(f"Bloom {i:03d} {pad}", f"{10 + i % 7} cm — RM{20 + i}") for i in range(1, 151)]
    rows[2], rows[3] = rows[0], rows[1]
    for k, (n, d) in enumerate((("Rose Bouquet", "12 stems — RM85"), ("Rose Bouquet", "24 stems — RM150"), ("Rose Bouquet", "36 stems — RM210"))):
        rows[20 + k] = (n, d)
    for k, (n, d) in enumerate((("Soap Roses (L)", "RM65"), ("Soap Roses (L)", "RM80"), ("Soap Roses (L)", "RM110"))):
        rows[40 + k] = (n, d)
    rows[80] = ("Premium Box", "RM150–RM180")
    rows[100] = ("Peony Bouquet", "on request")
    text = "# CATALOG NEW — AI-Readable Edition\n\n> prose before the tables.\n\n"
    for k in range(0, 150, 10):
        text += f"## Page {k // 10 + 2} — Section {k // 10}\n\n| Item / product | Details / price |\n|---|---|\n" + "\n".join(f"| {a} | {b} |" for a, b in rows[k:k + 10]) + "\n\n"
    (BOX / "home" / "Downloads" / "CATALOG_NEW.md").write_text(text, encoding="utf-8")
    fake_ollama.CHUNK_LOG.clear()
    fake_ollama.CODER_LOG.clear()
    t0 = time.monotonic()
    first = chat("acc20", "[T20] build me a new shop for my flower business with this catalog [Downloads\\CATALOG_NEW.md]")
    asked = answer_of(first)
    ev, cards = _np_answer("acc20", "[T20] folder: bloom-np. Shop name is Bloom. Call 012-345 6789. Delivery in KL RM10. Customers pay by bank transfer. no price")
    root = WORK / "bloom-np"
    data = json.loads((root / "data" / "products.json").read_text(encoding="utf-8")) if (root / "data" / "products.json").exists() else []
    infos = "\n".join(e.get("text", "") for e in ev if e["type"] == "info")
    chunks = [n for n, _r in fake_ollama.CHUNK_LOG]
    parents, kids = _np_records("bloom-np")
    # the pages step is PARTIAL by the existing rule for a page that calls its own server's API (the copy of the server covers it); the shop flow is read from the notes the chat model got
    flow_line = any("the order from checkout.html reached the copy of the server" in q.read_text("utf-8", errors="replace") for q in (BOX / "model_calls").glob("*brain*.txt"))
    ok = ("Premium Box" in asked and "Peony Bouquet" in asked and "folder" in asked and len(cards) == 4 and "server" in cards[3]["command"].lower()
          and all(f"step {k} of 3 ({st})" in c["command"] for k, st, c in zip((1, 2, 3), ("scaffold", "data", "pages"), cards))
          and len(chunks) >= 6 and len(data) == 148 and sum(1 for p in data if p.get("price") is None) == 2 and (root / "FLEEX.md").exists()
          and "CATALOG: all 146 priced items" in infos and "Job result: FAIL" not in infos and "Job result: PASS" in infos and flow_line
          and len(parents) == 1 and parents[0]["state"] == "open" and [k.get("stage") for k in kids[0]] == ["scaffold", "data", "pages"])      # 2.0.61: the pages step is PARTIAL, and only PASS is done, so the parent stays open
    if not ok:
        print("T20 DIAGNOSTIC INFO EVENTS:\n" + infos, flush=True)
    report("20b", "New shop with a 150-row catalog: one question, three cards, chunks, exact coverage, parent + 3 children (P2.4b)", "PASS" if ok else "FAIL",
           f"question: {asked[-120:]!r}; cards {len(cards)}; chunk prompts {len(chunks)}; entries {len(data)}; "
           f"catalog line: {[l for l in infos.splitlines() if 'CATALOG' in l][:1]}; result: {[l for l in infos.splitlines() if 'Job result' in l][-1:]}; "
           f"parents {len(parents)}, children {[[k.get('stage') for k in c] for c in kids]}; {time.monotonic() - t0:.0f} s")


def t6_multi_file():
    folder = WORK / "shop"
    folder.mkdir(exist_ok=True)
    fake_ollama.CALLS.clear()
    ev = chat("acc6", f"[T6] Make a tiny shop page with separate html, css and js. folder: {folder}")
    made = sorted(p.name for p in folder.iterdir()) if folder.exists() else []
    tested = any(e["type"] == "tool" and e["name"] == "test_code" for e in ev)
    refused = any("Not written" in e.get("text", "") for e in ev if e["type"] == "result")
    coder_calls = [c for c in fake_ollama.CALLS if not c["tools"] and c["model"] == "qwen2.5-coder:7b"]
    ok = made == ["app.js", "index.html", "style.css"] and "style.css" in (folder / "index.html").read_text() and tested and refused and len(coder_calls) >= 3
    report(6, "Multi-file coding goes to the coding model", "PASS" if ok else "FAIL",
           f"files: {made}; the chat model's own write_file was redirected: {refused}; coder calls: {len(coder_calls)}; tested: {tested}; "
           f"tools: {[e['name'] for e in ev if e['type'] == 'tool']}")


def _demo_project(name):
    root = WORK / name
    if root.exists():
        shutil.rmtree(root)
    (root / "data").mkdir(parents=True)
    head = '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{}</title><link rel="stylesheet" href="style.css"></head><body><nav><a href="index.html">Home</a> <a href="catalog.html">Catalog</a></nav>'
    (root / "index.html").write_text(head.format("Adara") + "<h1>Adara Gifts</h1><p>Flowers and gifts in Kuala Lumpur.</p></body></html>\n")
    (root / "catalog.html").write_text(head.format("Catalog - Adara") + "<h1>Our catalog</h1><div class=card>Romantic Rose RM 85</div></body></html>\n")
    (root / "style.css").write_text("body{font-family:system-ui,sans-serif;margin:0;padding:0 16px}.card{border:1px solid #ddd;padding:8px;margin:6px 0}\n")
    (root / "data" / "products.json").write_text('[{"id": 1, "name": "Romantic Rose", "price": 85}]\n')
    (root / "FLEEX.md").write_text("# Adara\n\n## Standing rules\n- Prices in RM.\n")
    return root


def _planner_name():
    """The planner Fleex is set to use: TASK_PLANNER in fleex_task.py (None = the reviewer, gpt-oss)."""
    m = re.search(r'^TASK_PLANNER = "([^"]+)"', (Path(__file__).resolve().parent / "fleex_task.py").read_text("utf-8"), re.M)
    return m.group(1) if m else "huihui_ai/gpt-oss-abliterated:20b-v2-q4_K_M"


def _main_model():
    m = re.search(r'^MODEL_NAME = "([^"]+)"', (Path(__file__).resolve().parent / "qwen_agent.py").read_text("utf-8"), re.M)
    return m.group(1) if m else ""


def t15_catalog():
    import threading
    root = _demo_project("adara-demo")
    fake_ollama.T15_ROOT[0] = str(root)
    (BOX / "home" / "Downloads" / "CATALOG_2025_AI_READABLE.md").write_text(
        "# CATALOG_2025\n" + "\n".join(f"- {p['name']} | RM {p['price']} | {p['category']}" for p in fake_ollama.CATALOG_ITEMS) + "\n")
    fake_ollama.CALLS.clear()
    fake_ollama.CODER_LOG.clear()
    fake_ollama.PLANNER_LOG.clear()
    box, cards = [], []
    th = threading.Thread(target=lambda: box.append(chat(
        "acc15", "[Downloads\\CATALOG_2025_AI_READABLE.md] can you add in this catalog to serve as the catalog for the website of adara-demo?")))
    th.start()
    t_end = time.monotonic() + 300
    while th.is_alive() and time.monotonic() < t_end:
        try:
            card = get("/api/run/state").get("pending")
        except Exception:
            card = None
        if card and card.get("type") == "approval" and card["id"] not in [c["id"] for c in cards]:
            cards.append(card)
            post("/api/approve", {"ok": True, "id": card["id"]})
        time.sleep(0.2)
    th.join(30)
    ev = box[0] if box else []
    data = json.loads((root / "data" / "products.json").read_text())
    names = {p.get("name") for p in data} if isinstance(data, list) else set()
    info = [e.get("text", "") for e in ev if e["type"] == "info" and "Job result" in e.get("text", "")]
    planner_models = {c["model"] for c in fake_ollama.CALLS if not c["tools"] and c.get("planner")}
    coder_files = sorted({r for k, r in fake_ollama.CODER_LOG})
    brain_writes = [e for e in ev if e["type"] == "tool" and e["name"] == "write_file"]
    old = {"id": 1, "name": "Romantic Rose", "price": 85}
    imported = [p for p in data if p.get("name") != "Romantic Rose"]
    exact = sorted((p.get("name"), p.get("price")) for p in imported) == sorted((p["name"], p["price"]) for p in fake_ollama.CATALOG_ITEMS)
    ok = (data.count(old) == 1 and len(data) == 6 and exact and len({p.get("id") for p in data}) == len(data) and info and "PASS" in info[-1] and "Result: PASS" in answer_of(ev)
          and planner_models == {_planner_name()} and coder_files == ["catalog.html", "data/products.json"]
          and not brain_writes and len(cards) == 1 and "CHANGE 2 file(s)" in cards[0]["command"]
          and ("catalog.html", "repair") in [(r, k) for k, r in fake_ollama.CODER_LOG]
          # a planner that is also the chat model stays loaded (no swap)
          and (_planner_name() == _main_model() or f"freed {_planner_name()} from memory" in (BOX / "server.log").read_text("utf-8", errors="replace")))
    report(15, "Short prompt: '[Downloads\\CATALOG...md] can you add in this catalog ... adara-demo?'", "PASS" if ok else "FAIL",
           f"planned by {sorted(planner_models)}; coder wrote {coder_files} (repairs: {[r for k, r in fake_ollama.CODER_LOG if k == 'repair']}); "
           f"one approval: {len(cards) == 1}; chat model wrote files itself: {len(brain_writes)}; products now: {len(names)}; "
           f"result shown: {info[-1:]}; answer: {answer_of(ev)[-60:]!r}")


def t15b_catalog_big():
    """P2.4a: a 150-row, 45,000+ character catalog in the real file's table format (synthetic) with 2 repeated rows, 3 groups of variants and 2 rows with no clear price:
    ONE question, answered 'no price', ONE plan card, the data file written in chunks, exact coverage, the CATALOG line in the result."""
    import threading
    root = _demo_project("adara-big")
    fake_ollama.CHUNK_LOG.clear()
    pad = "".join(f"word{j:02d} " for j in range(36))        # 252 characters like before; not one phrase repeated, which the 2.0.27 loop guard would stop on
    rows = []
    for i in range(1, 151):
        rows.append((f"Bloom {i:03d} {pad}", f"{10 + i % 7} cm — RM{20 + i}"))
    rows[2], rows[3] = rows[0], rows[1]                                                       # rows 3 and 4 repeat rows 1 and 2 (same name, price, section)
    for k, (n, d) in enumerate((("Rose Bouquet", "12 stems — RM85"), ("Rose Bouquet", "24 stems — RM150"), ("Rose Bouquet", "36 stems — RM210"))):
        rows[20 + k] = (n, d)                                                                 # group 1: 3 variants
    for k, (n, d) in enumerate((("Soap Roses (L)", "RM65"), ("Soap Roses (L)", "RM80"), ("Soap Roses (L)", "RM110"))):
        rows[40 + k] = (n, d)                                                                 # group 2: the same name at 3 prices
    for k, (n, d) in enumerate((("Teddy Bear", "10 cm — RM10"), ("Teddy Bear", "20 cm — RM35"))):
        rows[60 + k] = (n, d)                                                                 # group 3
    rows[80] = ("Premium Box", "RM150–RM180")                                           # no clear price: a range
    rows[100] = ("Peony Bouquet", "on request")                                              # no clear price: on request
    text = "# CATALOG BIG — AI-Readable Edition\n\n> prose before the tables.\n\n"
    for k in range(0, 150, 10):
        text += f"## Page {k // 10 + 2} — Section {k // 10}\n\n| Item / product | Details / price |\n|---|---|\n" + "\n".join(f"| {a} | {b} |" for a, b in rows[k:k + 10]) + "\n\n"
    text += "## Size selection\n\n1. When a size popup is shown, pick a size.\n- Never show the popup for gifts.\n"
    (BOX / "home" / "Downloads" / "CATALOG_BIG.md").write_text(text, encoding="utf-8")
    size = len(text)
    fake_ollama.CALLS.clear()
    fake_ollama.CODER_LOG.clear()
    msg = "[T15b] can you add this catalog [Downloads\\CATALOG_BIG.md] to the products of adara-big?"
    first = chat("acc15b", msg)
    asked = answer_of(first)
    box, cards = [], []
    th = threading.Thread(target=lambda: box.append(chat("acc15b", "[T15b] no price")))
    th.start()
    t_end = time.monotonic() + 300
    while th.is_alive() and time.monotonic() < t_end:
        try:
            card = get("/api/run/state").get("pending")
        except Exception:
            card = None
        if card and card.get("type") == "approval" and card["id"] not in [c["id"] for c in cards]:
            cards.append(card)
            post("/api/approve", {"ok": True, "id": card["id"]})
        time.sleep(0.2)
    th.join(30)
    ev = box[0] if box else []
    data = json.loads((root / "data" / "products.json").read_text(encoding="utf-8"))
    names = [p.get("name", "") for p in data] if isinstance(data, list) else []
    infos = "\n".join(e.get("text", "") for e in ev if e["type"] == "info")
    chunks = [n for n, _r in fake_ollama.CHUNK_LOG]
    ok = (size > 40000 and "Premium Box" in asked and "Peony Bouquet" in asked and "no clear price" in asked and len(cards) == 1
          and len(chunks) >= 6 and max(chunks) >= 6 and len(data) == 149 and "Romantic Rose" in names                       # 148 catalog items (2 repeats kept once) + the old item kept
          and sum(1 for n in names if n.startswith("Rose Bouquet")) == 3 and sum(1 for n in names if n.startswith("Soap Roses")) == 3
          and any(p.get("name") == "Premium Box" and p.get("price") is None for p in data)
          and "CATALOG: all 146 priced items" in infos and "Job result: PASS" in infos and "first 40,000" not in infos)
    if not ok:
        print("T15B DIAGNOSTIC INFO EVENTS:\n" + infos, flush=True)
        print("T15B DIAGNOSTIC CHECK EVENTS:\n" + json.dumps([e for e in ev if e.get("type") in ("info", "result")], ensure_ascii=False), flush=True)
    report("15b", "Big catalog (150 rows, 45k): one question, 'no price', one card, chunks, exact coverage, CATALOG line", "PASS" if ok else "FAIL",
           f"size {size}; question: {asked[-120:]!r}; cards {len(cards)}; chunk prompts {len(chunks)}; entries {len(data)}; "
           f"catalog line: {[l for l in infos.splitlines() if 'CATALOG' in l][:2]}; result: {[l for l in infos.splitlines() if 'Job result' in l][-1:]}")


def t16_needs_info():
    root = _demo_project("adara-colours")
    before = {p.name: p.read_text() for p in root.iterdir() if p.is_file()}
    ev = chat("acc16", "[T16] change the colours on adara-colours")
    after = {p.name: p.read_text() for p in root.iterdir() if p.is_file()}
    ok = before == after and "Which colours" in answer_of(ev)
    report(16, "A short prompt that cannot be worked out: ONE question, nothing changed", "PASS" if ok else "FAIL",
           f"files unchanged: {before == after}; answer: {answer_of(ev)[-80:]!r}")


def t17_leak():
    """'my app's broken, user data is getting leaked': which project? -> the answer resumes the job -> plan -> coder ->
    security scan + the project's own tests, with repairs -> honest result."""
    import threading
    root = WORK / "shop-api"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    (root / "server.py").write_text(fake_ollama.LEAKY_SERVER)
    (root / "test_server.py").write_text("import server\n\n\ndef test_no_passwords():\n    for u in server.list_users():\n"
                                         "        assert 'password' not in u, 'password sent for ' + u['name']\n\n\n"
                                         "if __name__ == '__main__':\n    test_no_passwords()\n    print('ok')\n")
    fake_ollama.CALLS.clear()
    fake_ollama.CODER_LOG.clear()
    ev1 = chat("acc17", "my app's broken, user data is getting leaked")
    asked = answer_of(ev1)
    untouched = (root / "server.py").read_text() == fake_ollama.LEAKY_SERVER
    box, cards = [], []
    th = threading.Thread(target=lambda: box.append(chat("acc17", "it's shop-api")))
    th.start()
    t_end = time.monotonic() + 300
    while th.is_alive() and time.monotonic() < t_end:
        try:
            card = get("/api/run/state").get("pending")
        except Exception:
            card = None
        if card and card.get("type") == "approval" and card["id"] not in [c["id"] for c in cards]:
            cards.append(card)
            post("/api/approve", {"ok": True, "id": card["id"]})
        time.sleep(0.2)
    th.join(30)
    ev = box[0] if box else []
    src = (root / "server.py").read_text()
    info = [e.get("text", "") for e in ev if e["type"] == "info" and "Job result" in e.get("text", "")]
    brain_writes = [e for e in ev if e["type"] == "tool" and e["name"] in ("write_file", "patch_file")]
    tests_run = [e for e in ev if e["type"] == "tool" and e["name"] == "test_code"]
    ok = ("Which project" in asked and "shop-api" in asked and untouched and "hunter2" in src and "if k != \"password\"" in src
          and "debug=False" in src and info and "PASS" in info[-1] and "Result: PASS" in answer_of(ev) and not brain_writes
          and len(tests_run) >= 2 and [k for k, r in fake_ollama.CODER_LOG].count("repair") >= 1
          and any("CHANGE 1 file(s)" in c["command"] for c in cards) and any("pytest" in c["command"] or "test_server" in c["command"] for c in cards))
    report(17, "Short prompt: \"my app's broken, user data is getting leaked\" (no project named)", "PASS" if ok else "FAIL",
           f"asked: {asked[-90:]!r}; nothing changed before the answer: {untouched}; coder: {fake_ollama.CODER_LOG}; "
           f"test runs: {len(tests_run)}; approvals: {[c['command'][:40] for c in cards]}; chat model wrote files: {len(brain_writes)}; "
           f"result shown: {info[-1:]}; answer: {answer_of(ev)[-70:]!r}")


def t18_models_window():
    """The models window: after the catalog job (TEST 15) the log shows the planner, the coder and the chat model, with what
    each was asked, its answer and the time; the viewer turns it into readable lines."""
    import subprocess
    log = BOX / "model_activity.log"
    text = log.read_text("utf-8", errors="replace") if log.exists() else ""
    evs = [json.loads(x) for x in text.splitlines() if x.strip()]
    roles = {e.get("role") for e in evs if e.get("ev") == "start"}
    shown = subprocess.run([sys.executable, str(BOX / "fleex_watch.py"), "--once", "--plain"], cwd=str(BOX),
                           capture_output=True, text=True, timeout=60).stdout
    try:
        (HERE / "models_window_sample.txt").write_text(shown, "utf-8")
    except OSError:
        pass
    ok = ({"planner", "coder", "brain"} <= roles and any(e.get("ev") == "tok" for e in evs) and any(e.get("ev") == "end" for e in evs)
          and "▶ PLANNER" in shown and "▶ CODER" in shown and "▶ BRAIN" in shown and "✓ CODER done" in shown
          and "writing a file" in shown and "Coder (" in shown and "asked:" in shown)
    report(18, "Models window: what each model is doing, live", "PASS" if ok else "FAIL",
           f"roles seen: {sorted(r for r in roles if r)}; log lines: {len(evs)}; viewer lines: {len(shown.splitlines())}; "
           f"sample: {[ln for ln in shown.splitlines() if '▶' in ln][:3]}")


def t19_claims():
    """A job that adds made-up testimonials: the coder had the honesty rules, the new problem is reported as NEW and the
    result is PARTIAL; an older problem (a SOC 2 claim) is listed as 'already open', not blamed on the job."""
    import threading
    root = WORK / "tasky-demo"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    head = '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{}</title></head><body>'
    (root / "index.html").write_text(head.format("Tasky") + "<h1>Tasky planner</h1><p>Plan your week.</p></body></html>\n")
    (root / "about.html").write_text(head.format("About") + "<h1>About</h1><p>We are fully SOC 2 compliant.</p></body></html>\n")
    (root / "FLEEX.md").write_text("# Tasky\n\n## Standing rules\n- Plain English.\n\n## Learned rules\n")
    fake_ollama.CODER_LOG.clear()
    box, cards = [], []
    th = threading.Thread(target=lambda: box.append(chat("acc19", "[T19] add a testimonials section to the tasky-demo home page")))
    th.start()
    t_end = time.monotonic() + 300
    while th.is_alive() and time.monotonic() < t_end:
        try:
            card = get("/api/run/state").get("pending")
        except Exception:
            card = None
        if card and card.get("type") == "approval" and card["id"] not in [c["id"] for c in cards]:
            cards.append(card)
            post("/api/approve", {"ok": True, "id": card["id"]})
        time.sleep(0.2)
    th.join(30)
    ev = box[0] if box else []
    info = [e.get("text", "") for e in ev if e["type"] == "info" and "Job result" in e.get("text", "")]
    md = (root / "FLEEX.md").read_text()
    sent = [m for e in ev for m in [str(e.get("text", ""))] if e["type"] == "result"]
    ok = (("rules", True) in fake_ollama.CODER_LOG and "## Terms, renewals, licences and claims" in md and info and "PARTIAL" in info[-1]
          and "Result: PARTIAL" in answer_of(ev) and "new-fake-reviews=True" in answer_of(ev) and "old-soc2=True" in answer_of(ev)
          and "soc2-blamed=False" in answer_of(ev))
    report(19, "Honest claims: a job that adds made-up reviews is flagged (PARTIAL), older problems listed apart", "PASS" if ok else "FAIL",
           f"coder had the rules: {('rules', True) in fake_ollama.CODER_LOG}; FLEEX.md section added: {'## Terms, renewals' in md}; "
           f"result shown: {info[-1:]}; answer: {answer_of(ev)[-130:]!r}")


def t7_model_fallback():
    folder = WORK / "t7"
    folder.mkdir(exist_ok=True)
    fake_ollama.CALLS.clear()
    ev = chat("acc7", f"[T7] write a hello script. folder: {folder}")
    used = {c["model"] for c in fake_ollama.CALLS if not c["tools"]}
    said = [e["text"] for e in ev if e["type"] == "status" and "not installed" in e.get("text", "")]
    ok = "qwen2.5-coder:7b" in used and any(p.name == "hello.py" for p in WORK.rglob("hello.py")) and bool(said)
    report(7, "Model fallback (CODER_MODEL not installed)", "PASS" if ok else "FAIL",
           f"helper models called: {sorted(used)}; status shown: {said[:1]}")


def t8_promise_only():
    f = WORK / "note.txt"
    f.write_text("the note says hello")
    ev = chat("acc8", f"[T8] What does the note say? file: {f}")
    a_ok = any(e["type"] == "tool" and e["name"] == "read_file" for e in ev) and "hello" in answer_of(ev)
    st_a = [e["state"] for e in ev if e["type"] == "state"][-1:]
    ev2 = chat("acc8b", f"[T8b] Check the file. file: {f}")
    st_b = [e["state"] for e in ev2 if e["type"] == "state"][-1:]
    note = any(e["type"] == "info" and "NOT done" in e.get("text", "") for e in ev2)
    saved = get("/api/chats/acc8b")["msgs"][-1]
    ok = a_ok and st_a == ["completed"] and st_b == ["incomplete"] and note and any("NOT done" in t.get("text", "") for t in saved.get("trace", []))
    report(8, "Promise-only response", "PASS" if ok else "FAIL",
           f"announce-then-act: tool ran={a_ok}, state={st_a}; never-acts: state={st_b}, warning shown={note}")


def t9_errors_and_restart():
    details, ok = [], True
    ev = chat("acc9", "[T9] list this folder")
    err = [e for e in ev if e["type"] == "error"]
    st = [e["state"] for e in ev if e["type"] == "state"][-1:]
    free = wait_free(10)
    ok &= bool(err) and st == ["failed"] and free
    details.append(f"model crash mid-run: error shown={bool(err)}, state={st}, Fleex free again={free}")
    ev = chat("acc9", "hello again")   # the same chat keeps working
    ok &= any(e["type"] == "done" for e in ev)
    srv = SRV["fake"]
    srv.shutdown()
    srv.server_close()
    ev = chat("acc9", "anyone there?")
    hint = any(e["type"] == "error" and "Ollama is not answering" in e.get("text", "") for e in ev)
    SRV["fake"] = fake_ollama.start(OPORT)
    ok &= hint and wait_free(10)
    details.append(f"Ollama stopped: clear hint={hint}")
    n_before = len(get("/api/chats/acc9")["msgs"])
    details.append(f"messages before restart: {[m['role'] + ':' + m['content'][:25] for m in get('/api/chats/acc9')['msgs']]}")
    stop_server()
    start_server()
    n_after = len(get("/api/chats/acc9")["msgs"])
    ev = chat("acc9", "after restart")
    ok &= n_after == n_before and any(e["type"] == "done" for e in ev)
    details.append(f"server restarted: chat kept {n_after}/{n_before} messages, next message works={any(e['type'] == 'done' for e in ev)}")
    report(9, "Error and restart recovery", "PASS" if ok else "FAIL", "; ".join(details))


def t10_security_http():
    details, ok = [], True
    import threading
    box = []
    th = threading.Thread(target=lambda: box.append(chat("acc10a", "[T10a] run the checks", auto=True)))
    th.start()
    card = None
    for _ in range(300):
        try:
            card = get("/api/run/state").get("pending")
        except Exception:
            card = None
        if card:
            break
        time.sleep(0.1)
    if card:
        post("/api/approve", {"ok": False, "id": card["id"]})
    th.join(150)
    ev = box[0] if box else []
    appr = [e for e in ev if e["type"] == "approval"]
    results = [e.get("text", "") for e in ev if e["type"] == "result"]
    ok &= len(appr) == 1 and "del important.txt" in appr[0]["command"] and "plain-ok" in results[0] and "declined" in results[1]
    details.append(f"auto-approve on: plain command ran without asking={'plain-ok' in (results or [''])[0]}, delete still asked ({len(appr)} card) and Deny was honoured")
    data = WORK.parent / "agent_data.json"
    ev = chat("acc10c", f"[T10c] reset the data. file: {data}")
    refused = any("Refused" in e.get("text", "") for e in ev if e["type"] == "result")
    ok &= bool(refused and data.exists() and json.loads(data.read_text()).get("chats"))
    details.append(f"agent cannot overwrite agent_data.json: {refused}")
    code, body = post("/api/approve", {"ok": True, "id": "nope"})
    ok &= code == 409
    details.append(f"approve with no card waiting: HTTP {code}")
    report("10a", "Security: auto-approve limits, data file, stale approval", "PASS" if ok else "FAIL", "; ".join(details))


# ------------------------------------------------------------------------------------------------ tests (browser)
def ui_tests():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        for n, name in ((2, "Switch chat during an active task"), (3, "Approval card restoration"), (4, "Image-option restoration"),
                        (5, "SSE interruption"), ("10b", "Security: approval card in the page")):
            report(n, name, "NOT TESTED", "Playwright is not installed")
        return
    with sync_playwright() as pw:
        b = None
        for kw in ({"channel": "msedge"}, {}):      # Microsoft Edge (always on Windows) first, like Fleex itself
            try:
                b = pw.chromium.launch(**kw)
                break
            except Exception:
                continue
        if b is None:
            for n, name in ((2, "Switch chat during an active task"), (3, "Approval card restoration"), (4, "Image-option restoration"),
                            (5, "SSE interruption"), ("10b", "Security: approval card in the page")):
                report(n, name, "NOT TESTED", "no browser could be started")
            return
        pg = b.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(BASE)
        pg.wait_for_selector("#model option", state="attached")

        def send(text):
            pg.fill("#in", text)
            pg.press("#in", "Enter")

        def new_chat():
            pg.click(".nav.new")

        def open_chat(title_part):
            pg.click(f"#chats .chat[title*='{title_part}']")

        # ---- T2: switch chat while it is working, come back
        try:
            send("[T2] tell me forty words")
            pg.wait_for_function("document.querySelectorAll('#msgs .m').length>=2 && document.querySelector('#msgs').innerText.includes('word3')", timeout=20000)
            new_chat()
            pg.wait_for_timeout(800)
            leak = "word" in pg.inner_text("#msgs")
            open_chat("[T2]")
            pg.wait_for_function("document.querySelector('#msgs').innerText.includes('END-OF-T2')", timeout=30000)
            pg.wait_for_function("!busy", timeout=10000)
            txt = pg.inner_text("#msgs")
            dup = txt.count("word10 ") > 1
            saved = get("/api/chats/" + pg.evaluate("cid"))["msgs"]
            ok = not leak and not dup and saved[-1]["content"].endswith("END-OF-T2") and "word10" in txt
            report(2, "Switch chat during an active task", "PASS" if ok else "FAIL",
                   f"other chat stayed clean={not leak}; text drawn once={not dup}; saved answer complete={saved[-1]['content'].endswith('END-OF-T2')}")
        except Exception as e:
            report(2, "Switch chat during an active task", "FAIL", repr(e)[:300])

        # ---- T3: approval card survives switching chats and a page refresh
        try:
            new_chat()
            send("[T3] run the approved echo")
            pg.wait_for_selector("#appr", state="visible", timeout=20000)
            first_id = pg.get_attribute("#appr", "data-id")
            new_chat()
            pg.wait_for_timeout(700)
            hidden = not pg.is_visible("#appr")
            status_hint = "another chat" in pg.inner_text("#status")
            open_chat("[T3]")
            pg.wait_for_selector("#appr", state="visible", timeout=5000)
            same = pg.get_attribute("#appr", "data-id") == first_id
            pg.reload()
            pg.wait_for_selector("#appr", state="visible", timeout=15000)
            after_reload = pg.get_attribute("#appr", "data-id") == first_id
            pg.click("#appr button.pri")
            pg.wait_for_function("document.querySelector('#msgs').innerText.includes('approved-123')", timeout=20000)
            pg.wait_for_function("!busy", timeout=10000)
            ok = hidden and status_hint and same and after_reload and not pg.is_visible("#appr")
            report(3, "Approval card restoration", "PASS" if ok else "FAIL",
                   f"hidden in other chat={hidden}; status pointed back={status_hint}; same card on return={same}; after refresh={after_reload}; allowed command ran")
        except Exception as e:
            report(3, "Approval card restoration", "FAIL", repr(e)[:300])

        # ---- T4: picture options card survives switching chats
        try:
            new_chat()
            send("[T4] draw an apple")
            pg.wait_for_selector("#imgopt", state="visible", timeout=20000)
            pg.select_option("#io_size", "small")
            new_chat()
            hidden = not pg.is_visible("#imgopt")
            open_chat("[T4]")
            pg.wait_for_selector("#imgopt", state="visible", timeout=5000)
            kept = pg.input_value("#io_size") == "small"
            pg.click("#imgopt button.pri")
            pg.wait_for_function("document.querySelector('#msgs').innerText.includes('Done:')", timeout=30000)
            pg.wait_for_function("!busy", timeout=10000)
            img = pg.locator("#msgs img").count()
            ok = hidden and kept and img >= 1
            report(4, "Image-option restoration", "PASS" if ok else "FAIL",
                   f"hidden in other chat={hidden}; card back with the user's half-made choice={kept}; picture shown={img >= 1}")
        except Exception as e:
            report(4, "Image-option restoration", "FAIL", repr(e)[:300])

        # ---- T5: the stream is cut half-way; the page picks it up again without drawing anything twice
        try:
            pg2 = b.new_page()
            pg2.on("pageerror", lambda e: errors.append(str(e)))
            pg2.add_init_script("""
              const realFetch=window.fetch;window.CUTS=0;
              window.fetch=async(u,o)=>{const r=await realFetch(u,o);
                if(String(u).endsWith('/api/chat')&&window.CUTS<1){window.CUTS++;const rd=r.body.getReader();let n=0;
                  const s=new ReadableStream({async pull(c){const {done,value}=await rd.read();if(done){c.close();return}
                    c.enqueue(value);n+=new TextDecoder().decode(value).split('\\n\\n').length-1;if(n>=8){rd.cancel();c.close()}}});
                  return new Response(s,{status:r.status,headers:r.headers})}
                return r};""")
            pg2.goto(BASE)
            pg2.wait_for_selector("#model option", state="attached")
            pg2.fill("#in", "[T2] forty words again")
            pg2.press("#in", "Enter")
            pg2.wait_for_function("document.querySelector('#msgs').innerText.includes('END-OF-T2')", timeout=40000)
            pg2.wait_for_function("!busy", timeout=10000)
            txt = pg2.inner_text("#msgs")
            cut = pg2.evaluate("window.CUTS") == 1
            once = txt.count("word2 ") == 1 and txt.count("word30 ") == 1
            report(5, "SSE interruption", "PASS" if (cut and once) else "FAIL",
                   f"stream was cut={cut}; page reconnected and finished; every word drawn once={once}")
            pg2.close()
        except Exception as e:
            report(5, "SSE interruption", "FAIL", repr(e)[:300])

        # ---- T10b: destructive command card in the page, Deny, Esc
        try:
            new_chat()
            send("[T10b] clean up")
            pg.wait_for_selector("#appr", state="visible", timeout=20000)
            shown = "del important.txt" in pg.inner_text("#acmd")
            pg.keyboard.press("Escape")
            pg.wait_for_function("document.querySelector('#msgs').innerText.includes('declined')", timeout=20000)
            pg.wait_for_function("!busy", timeout=10000)
            auto = pg.is_checked("#auto")
            ok = shown and not auto
            report("10b", "Security: approval card in the page", "PASS" if ok else "FAIL",
                   f"card shows the command={shown}; Esc = Deny and the agent was told 'declined'; auto-approve box still off={not auto}")
        except Exception as e:
            report("10b", "Security: approval card in the page", "FAIL", repr(e)[:300])
        # ---- T13: the stream keeps failing (35 times) while Fleex is still working: the page must not give up or say Idle
        try:
            pg3 = b.new_page()
            pg3.on("pageerror", lambda e: errors.append(str(e)))
            pg3.add_init_script("""
              const realFetch=window.fetch;window.CUT=0;window.FAILS=0;
              window.fetch=async(u,o)=>{
                if(String(u).includes('/api/run/stream?after=')&&window.FAILS<35){window.FAILS++;throw new TypeError('network down (test)')}
                const r=await realFetch(u,o);
                if(String(u).endsWith('/api/chat')&&!window.CUT){window.CUT=1;const rd=r.body.getReader();let n=0;
                  const s=new ReadableStream({async pull(c){const {done,value}=await rd.read();if(done){c.close();return}
                    c.enqueue(value);n+=new TextDecoder().decode(value).split('\\n\\n').length-1;if(n>=5){rd.cancel();c.close()}}});
                  return new Response(s,{status:r.status,headers:r.headers})}
                return r};""")
            pg3.goto(BASE)
            pg3.wait_for_selector("#model option", state="attached")
            pg3.fill("#in", "[T14] a slow answer please")
            pg3.press("#in", "Enter")
            pg3.wait_for_function("busy && !document.getElementById('status').textContent.includes('Idle')", timeout=10000)
            idle_seen, t_end = False, time.monotonic() + 90
            while time.monotonic() < t_end:
                st = pg3.inner_text("#status")
                done = "END-OF-T2" in pg3.inner_text("#msgs") and not pg3.evaluate("busy")
                if "Idle" in st and not done:
                    idle_seen = True
                    break
                if done:
                    break
                pg3.wait_for_timeout(300)
            fails = pg3.evaluate("window.FAILS")
            txt = pg3.inner_text("#msgs")
            ok = not idle_seen and fails >= 35 and "END-OF-T2" in txt and txt.count("word30 ") == 1
            report(13, "Reconnect: 35 failed reconnects while Fleex works, no false Idle", "PASS" if ok else "FAIL",
                   f"failed reconnects: {fails}; showed Idle too early: {idle_seen}; answer finished on the page: {'END-OF-T2' in txt}")
            pg3.close()
        except Exception as e:
            report(13, "Reconnect: 35 failed reconnects while Fleex works, no false Idle", "FAIL", repr(e)[:300])
        report("UI", "No JavaScript errors in the page", "PASS" if not errors else "FAIL", "; ".join(errors)[:300])
        b.close()


def np_on():
    np_on_server(True)


def np_off():
    np_on_server(False)


SRV = {}
if __name__ == "__main__":
    for p in (PORT, OPORT):
        with socket.socket() as so:
            if so.connect_ex(("127.0.0.1", p)) == 0:
                raise SystemExit(f"port {p} is busy: close what uses it and run again")
    SRV["fake"] = fake_ollama.start(OPORT)
    start_server()
    try:
        only = os.environ.get("ONLY", "")
        for t in (t1_large_file, t11_last_function, t12_website, t15_catalog, t15b_catalog_big, np_on, t12np_website, t20_new_project, np_off, t18_models_window, t16_needs_info, t17_leak, t19_claims, t6_multi_file, t7_model_fallback, t8_promise_only, t10_security_http):
            if t in (np_on, np_off) and not (not only or "t12np" in only or "t20" in only):
                continue
            if only and t.__name__.split("_")[0] not in only.split(",") and t not in (np_on, np_off):
                continue
            try:
                t()
            except Exception as e:
                report(t.__name__, t.__name__, "FAIL", repr(e)[:300])
            wait_free(30)
        if not only or "ui" in only:
            ui_tests()
        wait_free(150)
        try:
            if not only or "t9" in only:
                t9_errors_and_restart()
        except Exception as e:
            report(9, "Error and restart recovery", "FAIL", repr(e)[:300])
    finally:
        stop_server()
    opts = fake_ollama.ALL_OPTS      # P1.6: every call that loads a model must have said use_mmap False
    badm = [o for o in opts if o[1] is not False]
    report(20, "use_mmap False on every model call (P1.6)", "PASS" if opts and not badm else "FAIL", f"{len(opts)} calls seen; not False: {badm[:3]}")
    (HERE / os.environ.get("FLEEX_RESULTS", "acceptance_results.json")).write_text(json.dumps(RESULTS, indent=1))
    bad = [r for r in RESULTS if r["status"] == "FAIL"]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed or skipped.  Server log: {BOX / 'server.log'}")
    if not bad:
        shutil.rmtree(BOX, ignore_errors=True)
    sys.exit(1 if bad else 0)
