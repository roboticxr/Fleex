"""fleex_catalog 2.0.19 (P2.4a, catalog inventory): pure code, no model, no file reads, no server import.
It turns a catalog (Markdown tables, a text list, CSV/XLSX rows, JSON) into an inventory of priced rows with IDs c001, c002, ... in source order,
cuts it into chunks for the coder, applies the coder's add/change answers to a data list, reads a data file (JSON, JS array, CSV) back as rows
and compares the two as a multiset of (name+variant key, price). fleex_task.py reads the files and holds the hooks; the rules (R1-R7) are in
P2.4a_PLAN.md."""
import csv
import difflib
import io
import json
import re

CATALOG_MIN_ITEMS = 5       # at least this many priced rows make a file a catalog
CHUNK_ROWS = 25             # rows per coder call
ROWS_CHARS = 5000           # the rows of one chunk stay under this many characters (the whole prompt stays under 10,000)
SOURCE_MAX_CHARS = 2_000_000

_CODE = r"(?-i:USD|MYR|SGD|EUR|GBP|AUD)"      # FLEEX_P267_V1: uppercase ISO codes are money, before or after the amount; CAD left out ("3 CAD files")
_CUR = r"(?:RM|MYR|\$|€|£|" + _CODE + r")"
_NUM = r"\d[\d,]*(?:\.\d+)?"
MONEY = re.compile(r"(?:(?<![A-Za-z])" + _CUR + r"\s*|(?<![\w.,])(?=" + _NUM + r"\s*" + _CODE + r"\b))(" + _NUM + r")(?:\s*" + _CODE + r"\b)?", re.I)
RANGE = re.compile(r"(?<![A-Za-z])" + _CUR + r"\s*" + _NUM + r"\s*(?:-|–|—|\bto\b)\s*(?:" + _CUR + r"\s*)?" + _NUM
                   + r"|(?<![\w.,])" + _NUM + r"\s*(?:-|–|—|\bto\b)\s*" + _NUM + r"\s*" + _CODE + r"\b", re.I)
BARE = re.compile(r"^\s*(?:" + _CUR + r"\s*)?(" + _NUM + r")\s*$", re.I)
ASK = re.compile(r"\b(?:on request|by request|tba|tbc|tbd|poa|call|ask|enquire)\b|\benquir", re.I)
SIZE = re.compile(r"\s*\((S|M|L|XL|XXL|XXXL|Mini|Giant)\)\s*$", re.I)
_SEPS = " \t—–=-:|,;"
_BULLET = re.compile(r"^\s*(?:[-*•+]|\d+[.)])\s+")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")
_NOTE_NAMES = {"note", "notes", "remark", "remarks"}
_ROLE_WORDS = {"price": ("price", "harga", "rm", "amount", "cost"), "name": ("name", "product", "item", "title"),
               "category": ("category", "kategori", "type", "section"), "variant": ("variant", "size", "option", "saiz"), "ref": ("id", "sku", "code")}
_JSON_KEYS = {"name": ("name", "title", "product", "item"), "price": ("price", "amount", "cost", "harga"),
              "category": ("category", "kategori", "type", "section"), "variant": ("variant", "size", "option", "saiz"),
              "label": ("label", "name", "size", "option", "variant", "title"), "options": ("options", "variants", "sizes")}


def norm(s) -> str:
    """The matching key of a name: lower case, & as 'and', no punctuation, one space between words."""
    s = str(s or "").lower().replace("&", " and ")
    return " ".join(re.sub(r"[\W_]+", " ", s).split())


def _clean(s) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*`]+", "", str(s if s is not None else ""))).strip()


def _amount(s: str) -> float:
    return round(float(s.replace(",", "")), 2)


def money(v, cur="") -> str:
    """15 -> 'RM15', 12.5 -> 'RM12.50'. FLEEX_P268_V1: another currency code prints '<CODE> <amount>' ('USD 5', 'EUR 12.50')."""
    v = float(v)
    n = "%d" % v if v == int(v) else "%.2f" % v
    return "RM" + n if cur in ("", "MYR") else cur + " " + n


def currency(text) -> str:
    """FLEEX_P267_V1: the ISO code of the first money amount in text: a code in the match wins, else RM/MYR -> MYR, $ -> USD, € -> EUR, £ -> GBP; '' if none."""
    m = MONEY.search(str(text or ""))
    if not m:
        return ""
    s = m.group(0)
    code = re.search(_CODE, s)
    return code.group(0) if code else "USD" if "$" in s else "EUR" if "€" in s else "GBP" if "£" in s else "MYR"


def split_cell(cell, bare: bool = False) -> tuple:
    """(status, price, variant) of a price cell (R1, R6). status: ok | range | ask | none (no money amount: R4) | multi (two or more amounts that
    are not a range: unread). Only an amount with RM/MYR/$/EUR/GBP or a code (USD, MYR, SGD, EUR, GBP, AUD) counts, so '16 , 20 cm' and '12 stems' are never prices; bare=True
    (a column that is only the price) also accepts a plain number. The variant is the rest of the cell, without the separator."""
    c = _clean(cell)
    if not c:
        return "none", None, ""
    if bare and BARE.match(c):
        return "ok", _amount(BARE.match(c).group(1)), ""
    if RANGE.search(c):
        return "range", None, c
    found = list(MONEY.finditer(c))
    if len(found) > 1:
        return "multi", None, c
    if not found:
        if len(c) <= 40 and ASK.search(c):
            return "ask", None, c
        return "none", None, ""
    m = found[0]
    before, after = c[:m.start()].rstrip(_SEPS), c[m.end():].strip(_SEPS)
    var = re.sub(r"\s+,", ",", " ".join(x for x in (before, after) if x))
    return "ok", _amount(m.group(1)), var


class _Inv:
    def __init__(self, name: str):
        self.d = {"source": name, "items": [], "unpriced": [], "dups": [], "info": [], "ignored": [], "unread": [], "unresolved": [], "complete": True}
        self.seen = {}

    def add(self, name, status, price, variant, category, line, note="", currency=""):
        d = self.d
        name, variant, category = _clean(name), _clean(variant), _clean(category)
        m = SIZE.search(name)
        if m:                                                             # R2: (S) (M) (L) (XL) (Mini) (Giant) at the end is the variant
            name, variant = name[:m.start()].strip(), " ".join(x for x in (m.group(1), variant) if x)
        if status == "multi":
            d["unread"].append((line, f"{name} | {variant}"[:120]))
            d["complete"] = False
            return
        if status == "none":
            if name and name.lower() not in ("", "-"):
                d["unpriced"].append({"name": name, "line": line})
            return
        key = norm(name + " " + variant)
        item = {"id": f"c{len(d['items']) + 1:03d}", "name": name, "variant": variant, "price": price, "category": category, "line": line, "key": key, "why": "", "currency": currency}   # FLEEX_P267_V1
        if status in ("range", "ask"):
            item["why"] = ("a price range" if status == "range" else "no price yet") + (f" ({note})" if note else "")
        elif not name:
            item["why"] = "a price with no name"
        if not item["why"]:
            dup = self.seen.get((key, price, category.lower()))
            if dup:                                                       # R3: only the same name, price AND category is a repeat
                dup.setdefault("lines", [dup["line"]]).append(line)
                d["dups"].append(f"{dup['id']} {_show(dup)} is listed twice (lines {', '.join(str(x) for x in dup['lines'])}) and kept once")
                return
            self.seen[(key, price, category.lower())] = item
        d["items"].append(item)
        if item["why"]:
            d["unresolved"].append(item)

    def finish(self) -> dict:
        d = self.d
        groups = {}
        for it in d["items"]:
            if it["price"] is not None:
                groups.setdefault(it["key"], []).append(it["price"])
        for key, prices in groups.items():                                # R3: the same name at several prices is information, never a question
            if len(set(prices)) > 1:
                it = next(i for i in d["items"] if i["key"] == key)
                d["info"].append(f"{_show(it)} appears at {len(set(prices))} prices ({money(min(prices), it.get('currency', ''))}–{money(max(prices), it.get('currency', ''))})")
        d["priced"] = sum(1 for i in d["items"] if i["price"] is not None)
        return d


def _show(it: dict) -> str:
    return it["name"] + (f" ({it['variant']})" if it["variant"] else "")


def _heading_category(h: str) -> str:
    h = _clean(h)
    m = re.search(r"\s[—–-]\s+([^—–]+)$", h)
    if m:
        return m.group(1).strip()
    return "" if re.match(r"(?i)^page\s*\d+$", h) else h


def _roles(header: list) -> dict:
    out = {}
    for i, h in enumerate(header):
        toks = set(re.findall(r"[a-z]+", str(h).lower()))
        role = ("price" if toks & set(_ROLE_WORDS["price"]) else "ref" if toks and toks <= set(_ROLE_WORDS["ref"]) else
                "name" if toks & set(_ROLE_WORDS["name"]) else "category" if toks & set(_ROLE_WORDS["category"]) else
                "variant" if toks & set(_ROLE_WORDS["variant"]) else "")
        if role and role not in out:
            out[role] = i
            if role == "price":
                out["mixed"] = bool(toks & {"detail", "details", "description", "info", "butiran"})
    return out


def _table(inv: _Inv, rows: list, heading_cat: str, line0: int) -> None:
    """One table: rows[0] is the header. A table with no price column is not a catalog table and is ignored."""
    if not rows:
        return
    roles = _roles(rows[0])
    if "price" not in roles:
        inv.d["ignored"].append(f"a table without a price column (line {line0})")
        return
    taken = {v for k, v in roles.items() if k != "mixed"}
    if "name" not in roles:
        free = [i for i in range(len(rows[0])) if i not in taken]
        if not free:
            inv.d["ignored"].append(f"a table without a name column (line {line0})")
            return
        roles["name"] = free[0]
    for n, row in enumerate(rows[1:], 1):
        if not any(_clean(c) for c in row):
            continue
        cell = lambda role: _clean(row[roles[role]]) if role in roles and roles[role] < len(row) else ""
        status, price, var = split_cell(cell("price"), bare=not roles.get("mixed"))
        name = cell("name")
        if name.lower() in _NOTE_NAMES and status in ("ask", "none"):
            status = "none"
        identity = cell("variant")
        if roles.get("mixed") and status in ("range", "ask"):
            match = RANGE.search(var) if status == "range" else ASK.search(var)
            identity = " ".join(x for x in (identity, var[:match.start()].strip(_SEPS) if match else "") if x)
        inv.add(name, status, price, identity if status in ("range", "ask") else " ".join(x for x in (identity, var) if x), cell("category") or heading_cat, line0 + n, var if status in ("range", "ask") else "", currency(cell("price")))   # FLEEX_P267_V1


def _line_item(inv: _Inv, s: str, line: int, cat: str) -> bool:
    """A text-mode line: add it as an item and return True, or return False (not a priced or unpriced item line)."""
    if "|" in s:
        cells = [_clean(c) for c in s.strip("| ").split("|")]
        for pi, c in enumerate(cells):
            if MONEY.search(c) or RANGE.search(c) or (pi > 0 and ASK.search(c)) or (pi == len(cells) - 1 and pi > 0 and BARE.match(c)):
                st, price, var = split_cell(c, bare=True)
                name = cells[0] if pi > 0 else ""
                inv.add(name, st, price, " ".join(cells[1:pi]) if st in ("range", "ask") else " ".join(x for x in (" ".join(cells[1:pi]), var) if x), (cells[pi + 1] if pi + 1 < len(cells) else "") or cat, line, var if st in ("range", "ask") else "", currency(c))   # FLEEX_P267_V1
                return True
        return False
    inline = re.fullmatch(r"(.+?):\s*(.+)", s)
    if inline and "/" in inline.group(2):
        parts = [split_cell(p) for p in inline.group(2).split("/")]
        if len(parts) > 1 and all(st == "ok" and var for st, _, var in parts):
            for st, price, var in parts:
                inv.add(inline.group(1), st, price, var, cat, line)
            return True
    if MONEY.search(s) or RANGE.search(s):
        st, price, var = split_cell(s)
        m = RANGE.search(s) if st == "range" else MONEY.search(s)
        name = s[:m.start()].rstrip(_SEPS + "([") if st != "multi" else s
        tail = s[m.end():].strip(_SEPS) if st == "ok" else ""
        if st == "ok" and s[:m.start()].rstrip()[-1:] in ("(", "["):      # FLEEX_P267_V1: "Cup (9 USD)": the closing bracket belongs to the price, not the variant
            tail = tail.lstrip(")]").strip(_SEPS)
        inv.add(name, st, price, tail, cat, line, var if st in ("range", "ask") else "", currency(s))   # FLEEX_P267_V1
        return True
    m = re.match(r"^(?P<n>.+?)\s*(?:[|:\t]|\s[-–—]\s)\s*(?P<p>" + _NUM + r")\s*$", s)
    if m and not m.group("n").rstrip().endswith(")"):
        inv.add(m.group("n").rstrip(_SEPS), "ok", _amount(m.group("p")), "", cat, line)
        return True
    a = ASK.search(s)
    if a and len(s) <= 60 and s[:a.start()].strip(_SEPS):
        inv.add(s[:a.start()].strip(_SEPS), "ask", None, "", cat, line, s[a.start():])
        return True
    return False


def parse_text(text: str, name: str = "", lenient: bool = False) -> dict:
    """The inventory of a Markdown or plain text catalog. With any table, the items come ONLY from the tables (R5: other lines are prose, never
    'unread'); with none, one item per line. lenient (a catalog pasted into a message): a line that is not a list item is prose, not unread."""
    inv = _Inv(name)
    lines = str(text or "").splitlines()
    tables, cat, i = [], "", 0
    while i < len(lines):
        s = lines[i].strip()
        h = re.match(r"^#{1,6}\s+(.*)$", s)
        if h:
            cat = _heading_category(h.group(1))
        elif s.startswith("|") and i + 1 < len(lines) and "|" in lines[i + 1] and _TABLE_SEP.match(lines[i + 1]):
            rows, j = [[c for c in s.strip("|").split("|")]], i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                rows.append(lines[j].strip().strip("|").split("|"))
                j += 1
            tables.append((rows, cat, i + 1))
            i = j
            continue
        i += 1
    if tables:
        for rows, c, ln in tables:
            _table(inv, rows, c, ln)
        return inv.finish()
    cat = ""
    for n, raw in enumerate(lines, 1):
        s = raw.strip()
        if not s or re.fullmatch(r"[-=_*#|\s`]+", s) or s.startswith("```"):
            continue
        item = bool(_BULLET.match(s))
        s = _clean(_BULLET.sub("", s))
        h = re.match(r"^#{1,6}\s+(.*)$", raw.strip())
        if h:
            cat = _heading_category(h.group(1))
        elif _line_item(inv, s, n, cat):
            pass
        elif s.endswith(":") and len(s.split()) <= 6:
            cat = s.rstrip(":").strip()
        elif len(s.split()) >= 8 or (lenient and not item):
            inv.d["ignored"].append(f"line {n}: {s[:80]}")
        else:
            inv.d["unread"].append((n, s[:120]))
            inv.d["complete"] = False
    return inv.finish()


def parse_rows(*tables, name: str = "") -> dict:
    """The inventory of CSV / XLSX tables: each table is a list of rows (lists of cells), the first row is the header (columns by name)."""
    inv = _Inv(name)
    for rows in tables:
        _table(inv, [[("" if c is None else str(c)) for c in r] for r in rows], "", 1)
    return inv.finish()


def _first(d: dict, role: str, keys=None):
    for k in (keys or _JSON_KEYS[role]):
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def json_rows(obj) -> list:
    """[{name, variant, price (raw), category}] of a JSON list of objects, or an object holding one list; nested options / variants / sizes are flattened."""
    recs = obj if isinstance(obj, list) else ([v for v in obj.values() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)]
                                              if isinstance(obj, dict) else [])
    if recs and isinstance(recs[0], list):
        recs = max(recs, key=len)
    out = []
    for r in recs:
        if not isinstance(r, dict):
            continue
        d = {str(k).lower(): v for k, v in r.items()}
        name, price, cat, var = (_first(d, k) for k in ("name", "price", "category", "variant"))
        opts = _first(d, "options")
        if isinstance(opts, list) and opts:
            for o in opts:
                od = {str(k).lower(): v for k, v in o.items()} if isinstance(o, dict) else {"label": o}
                lab = _first(od, "label")
                p = _first(od, "price")
                out.append({"name": _clean(name), "variant": " ".join(x for x in (_clean(var), _clean(lab)) if x), "price": price if p is None else p, "category": _clean(cat)})
        else:
            out.append({"name": _clean(name), "variant": _clean(var), "price": price, "category": _clean(cat)})
    return out


def parse_json(obj, name: str = "") -> dict:
    inv = _Inv(name)
    for n, r in enumerate(json_rows(obj), 1):
        p = r["price"]
        if isinstance(p, (int, float)) and not isinstance(p, bool):
            st, price, var = "ok", round(float(p), 2), ""
        else:
            st, price, var = split_cell("" if p is None else p, bare=True)
        inv.add(r["name"], st, price, r["variant"] if st in ("range", "ask") else " ".join(x for x in (r["variant"], var) if x), r["category"], n, var if st in ("range", "ask") else "",
                "" if isinstance(p, (int, float)) and not isinstance(p, bool) else currency(str(p or "")))   # FLEEX_P267_V1
    return inv.finish()


def is_catalog(inv: dict) -> bool:
    return bool(inv) and inv.get("priced", 0) >= CATALOG_MIN_ITEMS


# ---- the data file the coder writes (JSON, a JS array, CSV) read back as rows ---------------------------------------------------------------
def js_array(text: str):
    """The first array literal after '=' or 'export default' as a Python list, or None. Tolerant: bare keys, single quotes, comments and trailing
    commas are fixed; anything that is code (a function, a variable, a call) gives None. The JS is never run."""
    prefix = re.compile(r"\s*(?://[^\n]*(?:\n|$)|/\*.*?\*/|import\s+(?:[^;\n]+\s+from\s+)?[\"'][^\"']+[\"']\s*;?)", re.S)
    while True:
        comment = prefix.match(text)
        if not comment:
            break
        text = text[comment.end():]
    m = re.match(r"\s*(?:(?:export\s+)?(?:const|let|var)\s+[\w$]+\s*=|export\s+default|[\w$.]+\s*=)\s*\[", text)
    if not m:
        return None
    i, n, out = m.end() - 1, len(text), []
    depth = 0
    while i < n:
        c = text[i]
        if c in "\"'`":
            q, j, buf = c, i + 1, []
            while j < n and text[j] != q:
                if text[j] == "\\" and j + 1 < n:
                    buf.append("'" if text[j:j + 2] == "\\'" else text[j:j + 2])
                    j += 2
                    continue
                buf.append('\\"' if text[j] == '"' and q != '"' else text[j])
                j += 1
            if q == "`" and "${" in "".join(buf):
                return None
            out.append('"' + "".join(buf) + '"')
            i = j + 1
        elif text.startswith("//", i):
            i = text.find("\n", i)
            i = n if i < 0 else i
        elif text.startswith("/*", i):
            i = text.find("*/", i)
            i = n if i < 0 else i + 2
        elif c in "[{":
            depth += 1
            out.append(c)
            i += 1
        elif c in "]}":
            while out and out[-1].strip() in ("", ","):
                out.pop()
            out.append(c)
            depth -= 1
            i += 1
            if depth == 0:
                break
        elif (c.isascii() and c.isalpha()) or c in "_$":
            w = re.match(r"[A-Za-z_$][\w$]*", text[i:]).group(0)
            nxt = text[i + len(w):].lstrip()[:1]
            if nxt == ":":
                out.append('"' + w + '"')
            elif w in ("true", "false", "null"):
                out.append(w)
            else:
                return None
            i += len(w)
        elif c in "+-.0123456789,:" or c.isspace():
            out.append(c)
            i += 1
        else:
            return None
    if depth != 0:
        return None
    try:
        return json.loads("".join(out))
    except ValueError:
        return None


def flatten_target(text: str, rel: str) -> tuple:
    """(rows, reason): the rows {name, variant, price (float or None), key} of a data file; rows is [] and reason says why when it cannot be read."""
    ext = rel.lower().rsplit(".", 1)[-1] if "." in rel else ""
    obj = None
    try:
        if ext == "json":
            obj = json.loads(text.lstrip("﻿"))
        elif ext in ("js", "mjs"):
            obj = js_array(text)
            if obj is None:
                return [], f"{rel} is JavaScript that is not a plain list of items (Fleex never runs project code)"
        elif ext == "csv":
            rd = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
            head = [h.strip().lower() for h in rd[0]] if rd else []
            roles = _roles(head)
            if "name" not in roles or "price" not in roles or any(len(r) != len(head) for r in rd[1:]):
                return [], f"{rel} is not a readable item table"
            obj = [dict(zip(head, r)) for r in rd[1:]]
        else:
            return [], f"{rel} is a page; Fleex checks catalog coverage only in JSON, JS-array or CSV data files"
    except (ValueError, csv.Error) as exc:
        return [], f"{rel} could not be read as data ({str(exc)[:80]})"
    out = rows_from_obj(obj)
    valid = isinstance(obj, list) and all(isinstance(x, dict) for x in obj)
    if isinstance(obj, dict):
        lists = [v for v in obj.values() if isinstance(v, list)]
        valid = len(lists) == 1 and all(isinstance(x, dict) for x in lists[0])
    return (out, "") if valid else ([], f"no list of items was found in {rel}")


def rows_from_obj(obj) -> list:
    """The rows {name, variant, price (float or None), key} of a parsed JSON list (rows with no name are left out)."""
    out = []
    for r in json_rows(obj):
        if not r["name"]:
            continue
        p = r["price"]
        if isinstance(p, (int, float)) and not isinstance(p, bool):
            price = round(float(p), 2)
        else:
            st, price, _ = split_cell("" if p is None else p, bare=True)
            price = price if st == "ok" else None
        row = {"name": r["name"], "variant": r["variant"], "price": price, "key": norm(r["name"] + " " + r["variant"])}
        if p is not None and str(p).strip() and price is None:
            row["invalid_price"] = True
        out.append(row)
    return out


def compare(inv: dict, rows: list, before=(), choice=None) -> dict:
    """The inventory against the rows of the data file, as a multiset of (key, price). choice 'no_price': a row with no price is expected for every
    unresolved item. before: the keys the data file already had before the job (an extra row with such a key is 'kept', not 'added')."""
    left = list(range(len(rows)))
    by_key = {}
    for i, r in enumerate(rows):
        by_key.setdefault(r["key"], []).append(i)

    def take(key, want=None):
        for i in by_key.get(key, []):
            if i in left and (want is None or (rows[i]["price"] is not None and round(rows[i]["price"], 2) == want)):
                left.remove(i)
                return i
        return None
    priced = [i for i in inv["items"] if i["price"] is not None and i["name"]]
    res = {"total": len(priced), "ok": 0, "missing": [], "changed": [], "made_up": [], "twice": [], "added": [], "kept": [], "renamed": []}
    todo = []
    for it in priced:
        if take(it["key"], it["price"]) is not None:
            res["ok"] += 1
        else:
            todo.append(it)
    for it in todo:
        i = take(it["key"])
        if i is None:
            res["missing"].append(it)
        else:
            res["changed"].append((it, rows[i]["price"]))
    # Match unresolved rows one occurrence at a time; leave-out preserves only
    # exact pre-existing surplus rows after the resolved rows have matched.
    before_left = list(before)
    if before_left and isinstance(before_left[0], dict):
        for it in priced:
            for r in before_left:
                if r["key"] == it["key"] and r["price"] == it["price"]:
                    before_left.remove(r)
                    break
    for it in inv["items"]:
        if it["price"] is not None or not it["key"] or choice == "leave_out":
            continue
        got = next((i for i in by_key.get(it["key"], []) if i in left and rows[i]["price"] is None and not rows[i].get("invalid_price")), None)
        if got is not None:
            left.remove(got)
        else:
            got = take(it["key"])
            if got is None:
                if choice == "no_price":
                    res["missing"].append(it)
            else:
                res["made_up"].append((it, rows[got]["price"]))
    known = {i["key"] for i in inv["items"]}
    extra = {}
    for i in left:
        r = rows[i]
        prior = next((b for b in before_left if isinstance(b, dict) and b["key"] == r["key"] and b["price"] == r["price"]), None)
        if prior is not None:
            before_left.remove(prior)
            res["kept"].append(r)
        elif r["key"] in before_left:
            res["kept"].append(r)
        else:
            extra.setdefault(r["key"], []).append(r)
    for key, rs in extra.items():
        if key in known:
            res["twice"].append((rs[0]["name"] + (f" ({rs[0]['variant']})" if rs[0]["variant"] else ""), len(rs)))
        else:
            res["added"] += rs
    for it in res["missing"]:       # a near match among the extras (difflib >= 0.85, or one name is the start of the other: "Babys Breath" / "Babys Breath Bunch")
        near = [r for r in res["added"] if difflib.SequenceMatcher(None, it["key"], r["key"]).ratio() >= 0.85
                or (min(len(it["key"]), len(r["key"])) >= 6 and (it["key"].startswith(r["key"]) or r["key"].startswith(it["key"])))]
        if near:
            res["added"].remove(near[0])
            res["renamed"].append((it, near[0]))
    res["pass"] = not (res["missing"] or res["changed"] or res["made_up"] or res["twice"] or res["added"] or res["renamed"])
    return res


def coverage_lines(inv: dict, res: dict, target: str, choice=None) -> list:
    """The report lines of one comparison (wording of the plan)."""
    src = inv["source"]
    sh = lambda it: f"{it['id']} {_show(it)}" + (f" ({money(it['price'], it.get('currency', ''))})" if it["price"] is not None else "")
    curs = {i.get("currency", "") for i in inv["items"] if i["price"] is not None}       # FLEEX_P268_V1: a data-file row has no currency of its own: the inventory's, when all priced items share one
    shared = next(iter(curs)) if len(curs) == 1 else ""
    out = []
    if res["pass"]:
        n = res["total"]
        out.append(f"CATALOG: all {n} priced items from {src} ({inv['items'][0]['id'] if inv['items'] else ''}-{inv['items'][-1]['id'] if inv['items'] else ''}) are in {target} "
                   "with the same names and prices" + (f" ({len(inv['dups'])} were listed twice in the file and kept once)" if inv["dups"] else "") + ".")
    else:
        bits = [f"CATALOG NOT COMPLETE: {res['ok']} of {res['total']} priced items from {src} are in {target} with the right name and price."]
        if res["missing"]:
            bits.append("Missing: " + ", ".join(sh(i) for i in res["missing"][:12]) + (f" and {len(res['missing']) - 12} more" if len(res["missing"]) > 12 else "") + ".")
        if res["changed"]:
            bits.append("Price changed: " + "; ".join(f"{i['id']} {_show(i)}: catalog {money(i['price'], i.get('currency', ''))}, data file " + (money(p, i.get('currency', '')) if p is not None else "no price")
                                                       for i, p in res["changed"][:8]) + ".")
        if res["added"]:
            bits.append("Not in the catalog (added): " + "; ".join(f"\"{r['name']}\"" + (f" {money(r['price'], shared)}" if r["price"] is not None else "") for r in res["added"][:8]) + ".")
        if res["twice"]:
            bits.append("Listed more times in the data file than in the catalog: " + ", ".join(f"{n} (x{c})" for n, c in res["twice"][:8]) + ".")
        if res["renamed"]:
            bits.append("Renamed? " + "; ".join(f"{i['id']} \"{_show(i)}\" is \"{r['name']}\" in the data file" for i, r in res["renamed"][:6]) + ".")
        out.append(" ".join(bits))
    for it, p in res["made_up"]:
        out.append(f"PRICE MADE UP: {it['id']} {_show(it)} has no price in the catalog ({it['why']}), but {target} gives " + (money(p, it.get('currency', '')) if p is not None else "an unreadable price") + ".")
    if res["kept"]:
        out.append(f"Kept from before (not in the catalog): {len(res['kept'])} items, e.g. {res['kept'][0]['name']}.")
    return out


def not_imported_line(inv: dict) -> str:
    """R4: the rows with no money amount, once, de-duplicated with a count."""
    if not inv["unpriced"]:
        return ""
    counts = {}
    for r in inv["unpriced"]:
        counts[r["name"]] = counts.get(r["name"], 0) + 1
    return "Not imported (no price in the catalog): " + ", ".join(f"{n} ({c} rows)" if c > 1 else n for n, c in list(counts.items())[:12]) \
        + (f" and {len(counts) - 12} more" if len(counts) > 12 else "") + "."


# ---- chunks for the coder -------------------------------------------------------------------------------------------------------------------
def row_text(it: dict) -> str:
    """c037 | Lily Bouquet | 24 stems | 90 | Lilies   (the price is ? when the catalog has none)"""
    p = "?" if it["price"] is None else ("%d" % it["price"] if it["price"] == int(it["price"]) else "%.2f" % it["price"])
    return f"{it['id']} | {it['name']} | {it['variant'] or '-'} | {p} | {it['category'] or '-'}"


def chunks(items: list, rows: int = CHUNK_ROWS, chars: int = ROWS_CHARS) -> list:
    """The items in source order cut into chunks of at most `rows` rows and `chars` characters of row text; a run of rows of one name (its
    variants) stays together unless it is longer than a chunk. Every item is in exactly one chunk."""
    grouped = {}
    for it in items:
        grouped.setdefault(norm(it["name"]), []).append(it)
    runs = list(grouped.items())
    out, cur, size = [], [], 0
    for _b, run in runs:
        w = sum(len(row_text(i)) + 1 for i in run)
        if cur and (len(cur) + len(run) > rows or size + w > chars):
            out.append(cur)
            cur, size = [], 0
        cur += run
        size += w
    if cur:
        out.append(cur)
    return out


def parse_ops(reply: str):
    """{"add": [...], "change": {...}} from the coder's answer (a ```json block, or the first {...}), or None."""
    reply = str(reply or "")
    blocks = re.findall(r"```(?:json)?\s*\n(.*?)```", reply, re.S) or [reply[reply.find("{"):reply.rfind("}") + 1]]
    for b in blocks:
        try:
            o = json.loads(b)
        except ValueError:
            continue
        if isinstance(o, dict) and ("add" in o or "change" in o) and isinstance(o.get("add", []), list) and isinstance(o.get("change", {}), dict):
            return {"add": [x for x in o.get("add") or [] if isinstance(x, dict)], "change": o.get("change") if isinstance(o.get("change"), dict) else {}}
    return None


def apply_ops(lst: list, ops: dict, allowed=None) -> tuple:
    """(the new list, the names of added entries that were dropped). 'change' updates entries by id; 'add' appends, with the next free number as
    id when the entry has none or the id is taken. allowed: the keys the catalog has; an added entry none of whose rows is in it is dropped."""
    lst = [dict(x) if isinstance(x, dict) else x for x in lst]
    used = {str(x.get("id")) for x in lst if isinstance(x, dict) and "id" in x}
    explicit = {str(x["id"]) for x in ops.get("add", []) if "id" in x}
    nums = [int(u) for u in used | explicit if u.isdigit()]
    nxt, dropped = (max(nums) if nums else 0) + 1, []

    def permitted(obj):
        keys = {norm(r["name"] + " " + r["variant"]) for r in json_rows([obj]) if r["name"]}
        return allowed is None or bool(keys) and keys <= set(allowed)

    for id_, fields in (ops.get("change") or {}).items():
        for x in lst:
            if isinstance(x, dict) and str(x.get("id")) == str(id_) and isinstance(fields, dict):
                updated = {**x, **{k: v for k, v in fields.items() if k != "id"}}
                if permitted(x) and permitted(updated):
                    x.update(updated)
                else:
                    dropped.append(str(x.get("name", "?")))
    for new in ops.get("add") or []:
        if not permitted(new):
            dropped.append(_clean(next((new[k] for k in new if str(k).lower() in _JSON_KEYS["name"]), "?")))
            continue
        if "id" not in new or str(new["id"]) in used:
            while str(nxt) in used or str(nxt) in explicit:
                nxt += 1
            new = {"id": nxt, **{k: v for k, v in new.items() if k != "id"}}
            nxt += 1
        used.add(str(new["id"]))
        lst.append(new)
    return lst, dropped
