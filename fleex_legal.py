"""fleex_legal 1.3.1: terms of service, subscriptions and auto-renewal, open-source and asset licences, and honest claims
for every website, app and game Fleex builds or changes. Malaysia first, plus the main international rules.

What it adds:
  1. Rules for the coder: a "## Terms, renewals, licences and claims" section in each project's FLEEX.md (added once to
     projects that have a FLEEX.md, also older ones). The coder gets FLEEX.md with every prompt.
  2. Checks: legal_scan (part of the security check) also looks for missing or one-sided terms, undisclosed auto-renewal,
     no online cancel, licence problems (copyleft or unknown licences, stripped licence notices, stock-photo previews,
     unlicensed font files) and claims that need proof (certifications, uptime, 'No. 1', made-up reviews, green claims).
  3. A project can record proof for its claims in FLEEX.md under "## Proof for claims"; a claim listed there is accepted.

This is engineering help, not legal advice: a real business should have a lawyer check its terms before launch.
Loaded by fleex_core (install(server)); safe to load twice."""
import json
import logging
import re
from pathlib import Path

S = None
SECTION = "## Terms, renewals, licences and claims"

TERMS_RULES = """Terms of service (sites that sell, take bookings, have accounts or subscriptions):
- A plain Terms page linked in the footer: business name, registration no. (if any), address, email, phone; what is provided; prices incl. delivery/taxes; payment; delivery time; cancellation, returns, refunds; accounts and acceptable use; complaints; governing law (Malaysia) and disputes (Tribunal for Consumer Claims); how terms change (notice first); version date.
- UNTICKED "I agree to the Terms and Privacy Policy" checkbox before sign-up or payment; record who agreed to which version, when.
- Never remove legal rights: no "no refunds under any circumstances", "not liable for anything", "change prices/terms any time without notice" (void; CPA 1999 Part IIIA; EU 93/13; UK CRA 2015; AU ACL).
- Malaysia e-commerce (CP (Electronic Trade Transactions) Regs 2024): show seller details, full price, payment, terms, delivery time; let buyers fix order errors; acknowledge orders at once. EU buyers: online "withdraw from contract" button (from 19 June 2026)."""

SUBSCRIPTION_RULES = """Subscriptions, trials, auto-renewal:
- Next to the price AND the button: renews automatically until cancelled, amount, how often, first charge date (and the price after a trial), minimum term, how to cancel.
- Separate express consent (unticked box or "Subscribe - RM X/month, renews until cancelled"); keep the record 3+ years.
- Cancel online as easily as signing up ("Cancel subscription" in the account, max one optional save offer, never phone/email only); confirm on screen and by email; stop charging.
- Reminders before a trial turns paid, before yearly renewals and before price rises (amount, date, how to cancel).
- Law: MY CPA 1999 s.10/s.12 and Part IIIA (no subscription-specific law yet); US ROSCA + California ARL; UK DMCC regime (2027); AU rules (July 2027); EU Digital Fairness Act (proposal due late 2026)."""

LICENCE_RULES = """Licences (code, fonts, images, media):
- Know each package's licence first. MIT/BSD/ISC/Apache-2.0: OK, keep notices (Apache: also NOTICE). GPL/LGPL in shipped code (browser JS, apps, games), AGPL even as a web service, MPL file changes: means sharing source - avoid unless the user agrees. No licence, SSPL, "non-commercial", Commons Clause: do not use.
- Keep /*! licence */ headers in bundled/minified files; keep a THIRD_PARTY_NOTICES.txt (or Credits page) with each package, licence, copyright.
- Fonts: Google Fonts OK; self-hosted fonts need their licence file beside them. Images/media: own, user's, or properly licensed (CC0, Unsplash/Pexels, CC-BY with credit; never CC-NC commercially); no watermarked stock, search-result images, other brands' logos/characters.
- Law: Copyright Act 1987 (MY) and Berne Convention."""

CLAIMS_RULES = """Honest claims, reviews, trust signals:
- Only claims that are true and provable now; record proof under "## Proof for claims" below. No "No. 1", "best in Malaysia", "award-winning", customer counts, "99.99% uptime", "clinically proven", "100% guaranteed" without proof.
- Never invent certifications: SOC 2, ISO, PCI DSS, HIPAA, "GDPR compliant", Halal (JAKIM-recognised certificate only), SIRIM.
- No made-up or AI-written reviews, ratings, testimonials, customer logos or "as seen on" badges; staff/paid reviews say so; never hide bad reviews. If there are no real reviews, leave the section out.
- No "eco-friendly/sustainable/carbon neutral" without specific proof (EU ban from 27 Sept 2026). "Was RM X" only if truly sold at RM X.
- No placeholder content (Lorem ipsum, John Doe, sample products, stock avatars) on a live site.
- Law: MY Trade Descriptions Act 2011 and CPA 1999 s.9-s.12 (company fines up to RM250,000, RM500,000 repeat); Malaysian Code of Advertising Practice; US FTC fake-review rule (2024); UK DMCC (fake reviews banned since April 2025); EU UCPD; AU ACL."""


# ----------------------------------------------------------------------------------------------------------------
# 1. the rules in FLEEX.md
# ----------------------------------------------------------------------------------------------------------------
# audit part 2: a bare 'monthly' ('monthly specials') or 'subscribe' (a newsletter box) no longer counts; a price per period does
SUBSCRIPTION_HINT = re.compile(r"/\s*(month|mo|year|yr|bulan|tahun)\b|per (month|year)|(billed|charged|paid|pay|renews?) (monthly|yearly|annually)|"
                               r"(monthly|yearly|annual) (plan|fee|payment|billing|subscription|membership)|"
                               r"\bsubscriptions?\b(?! to (our|the|my) (newsletter|mailing))|\blangganan\b|"
                               r"free trial|percubaan percuma|auto-?renew|recurring|billing cycle|membership plan", re.I)


def _texts(root: Path, exts, limit=40, size=400_000) -> dict:
    out = {}
    skip = {"node_modules", ".git", "__pycache__", "venv", ".venv", "dist", "build", "backups", "library"}
    try:
        for p in sorted(Path(root).rglob("*")):
            rel = p.relative_to(root)
            if set(rel.parts[:-1]) & skip or not p.is_file() or p.suffix.lower() not in exts:
                continue
            if p.stat().st_size <= size:
                out[str(rel).replace("\\", "/")] = p.read_text("utf-8", errors="replace")
            if len(out) >= limit:
                break
    except Exception as exc:
        logging.info("fleex_legal: reading %s: %s", root, exc)
    return out


def section_text(root=None, plan=None) -> str:
    sub = False
    if root is not None:
        sub = bool(SUBSCRIPTION_HINT.search(" ".join(_texts(Path(root), {".html", ".htm", ".js", ".py"}, 30).values())[:600_000]))
    if isinstance(plan, dict) and re.search(r"subscri|recurring|membership|monthly", json.dumps(plan)[:20000], re.I):
        sub = True
    parts = [TERMS_RULES] + ([SUBSCRIPTION_RULES] if sub else
                             ["Subscriptions: none found. If one is added later, the subscription rules apply (Fleex adds them)."]) \
        + [LICENCE_RULES, CLAIMS_RULES]
    return f"{SECTION}\n(Not legal advice: have a lawyer check a real business before launch.)\n\n" + "\n\n".join(parts) + \
        "\n\n## Proof for claims\n(List each claim the site makes and its proof, e.g. '- Halal: JAKIM certificate no. ...')\n\n"


def add_section(root, plan=None) -> bool:
    """Adds the section to the project's FLEEX.md once (or the subscription rules when a subscription appears later)."""
    md = Path(root) / "FLEEX.md"
    try:
        text = S._md_read(md) if hasattr(S, "_md_read") else md.read_text("utf-8", errors="replace")   # FLEEX_MD_ASK_V1: while a review runs, changes are only noted
    except Exception:
        return False
    wr = S._md_write if hasattr(S, "_md_write") else (lambda p, t: p.write_text(t, "utf-8"))
    if SECTION in text:
        if "Subscriptions: none found." in text and section_text(root, plan).find(SUBSCRIPTION_RULES[:40]) >= 0:
            wr(md, text.replace("Subscriptions: none found. If one is added later, the subscription rules apply (Fleex adds them).",
                                SUBSCRIPTION_RULES, 1))
            return True
        return False
    sec = section_text(root, plan)
    text = text.replace("## Learned rules", sec + "## Learned rules", 1) if "## Learned rules" in text else text.rstrip() + "\n\n" + sec
    wr(md, text)
    return True


# ----------------------------------------------------------------------------------------------------------------
# 2. checks
# ----------------------------------------------------------------------------------------------------------------
def _visible(html: str) -> str:
    t = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html)
    t = re.sub(r"(?s)<!--.*?-->", " ", t)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))


def proven(root) -> str:
    try:
        text = (Path(root) / "FLEEX.md").read_text("utf-8", errors="replace")
    except Exception:
        return ""
    m = re.search(r"## Proof for claims\n(.*?)(\n## |\Z)", text, re.S)
    # audit part 2: the '(List each claim ... e.g. - Halal: JAKIM certificate no. ...)' line Fleex writes itself is not proof
    return "\n".join(ln for ln in m.group(1).lower().splitlines() if not ln.strip().startswith("(")) if m else ""


CLAIMS = (  # (pattern, what it is, level)
    (r"\bsoc\s?2\b", "a SOC 2 claim", "bad"),
    (r"\biso\s?(27001|9001|14001|22000|13485)\b", "an ISO certification claim", "bad"),
    (r"\bpci[ -]?dss\b|\bpci compliant\b", "a PCI DSS claim", "bad"),
    (r"\bhipaa\b", "a HIPAA claim", "bad"),
    (r"\bgdpr[ -]compliant\b|\bpdpa[ -]compliant\b", "a 'compliant' claim", "warn"),
    (r"\bhalal\b", "a Halal claim (only with a JAKIM-recognised certificate)", "warn"),
    (r"\bsirim\b", "a SIRIM claim", "warn"),
    (r"\b(bank|military)[- ]grade\b", "a 'bank/military-grade' claim", "warn"),
    (r"\b99(\.9+)?\s?%\s*(uptime|availability)\b|\buptime of 99", "an uptime figure", "warn"),
    (r"(?<!step )(?<!item )(?<!order )(?<!tip )(?<!part )(?<!page )(?<!rule )#\s?1\b(?![\d,])|\bnumber one\b|\bno\.?\s?1\s+(in|choice|brand|seller|rated|pilihan)\b|\bbest in (malaysia|kl|kuala lumpur|town|the world)\b|"
     r"\bterbaik di malaysia\b", "a 'No. 1 / best' claim", "warn"),
    (r"\baward[- ]winning\b|\bpemenang anugerah\b", "an award claim", "warn"),
    (r"\btrusted by\b|\bas (seen|featured) (on|in)\b|\bour clients include\b", "a 'trusted by / as seen on' claim", "warn"),
    (r"\b\d{1,3}(,\d{3})+\+?\s*(happy |satisfied )?(customers|users|clients|downloads|orders)\b|\b\d+k\+?\s*(customers|users|clients)\b",
     "a customer count", "warn"),
    (r"\bclinically (proven|tested)\b|\bdoctor[- ]recommended\b|\bscientifically proven\b", "a medical/scientific claim", "bad"),
    (r"\b100\s?% (guaranteed|safe|natural|organic)\b|\bguaranteed results\b", "a '100% / guaranteed' claim", "warn"),
    (r"\beco[- ]friendly\b|\benvironmentally friendly\b|\bcarbon[- ]neutral\b|\bsustainable\b|\bmesra alam\b", "a green claim", "warn"),
)
FAKE_PEOPLE = re.compile(r"\b(john|jane) (doe|smith)\b|\blorem ipsum\b|\bcustomer name\b|\bhappy customer\b|"
                         r"randomuser\.me|pravatar\.cc|i\.pravatar|ui-avatars\.com|thispersondoesnotexist|placehold\.(it|co)|via\.placeholder", re.I)
REVIEW_BLOCK = re.compile(r"(?is)<[^>]+(class|id)=[\"'][^\"']*(testimonial|review|rating)[^\"']*[\"'][^>]*>(.{0,1500})")
STOCK = re.compile(r"(shutterstock|istock|gettyimages|depositphotos|adobestock|dreamstime|123rf|alamy|freepik[-_]premium|watermark)", re.I)
COPYLEFT = re.compile(r"\b(A?GPL|LGPL|SSPL|EUPL|OSL|CC-BY-NC|CC-BY-ND|Commons Clause|BUSL|Elastic)\b", re.I)
PERMISSIVE = re.compile(r"\b(MIT|ISC|BSD|Apache|0BSD|Unlicense|CC0|Zlib|Python-2\.0|PSF|MPL|BlueOak|WTFPL)\b", re.I)


def claim_rows(root: Path, pages: dict) -> list:
    out = []
    proof = proven(root)
    text = " ".join(_visible(v) for v in pages.values()).lower()
    for pat, what, level in CLAIMS:
        m = re.search(pat, text, re.I)
        if not m:
            continue
        said = m.group(0).strip()
        key = re.sub(r"[^a-z0-9 ]", " ", said.lower()).split()
        if proof and (" ".join(key) in proof or any(w in proof for w in key if len(w) >= 4 or w in ("soc", "iso", "pci"))):
            continue
        where = next((n for n, v in pages.items() if re.search(pat, _visible(v), re.I)), "")
        out.append((level, f"Claim needs proof: {what} ('{said}' in {where}). Keep it only if it is true and the proof is listed under "
                           "'## Proof for claims' in FLEEX.md; otherwise remove it (Trade Descriptions Act 2011, CPA s.10; FTC, UK DMCC, EU UCPD)"))
    for name, html in pages.items():
        for m in REVIEW_BLOCK.finditer(html):
            if FAKE_PEOPLE.search(m.group(3)):
                out.append(("bad", f"Made-up reviews/testimonials in {name} (placeholder names or stock avatars): use real reviews with "
                                   "permission or remove the section (fake reviews are banned: CPA s.10, FTC rule, UK DMCC, EU)"))
                break
        else:
            if re.search(r"lorem ipsum", html, re.I):
                out.append(("warn", f"Placeholder text (Lorem ipsum) in {name}: replace it before publishing"))
    return out


def terms_rows(root: Path, pages: dict, code: dict) -> list:
    out = []
    allhtml = "\n".join(pages.values()).lower()
    vis = " ".join(_visible(v) for v in pages.values()).lower()
    names = " ".join(pages).lower()
    shop = bool(re.search(r"add to cart|checkout|troli|tambah ke troli|buy now|beli sekarang|place order|order now", vis))
    accounts = bool(re.search(r"type=[\"']?password", allhtml))
    subs = bool(SUBSCRIPTION_HINT.search(vis))
    paid = shop or subs or bool(re.search(r"\b(rm|usd|\$)\s?\d", vis)) and bool(re.search(r"book|tempah|order|pay|bayar", vis))
    terms_page = bool(re.search(r"terms|terma|syarat|tos\b", names)) or bool(re.search(r">\s*(terms|terms of (service|use)|terms (and|&amp;|&) conditions|terma|syarat)", allhtml))
    if (accounts or subs or paid) and not terms_page and not shop:          # shops are already checked by the older scan
        out.append(("warn" if not subs else "bad",
                    "No Terms page: a site with " + ("subscriptions" if subs else "accounts" if accounts else "paid bookings/orders") +
                    " needs Terms of service linked in the footer (who you are, prices, cancellation/refunds, complaints, governing law)"))
    if accounts or subs:
        for name, html in pages.items():
            signup = re.search(r"type=[\"']?password", html, re.I) and re.search(r"sign ?up|register|create (an |your )?account|daftar", html, re.I)
            if signup or (subs and re.search(r"subscribe|langgan", html, re.I)):
                agree = re.search(r"(?is)<input[^>]*type=[\"']?checkbox[^>]*>.{0,300}(agree|setuju|terms|terma|syarat)", html) or \
                    re.search(r"(?is)(agree|setuju)[^<]{0,80}(terms|terma|syarat)", html)
                if not agree:
                    out.append(("warn", f"{name}: no 'I agree to the Terms and Privacy Policy' checkbox at sign-up/payment (and keep a record of who agreed to which version)"))
                elif re.search(r"(?is)<input[^>]*type=[\"']?checkbox[^>]*\bchecked\b[^>]*>.{0,300}(agree|setuju|terms|terma)", html):
                    out.append(("bad", f"{name}: the Terms checkbox is ticked in advance (it must be unticked for a real agreement)"))
    terms_text = " ".join(_visible(v) for n, v in pages.items() if re.search(r"terms|terma|syarat", n, re.I)).lower()
    for pat, what in ((r"no refunds? (under|in) any circumstances|non-refundable under any|tiada bayaran balik dalam apa jua keadaan", "'no refunds under any circumstances'"),
                      (r"not (be )?(liable|responsible) for any(thing| loss| damage)|tidak bertanggungjawab ke atas sebarang", "'not liable for anything'"),
                      (r"(change|modify|amend)[^.]{0,60}(at any time|anytime)[^.]{0,40}without (prior )?notice", "'change the terms or price at any time without notice'")):
        if re.search(pat, terms_text or vis):
            out.append(("bad", f"One-sided term {what}: such terms are void for consumers and can be an offence (CPA 1999 Part IIIA; "
                               "statutory guarantees cannot be excluded). Rewrite it fairly"))
    if terms_text:
        missing = [label for label, pat in (("who you are (business name and contact)", r"@|email|e-mel|phone|telefon|tel\b"),
                                            ("cancellation/refunds", r"cancel|refund|batal|bayaran balik|pemulangan"),
                                            ("governing law", r"governing law|laws of malaysia|undang-undang malaysia|jurisdiction"),
                                            ("how the terms change", r"chang|update|pinda|kemas kini"),
                                            ("the date of this version", r"(last )?updated|effective|berkuat kuasa|20\d\d"))
                   if not re.search(pat, terms_text)]
        if missing:
            out.append(("warn", "Terms page is missing: " + "; ".join(missing)))
    return out


def subscription_rows(root: Path, pages: dict, code: dict) -> list:
    out = []
    vis = " ".join(_visible(v) for v in pages.values()).lower()
    allcode = "\n".join(code.values()).lower()
    if not (SUBSCRIPTION_HINT.search(vis) or re.search(r"stripe\.(subscriptions|checkout)[^\n]{0,80}subscription|mode:\s*['\"]subscription|interval['\"]?\s*[:=]\s*['\"](month|year)", allcode)):
        return out
    if not re.search(r"renews? automatically|auto-?renew|automatically renew|until (you )?cancel|diperbaharui secara automatik|sehingga dibatalkan|recurring", vis):
        out.append(("bad", "Subscription: the page does not say it renews automatically until cancelled (say it next to the price and the button: "
                           "amount, how often, first charge date, how to cancel - CPA s.10/s.12; US ROSCA; UK/AU/EU rules)"))
    if re.search(r"free trial|percubaan percuma|\btrial\b", vis) and not re.search(r"(then|after|selepas|kemudian)[^.]{0,60}(rm|\$|usd)\s?\d|trial ends|tamat percubaan", vis):
        out.append(("bad", "Free trial: say what it costs after the trial and when the first charge is (e.g. 'free for 7 days, then RM 19/month')"))
    if not re.search(r"cancel (any ?time|online|subscription|your subscription|plan)|batal(kan)? (langganan|bila-bila)", vis):
        out.append(("bad", "Subscription: no online 'Cancel subscription' found (cancelling must be as easy as signing up; no phone-only cancelling)"))
    if re.search(r"(call|phone|email|whatsapp|hubungi)[^.]{0,40}(to|untuk) (cancel|batal)", vis):
        out.append(("bad", "Subscription: cancelling seems to need a call/email/message - offer a cancel button online too"))
    if allcode and re.search(r"subscri", allcode) and not re.search(r"remind|peringatan|renewal_notice|upcoming_invoice|trial_will_end", allcode):
        out.append(("warn", "Subscription: no renewal/trial-end reminder found in the code (send one before a trial turns paid, before yearly renewals and before price rises)"))
    return out


def _dep_licences(root: Path) -> list:
    """[(package, licence or '')] for npm packages (from node_modules or package-lock) and Python requirements (if installed)."""
    out = []
    pj = root / "package.json"
    if pj.is_file():
        try:
            deps = json.loads(pj.read_text("utf-8", errors="replace")).get("dependencies") or {}
        except Exception:
            deps = {}
        lock = {}
        try:
            lock = json.loads((root / "package-lock.json").read_text("utf-8", errors="replace")).get("packages") or {}
        except Exception:
            pass
        for name in list(deps)[:200]:
            lic = ""
            try:
                meta = json.loads((root / "node_modules" / name / "package.json").read_text("utf-8", errors="replace"))
                lic = meta.get("license") or ""
                if isinstance(lic, dict):
                    lic = lic.get("type", "")
            except Exception:
                lic = str((lock.get(f"node_modules/{name}") or {}).get("license") or "")
            out.append((f"npm:{name}", str(lic)))
    req = root / "requirements.txt"
    if req.is_file():
        import importlib.metadata as md
        for line in req.read_text("utf-8", errors="replace").splitlines()[:200]:
            name = re.split(r"[<>=!~;\[ ]", line.strip(), 1)[0]
            if not name or name.startswith(("#", "-")):
                continue
            lic = ""
            try:
                meta = md.metadata(name)
                lic = meta.get("License-Expression") or ""
                if not lic:
                    cls = [c.split("::")[-1].strip() for c in (meta.get_all("Classifier") or []) if c.startswith("License ::")]
                    lic = ", ".join(cls) or (meta.get("License") or "")[:60]
            except Exception:
                lic = "?"        # not installed here: unknown
            out.append((f"pypi:{name}", lic))
    return out


def licence_rows(root: Path, pages: dict, code: dict) -> list:
    out = []
    deps = _dep_licences(root)
    bad = [f"{n} ({l})" for n, l in deps if l and l != "?" and COPYLEFT.search(l)]
    unknown = [n for n, l in deps if not l]
    if bad:
        out.append(("bad", "Copyleft or restricted licences: " + ", ".join(bad[:8]) + ". GPL/LGPL code shipped to users, or AGPL used over "
                           "the internet, means publishing your source under the same licence; NC/SSPL/BUSL limit commercial use. Replace it, or confirm with the user"))
    if unknown:
        out.append(("warn", "Packages with no licence stated: " + ", ".join(unknown[:8]) + " - no licence means no permission; check before using"))
    if any(l == "?" for _, l in deps):
        out.append(("warn", "Python package licences could not be read here (not installed): run  pip install pip-licenses && pip-licenses  in the project"))
    notices = any(re.search(r"third[_-]?party|notice|credits|licen[cs]e|attribution", p.name, re.I)
                  for p in list(root.glob("*")) + list(root.glob("*/*")) if p.is_file() and "node_modules" not in p.parts)
    vendored = [n for n, v in code.items() if re.search(r"(\.min\.js$|(^|/)(vendor|lib|libs|third[_-]?party)/)", n)]
    stripped = [n for n in vendored if not re.search(r"@license|license|licence|copyright|\(c\)|©|/\*!", code[n][:3000], re.I)]
    if stripped:
        out.append(("bad", "Library files without their licence header: " + ", ".join(stripped[:6]) + " - keep the /*! ... */ licence comment (MIT/BSD/Apache require it)"))
    if (deps or vendored) and not notices:
        out.append(("warn", "No THIRD_PARTY_NOTICES (or Credits page) listing the packages used, their licences and copyright notices"))
    fonts = [p for p in root.rglob("*") if p.suffix.lower() in (".woff", ".woff2", ".ttf", ".otf") and "node_modules" not in p.parts][:20]
    if fonts and not any(re.search(r"ofl|licen[cs]e|font", q.name, re.I) for f in fonts for q in f.parent.iterdir() if q.suffix.lower() in (".txt", ".md", "")):
        out.append(("warn", "Font files without a licence file next to them: " + ", ".join(sorted({f.name for f in fonts})[:5]) +
                            " (Google Fonts are OFL/Apache: add OFL.txt; paid fonts need a web licence)"))
    media = [str(p.relative_to(root)) for p in root.rglob("*") if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".mp3")
             and STOCK.search(p.name) and "node_modules" not in p.parts][:6]
    linked = sorted({m.group(0) for v in pages.values() for m in re.finditer(r"(?i)https?://[^\"' )]*(shutterstock|istockphoto|gettyimages|depositphotos|stock\.adobe|dreamstime|123rf|alamy)[^\"' )]*", v)})[:4]
    media += sorted({m.group(1) for v in pages.values() for m in re.finditer(r"(?i)src=[\"']([^\"']+)[\"']", v)
                     if STOCK.search(m.group(1)) and not m.group(1).startswith("http")} - set(media))[:4]
    if media or linked:
        out.append(("bad", "Stock-photo previews or watermarked files: " + ", ".join(media + linked) + " - buy the licence or use your own / free-licensed images"))
    return out


def extra_scan(root) -> list:
    root = Path(root)
    pages = _texts(root, {".html", ".htm"}, 40)
    code = _texts(root, {".js", ".mjs", ".py", ".ts", ".jsx", ".tsx"}, 60)
    out = []
    for f in (terms_rows, subscription_rows, licence_rows):
        try:
            out += f(root, pages, code)
        except Exception as exc:
            logging.info("fleex_legal: %s failed: %s", f.__name__, exc)
    try:
        out += claim_rows(root, pages)
    except Exception as exc:
        logging.info("fleex_legal: claim check failed: %s", exc)
    return out


CARD_FIELD = re.compile(r"(?i)<input\b[^>]*\b(name|id)=[\"']?(card|card-?number|cc-?number|cardnumber|cvv|cvc|cc-?csc)\b[^>]*>|"
                        r"autocomplete=[\"']?cc-(number|csc)")


def install(server):
    global S
    S = server
    return True
