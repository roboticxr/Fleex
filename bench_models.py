"""bench_models.py - roadmap P0.1 "M1 measurement". Standalone, stdlib only, changes nothing in Fleex.

Measures, per model Fleex really uses: peak VRAM and RAM, cold and warm load time, prompt and generation speed, and
whether /api/ps shows the model gone after an unload. Feeds P1.6 (priority lease, RAM admission rule; threshold: peak
VRAM during a job <= 11.0 GB).

  python bench_models.py                 dry run (same as --dry-run): gates + plan, NO model is loaded
  python bench_models.py --list          role table + drift check against the Fleex source, no loads
  python bench_models.py --run           REAL run: loads the models one at a time
  python bench_models.py --run --only coder       only roles/models whose name contains this text
  python bench_models.py --run --force-unload     first unload whatever Ollama has loaded (Fleex may be busy: close it)

Safety: one model at a time, each unloaded and confirmed gone via /api/ps before the next. Aborts if a model is loaded
at the start, free RAM < 8 GB, or free RAM falls under 4 GB during a run.
"""
import argparse, ctypes, json, os, re, subprocess, sys, threading, time, urllib.request, urllib.error
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
OLLAMA = "http://127.0.0.1:11434"
OUT_DIR = os.path.join(HERE, "bench_results")
GB = 1024 ** 3
MIN_FREE_START, MIN_FREE_ABORT, RECOVER_FREE, RECOVER_WAIT = 8 * GB, 4 * GB, 8 * GB, 30
UNLOAD_WAIT = 30
CREATE_NO_WINDOW = 0x08000000

# Roles Fleex really uses (read from the source 2026-11-18). One entry per (model, num_ctx, options): roles that send
# the same thing are merged. "kind" gen = /api/generate, embed = /api/embed. "opts" are the extra options Fleex sends.
# Effective chat context: qwen_agent.py sets NUM_CTX 16384, then fleex_core.py:1328 does qa.NUM_CTX = max(NUM_CTX, CHAT_CTX)
# -> 24576 (confirmed live by /api/ps context_length). Everything that passes qa.NUM_CTX therefore sends 24576.
ROLES = [
    {"role": "chat+planner+helper", "kind": "gen", "model": "defiant9b", "num_ctx": 24576, "opts": {},
     "src": "qwen_agent.py:42 MODEL_NAME; ctx fleex_core.py:78 CHAT_CTX + :1328 max(); planner fleex_task.py:29 TASK_PLANNER "
            "(ctx fleex_task.py:1478 qa.NUM_CTX); helper parts/31_helper_models_and_research.py:4 HELPER_MODEL"},
    {"role": "coder", "kind": "gen", "model": "hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:UD-Q4_K_XL",
     "num_ctx": 32768, "opts": {"num_batch": 256},
     "src": "parts/04_coder_and_vision.py:3 CODER_MODEL; parts/35_build_project.py:9 CODER_CTX, :13 CODER_BATCH, :70 call"},
    {"role": "reviewer+second-look+memory", "kind": "gen", "model": "huihui_ai/gpt-oss-abliterated:20b-v2-q4_K_M",
     "num_ctx": 24576, "opts": {},
     "src": "parts/10_patch_and_test.py:7 SECOND_LOOK_MODEL; ctx qa.NUM_CTX at parts/23_second_opinion.py:107, "
            "parts/07_review_file.py:53; memory parts/29_memory_v2.py:12 MEMORY_MODEL=None -> reviewer"},
    {"role": "research", "kind": "gen", "model": "hf.co/HauhauCS/Qwen3.5-35B-A3B-Uncensored-HauhauCS-Aggressive:Q4_K_M",
     "num_ctx": 32768, "opts": {},
     "src": "parts/31_helper_models_and_research.py:31 RESEARCH_MODEL, :33 RESEARCH_CTX, :51 call"},
    {"role": "embedding", "kind": "embed", "model": "bge-m3", "num_ctx": None, "opts": {},
     "src": "parts/19_memory_basics.py:147 EMBED_MODEL (no num_ctx sent)"},
]

# Drift checks: (label, file, regex with one group, expected string). ctx checks use the max of the listed values.
DRIFT = [
    ("chat model", "qwen_agent.py", r'^MODEL_NAME\s*=\s*"([^"]+)"', "defiant9b"),
    ("planner model", "fleex_task.py", r'^TASK_PLANNER\s*=\s*"([^"]+)"', "defiant9b"),
    ("helper model", "parts/31_helper_models_and_research.py", r'^HELPER_MODEL\s*=\s*"([^"]+)"', "defiant9b"),
    ("coder model", "parts/04_coder_and_vision.py", r'^CODER_MODEL\s*=\s*"([^"]+)"', ROLES[1]["model"]),
    ("reviewer model", "parts/10_patch_and_test.py", r'^SECOND_LOOK_MODEL\s*=\s*"([^"]+)"', ROLES[2]["model"]),
    ("memory model", "parts/29_memory_v2.py", r'^MEMORY_MODEL\s*=\s*(\S+)', "None"),
    ("research model", "parts/31_helper_models_and_research.py", r'^RESEARCH_MODEL\s*=\s*"([^"]+)"', ROLES[3]["model"]),
    ("embed model", "parts/19_memory_basics.py", r'^EMBED_MODEL\s*=\s*"([^"]+)"', "bge-m3"),
    ("coder ctx", "parts/35_build_project.py", r'^CODER_CTX\s*=\s*(\d+)', "32768"),
    ("coder batch", "parts/35_build_project.py", r'^CODER_BATCH\s*=\s*(\d+)', "256"),
    ("research ctx", "parts/31_helper_models_and_research.py", r'^RESEARCH_CTX\s*=\s*(\d+)', "32768"),
    ("chat ctx (max of these 3 = effective)", None, None, "24576"),  # handled in drift_check
]
CHAT_CTX_SRC = [("fleex_core.py", r'^CHAT_CTX\s*=\s*(\d+)'), ("qwen_agent.py", r'^NUM_CTX\s*=\s*(\d+)'),
                ("parts/35_build_project.py", r'^BRAIN_CTX\s*=\s*(\d+)')]


def grab(rel, rx):
    """(value, line_number) of the first line in a Fleex source file matching rx, or (None, None)."""
    try:
        with open(os.path.join(HERE, rel), encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f, 1):
                m = re.match(rx, line)
                if m:
                    return m.group(1).strip().rstrip(",").strip('"'), n
    except OSError:
        pass
    return None, None


def drift_check():
    """Re-reads the Fleex source and returns [(label, expected, found, ok)]."""
    out = []
    for label, rel, rx, want in DRIFT:
        if rel is None:
            vals = [(grab(r, x), r) for r, x in CHAT_CTX_SRC]
            nums = [int(v[0][0]) for v in vals if v[0][0]]
            found = str(max(nums)) if nums else None
            detail = ", ".join(f"{r}:{v[1]}={v[0]}" for v, r in vals)
            out.append((label, want, f"{found} ({detail})", found == want))
        else:
            val, n = grab(rel, rx)
            out.append((label, want, f"{val} ({rel}:{n})", val == want))
    return out


# ---------------------------------------------------------------- system probes
class _MEM(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def ram():
    """(total, available) physical RAM in bytes."""
    m = _MEM()
    m.dwLength = ctypes.sizeof(_MEM)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.ullTotalPhys, m.ullAvailPhys


PS_LOOP = ("while($true){try{$s=(Get-Counter '\\GPU Adapter Memory(*)\\Dedicated Usage' -ErrorAction Stop).CounterSamples;"
           "[int64]($s|Measure-Object CookedValue -Maximum).Maximum}catch{'-1'};[Console]::Out.Flush();Start-Sleep -Milliseconds 300}")


class Vram:
    """One hidden long-lived PowerShell reading the GPU perf counter; .latest = max dedicated usage over adapters (bytes)."""
    def __init__(self):
        self.latest, self.ok, self.proc = None, False, None

    def start(self):
        try:
            self.proc = subprocess.Popen(["powershell", "-NoProfile", "-Command", PS_LOOP], stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW, text=True)
        except OSError:
            return False
        threading.Thread(target=self._read, daemon=True).start()
        t0 = time.time()
        while self.latest is None and time.time() - t0 < 15:
            time.sleep(0.1)
        return self.ok

    def _read(self):
        for line in self.proc.stdout:
            try:
                v = int(line.strip())
            except ValueError:
                continue
            if v >= 0:
                self.latest, self.ok = v, True
            elif self.latest is None:
                self.latest = -1

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


def http(path, body=None, timeout=60, method=None):
    req = urllib.request.Request(OLLAMA + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"}, method=method)
    return urllib.request.urlopen(req, timeout=timeout)


def jget(path):
    with http(path, timeout=10) as r:
        return json.loads(r.read())


def loaded():
    return jget("/api/ps").get("models", [])


EXTRA_OPTS = {}   # from --opt; added to every role's options (and recorded in each result)


class Sampler:
    """Background thread, every ~0.5 s: free RAM, VRAM, /api/ps size and size_vram. Peaks kept; low RAM sets .low_ram."""
    def __init__(self, vram, on_low=None):
        self.vram, self.on_low, self.low_ram = vram, on_low, False
        self.stop_ev, self.t = threading.Event(), None

    def __enter__(self):
        tot, av = ram()
        self.ram_start, self.min_avail = tot - av, av
        self.ram_peak = self.ram_start
        self.vram_start = self.vram.latest if self.vram.ok else None
        self.vram_peak = self.vram_start
        self.ps_size = self.ps_vram = 0
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()
        return self

    def _run(self):
        while not self.stop_ev.is_set():
            self.sample()
            self.stop_ev.wait(0.5)

    def sample(self):
        tot, av = ram()
        self.ram_peak, self.min_avail = max(self.ram_peak, tot - av), min(self.min_avail, av)
        if self.vram.ok and self.vram.latest is not None:
            self.vram_peak = max(self.vram_peak or 0, self.vram.latest)
        try:
            for m in loaded():
                self.ps_size, self.ps_vram = max(self.ps_size, m.get("size", 0)), max(self.ps_vram, m.get("size_vram", 0))
        except Exception:
            pass
        if av < MIN_FREE_ABORT and not self.low_ram:
            self.low_ram = True
            if self.on_low:
                self.on_low()

    def __exit__(self, *a):
        self.stop_ev.set()
        self.t.join(2)
        self.sample()

    def result(self):
        r = {"ram_used_start_gb": gb(self.ram_start), "ram_used_peak_gb": gb(self.ram_peak),
             "ram_delta_gb": gb(self.ram_peak - self.ram_start), "ram_min_free_gb": gb(self.min_avail),
             "vram_start_gb": gb(self.vram_start), "vram_peak_gb": gb(self.vram_peak),
             "ps_size_gb": gb(self.ps_size), "ps_size_vram_gb": gb(self.ps_vram)}
        return r


def gb(x):
    return None if x is None else round(x / GB, 2)


# ---------------------------------------------------------------- requests
class Aborted(Exception):
    pass


class Call:
    """One streaming request that the low-RAM sampler can cut (socket shutdown from another thread)."""
    def __init__(self):
        self.resp = None

    def cut(self):
        r = self.resp
        try:
            r.fp.raw._sock.shutdown(2)
        except Exception:
            pass
        try:
            r.close()
        except Exception:
            pass


def generate(model, num_ctx, opts, prompt, num_predict, keep_alive, call, sampler_flag):
    """Streams /api/generate; returns (final_chunk_dict, wall_seconds). Raises Aborted on low RAM."""
    options = {**opts, "num_predict": num_predict}
    if num_ctx:
        options["num_ctx"] = num_ctx
    body = {"model": model, "prompt": prompt, "stream": True, "keep_alive": keep_alive, "options": options}
    t0, last = time.time(), {}
    try:
        call.resp = http("/api/generate", body, timeout=600)
        for raw in call.resp:
            if sampler_flag():
                raise Aborted
            if raw.strip():
                last = json.loads(raw)
                if last.get("error"):
                    raise RuntimeError(last["error"])
    except Aborted:
        call.cut()
        raise
    except (OSError, ValueError, urllib.error.URLError):
        if sampler_flag():
            raise Aborted
        raise
    if sampler_flag():
        raise Aborted
    return last, time.time() - t0


def embed(model, texts, keep_alive):
    t0 = time.time()
    with http("/api/embed", {"model": model, "input": texts, "keep_alive": keep_alive}, timeout=300) as r:
        data = json.loads(r.read())
    return data, time.time() - t0


def unload(model, kind):
    """keep_alive 0, then poll /api/ps. Returns seconds until gone, or None (not confirmed after UNLOAD_WAIT s)."""
    t0 = time.time()
    try:
        if kind == "embed":
            embed(model, ["x"], 0)
        else:
            with http("/api/generate", {"model": model, "keep_alive": 0}, timeout=120) as r:
                r.read()
    except Exception as e:
        print(f"  unload request error: {e}")
    base = model.split(":")[0] if model.endswith(":latest") else model
    while time.time() - t0 < UNLOAD_WAIT:
        names = [m.get("name", "") for m in loaded()]
        if not any(n == model or n == model + ":latest" or n.split(":latest")[0] == base for n in names):
            return round(time.time() - t0, 1)
        time.sleep(0.5)
    return None


def make_prompt(target_tokens=2000):
    """Synthetic code text, ~3.5 chars per token; numbered so lines differ."""
    parts, n = [], 0
    while sum(map(len, parts)) < target_tokens * 3.5:
        n += 1
        parts.append(f"def handle_order_{n}(cart, user, db):\n    total = sum(i.price * i.qty for i in cart.items)\n"
                     f"    if total > {n * 10}:\n        db.log('big order', user.id, total)\n    return {{'ok': True, 'n': {n}}}\n\n")
    return "".join(parts) + "Review the code above and list the three most likely bugs, briefly.\n"


# ---------------------------------------------------------------- benchmark of one role
def bench(role, vram):
    model, ctx, opts, kind = role["model"], role["num_ctx"], {**role["opts"], **EXTRA_OPTS}, role["kind"]
    rec = {"role": role["role"], "model": model, "num_ctx": ctx, "options": opts, "kind": kind,
           "ts": datetime.now().isoformat(timespec="seconds")}
    call = Call()
    state = {"low": False, "s": None, "stage": None, "t0": time.time()}
    low = lambda: state.update(low=True) or call.cut()
    flag = lambda: state["low"]
    try:
        # cold load
        with Sampler(vram, low) as s:
            state.update(s=s, stage="cold load")
            if kind == "embed":
                _, wall = embed(model, ["cold start"], "5m")
                rec["cold_load_s"] = round(wall, 2)
            else:
                last, wall = generate(model, ctx, opts, "", 0, "5m", call, flag)
                rec["cold_load_s"] = round(wall, 2)
                rec["cold_load_duration_s"] = round(last.get("load_duration", 0) / 1e9, 2)
            time.sleep(1)
        rec["cold"] = s.result()
        if kind == "embed":
            with Sampler(vram, low) as s:
                _, w1 = embed(model, ["hello world"], "5m")
                texts = [make_prompt(150) for _ in range(8)]
                data, w2 = embed(model, texts, "5m")
            rec.update(warm_embed_one_s=round(w1, 2), embed_8_texts_s=round(w2, 2),
                       embed_8_prompt_tokens=data.get("prompt_eval_count"), run=s.result())
        else:
            with Sampler(vram, low) as s:
                state.update(s=s, stage="warm")
                last, wall = generate(model, ctx, opts, "Say OK.", 8, "5m", call, flag)
            rec["warm"] = {"wall_s": round(wall, 2), "load_duration_s": round(last.get("load_duration", 0) / 1e9, 2),
                           "prompt_eval_count": last.get("prompt_eval_count")}
            prompt = make_prompt(2000)
            with Sampler(vram, low) as s:
                state.update(s=s, stage="long prompt")
                last, wall = generate(model, ctx, opts, prompt, 200, "5m", call, flag)
                time.sleep(0.5)
            pe, ev = last.get("prompt_eval_count", 0), last.get("eval_count", 0)
            ped, evd = last.get("prompt_eval_duration", 0) / 1e9, last.get("eval_duration", 0) / 1e9
            rec["long"] = {"wall_s": round(wall, 2), "prompt_eval_count": pe, "prompt_eval_s": round(ped, 2),
                           "prompt_tok_s": round(pe / ped, 1) if ped else None, "eval_count": ev,
                           "eval_s": round(evd, 2), "gen_tok_s": round(ev / evd, 1) if evd else None, **s.result()}
        # what Ollama says is loaded, and the CPU spill
        for m in loaded():
            if m.get("name", "").split(":latest")[0] == model.split(":latest")[0]:
                rec["ps"] = {"size_gb": gb(m.get("size")), "size_vram_gb": gb(m.get("size_vram")),
                             "cpu_spill_gb": gb(m.get("size", 0) - m.get("size_vram", 0)), "context_length": m.get("context_length")}
        rec["status"] = "ok"
    except Aborted:
        rec["status"] = "aborted: low RAM"
        rec["at_abort"] = {"stage": state["stage"], "secs_in": round(time.time() - state["t0"], 1),
                           "floor_gb": gb(MIN_FREE_ABORT), **(state["s"].result() if state["s"] else {})}
    except Exception as e:
        rec["status"] = f"error: {e}"
    rec["unload_confirmed_s"] = unload(model, kind)
    rec["unload_note"] = "ok" if rec["unload_confirmed_s"] is not None else f"not confirmed after {UNLOAD_WAIT} s"
    return rec


# ---------------------------------------------------------------- main
def table(rows):
    cols = ["model", "ctx", "status", "cold s", "gen tok/s", "prompt tok/s", "VRAM pk GB", "RAM d GB", "spill GB", "unload s"]
    lines = []
    for r in rows:
        lg, ps = r.get("long", {}), r.get("ps", {})
        lines.append([r["model"].split("/")[-1][:34], str(r["num_ctx"]), r["status"][:24], str(r.get("cold_load_s")),
                      str(lg.get("gen_tok_s")), str(lg.get("prompt_tok_s")), str(lg.get("vram_peak_gb") or r.get("cold", {}).get("vram_peak_gb")),
                      str(lg.get("ram_delta_gb")), str(ps.get("cpu_spill_gb")), str(r.get("unload_confirmed_s"))])
    w = [max(len(c), *(len(l[i]) for l in lines)) if lines else len(c) for i, c in enumerate(cols)]
    fmt = "  ".join("{:<%d}" % x for x in w)
    return "\n".join([fmt.format(*cols)] + [fmt.format(*l) for l in lines])


def print_roles(installed):
    print("ROLES (what Fleex's own pickers send):")
    for r in ROLES:
        have = any(n.split(":latest")[0] == r["model"] for n in installed) or r["model"] in installed
        print(f"  [{'installed' if have else 'NOT INSTALLED - skipped'}] {r['role']}: {r['model']}  num_ctx={r['num_ctx']}  opts={r['opts']}")
        print(f"      source: {r['src']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true"); ap.add_argument("--run", action="store_true")
    ap.add_argument("--dry-run", action="store_true"); ap.add_argument("--only"); ap.add_argument("--force-unload", action="store_true")
    ap.add_argument("--min-free", type=float, help="abort floor in GB of free RAM during a run (default 4; never below 1.5)")
    ap.add_argument("--opt", action="append", default=[], help="extra Ollama option key=value (JSON value), e.g. use_mmap=false")
    a = ap.parse_args()
    EXTRA_OPTS.update({k: json.loads(v) for k, v in (o.split("=", 1) for o in a.opt)})
    if a.min_free:
        global MIN_FREE_ABORT
        MIN_FREE_ABORT = max(1.5, a.min_free) * GB
    try:
        installed = [m["name"] for m in jget("/api/tags").get("models", [])]
    except Exception as e:
        print(f"Ollama not reachable at {OLLAMA}: {e}")
        return 2
    print_roles(installed)
    print("\nDRIFT CHECK against the Fleex source:")
    bad = 0
    for label, want, found, ok in drift_check():
        bad += not ok
        print(f"  {'ok   ' if ok else 'DRIFT'} {label}: table={want}  source={found}")
    if bad:
        print(f"  WARNING: {bad} value(s) differ from the table. Update ROLES before trusting a run.")
    if a.list:
        return 0

    todo = [r for r in ROLES if (r["model"] in installed or r["model"] + ":latest" in installed)
            and (not a.only or a.only.lower() in (r["role"] + " " + r["model"]).lower())]
    skipped = [r["model"] for r in ROLES if r not in todo]
    real = a.run and not a.dry_run
    tot, av = ram()
    vram = Vram()
    vok = vram.start()
    ps = loaded()
    print(f"\nGATES: free RAM {gb(av)} GB (need >= {MIN_FREE_START // GB}); VRAM counter {'ok, ' + str(gb(vram.latest)) + ' GB used' if vok else 'NOT AVAILABLE'}; "
          f"loaded now: {[m['name'] for m in ps] or 'none'}")
    problems = []
    if av < MIN_FREE_START and not (ps and a.force_unload):   # with --force-unload RAM is re-checked after the unload
        problems.append(f"free RAM {gb(av)} GB < {MIN_FREE_START // GB} GB")
    if ps and not a.force_unload:
        problems.append("a model is loaded (Fleex may be busy); close Fleex or use --force-unload")
    print("PLAN (one at a time, each unloaded + confirmed before the next): " + (", ".join(f"{r['model'].split('/')[-1]}@{r['num_ctx']}" for r in todo) or "nothing"))
    if skipped:
        print("  skipped (not installed or filtered): " + ", ".join(skipped))
    if problems:
        print("GATE FAILED: " + "; ".join(problems))
    if not real:
        print("\nDRY RUN: nothing loaded. To run for real:\n  python bench_models.py --run" + (" --force-unload" if ps else ""))
        vram.stop()
        return 1 if problems else 0
    if problems:
        vram.stop()
        return 1
    if ps:
        for m in ps:
            print(f"  force-unloading {m['name']} ...", unload(m["name"], "gen"))
        if loaded():
            print("Still loaded after unload; aborting.")
            vram.stop()
            return 1
        tot, av = ram()
        if av < MIN_FREE_START:
            print(f"Free RAM {gb(av)} GB < 8 GB even after unloading; aborting.")
            vram.stop()
            return 1

    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    jl, md = os.path.join(OUT_DIR, f"m1_{stamp}.jsonl"), os.path.join(OUT_DIR, f"m1_{stamp}.md")
    base = {"free_ram_gb": gb(av), "total_ram_gb": gb(tot), "vram_used_gb": gb(vram.latest) if vok else None}
    rows, stopped = [], None
    for r in todo:
        tot, av = ram()
        if av < MIN_FREE_START:
            stopped = f"stopped before {r['model']}: free RAM {gb(av)} GB < 8 GB"
            break
        if loaded():
            stopped = f"stopped before {r['model']}: something is loaded in Ollama"
            break
        print(f"\n== {r['role']}: {r['model']} (num_ctx {r['num_ctx']}) ==")
        rec = bench(r, vram)
        rows.append(rec)
        with open(jl, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        print(f"  {rec['status']}; unload: {rec['unload_note']}")
        if rec["status"].startswith("aborted"):
            t0 = time.time()
            while time.time() - t0 < RECOVER_WAIT and ram()[1] < RECOVER_FREE:
                time.sleep(1)
            if ram()[1] < RECOVER_FREE:
                stopped = f"stopped: free RAM did not recover above 8 GB within {RECOVER_WAIT} s"
                break
    vram.stop()
    print("\n" + table(rows))
    if stopped:
        print(stopped)
    with open(md, "w", encoding="utf-8") as f:
        f.write(f"# M1 measurement {stamp}\n\nBaseline at start: free RAM {base['free_ram_gb']} GB of {base['total_ram_gb']} GB, "
                f"VRAM in use {base['vram_used_gb']} GB.\nOllama {OLLAMA}. Threshold for P1.6: peak VRAM during a job <= 11.0 GB.\n\n```\n{table(rows)}\n```\n")
        if stopped:
            f.write(f"\n{stopped}\n")
        f.write("\nPer model detail is in the .jsonl with the same stamp (names and num_ctx are the values actually sent).\n")
    print(f"results: {jl}\nsummary: {md}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
