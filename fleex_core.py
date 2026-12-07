"""Fleex core upgrades (loaded at the end of server.py by one line: `import fleex_core; fleex_core.install(...)`).

What this file adds, without changing any model name or setting:
  1. Run events get a sequence number, and every run has a task state
     (planning / running / awaiting_approval / awaiting_input / verifying / completed / incomplete / failed / cancelled).
  2. The page can re-attach to a run from where it left off (/api/run/stream?after=N), ask for the run's state
     (/api/run/state) and get back an approval or picture card that is still waiting.
  3. Approvals carry an id: a stale or double click can never approve a different, later request.
  4. "Auto-approve shell" only lasts for the run it was ticked for, and commands that delete, move or overwrite
     things, or touch Fleex's own folder, still ask.
  5. Fleex's own program files can only be changed through a clearly marked SELF-UPDATE approval, with a backup first.
     Its data files (chats, memories, indexes) cannot be written by agent tools at all.
  6. Short messages ("continue", "fix it", "hello there") no longer get all 65 tools (about 37,000 characters of tool
     descriptions, which with the 10,800-character system prompt filled the whole 16K context window before the chat even
     started): they get the core tools plus any group their words match; use_tool still reaches every other tool.
  6b. Long tool results no longer push the task out of the model's memory: older results are shortened before each model
     call, so the request, the plan and the newest results always fit in NUM_CTX.
  7. If CODER_MODEL is not installed, the coder falls back to an installed one (and says so) instead of failing.
  8. Clear error messages when Ollama is not running or a model is missing.
  9. A run that ends right after announcing its next step, or at the step limit, is marked "incomplete" (with a note
     saying so) instead of looking finished or crashing; read_file tells the model when a file is too big to read whole.
  10. Plain Code-tab chats (file access off) can be re-attached after a refresh too.
  v1.1:
  11. The context budget is measured, not guessed: the real size of the tool descriptions and of the system prompt, the
      chat model's real context size, and one safety margin. Nothing is shortened unless the context really overflows.
  12. Coverage check: when Fleex is about to answer about a file it only partly saw, it is told once exactly which lines
      it saw and which it did not, so it looks at the rest first (or says which part it looked at).
  13. file_outline tool: every function, class or heading of a file with its line number, in one call.
  14. The start-up warm-up loads only the chat model (the coder loads when it is used, with its own context size).
  15. CHAT_CTX: the chat model's context window is 24576 tokens (was 16384). After the warm-up Fleex checks that the
      model still fits fully on the graphics card and says so in the log when it does not.
  16. Slimmer system prompt: rules about tools that are not sent with a message (pictures, calendar, documents, video,
      research, new projects, reviews, Fleex's own files) are left out for that message. No rule is reworded: when its
      tools are sent, the rule is there exactly as before.
  v1.2:
  17. Websites are checked for real (fleex_site.py): preview_page waits until a page is ready (network quiet, fonts,
      pictures, content, stable layout) instead of a fixed 800 ms; build_project ends with a check of every page on a
      computer and a phone screen (errors, missing files, broken links, sideways scrolling, every button clicked, every
      form sent, requested features looked for), the coder repairs what fails and the check runs again (at most 2
      repairs). The result is PASS / PARTIAL / FAIL from the checks, shown to the user and saved with the reply.
      verify_site lets Fleex re-check a site after it fixes it, and it is reminded to when it changed a checked site.
  19. v1.3, the task engine (fleex_task.py): a short request to CHANGE a project ("add this catalog to adara 2", "the
      cart is broken", "user data is leaking") is investigated, planned by TASK_PLANNER (your gpt-oss), carried out by the
      coding model (one approval, backups), checked (website check, security scan), and reported PASS/PARTIAL/FAIL. The
      chat model can no longer write a project's code files itself: code work always goes to the coding model.
  18. search_in_files skips the library, video notes, reviews and backups, stops after SEARCH_SECONDS, and searches just
      one file when it is given a file. file_outline says that it lists definitions (not calls).
  v1.3.1:
  20. Terms of service, subscriptions/auto-renewal, open-source and asset licences, honest claims (fleex_legal.py): rules
      in each project's FLEEX.md for the coder, and checks in the security/legal scan. Task-engine jobs now give the
      coder the project's FLEEX.md rules, and report legal problems the job added (older ones are listed separately).
  21. The models window (fleex_watch.py): every model call is recorded in model_activity.log and shown live in a second
      window (which model, its job, what it was asked, its thinking, answer and tool calls, time and speed).
  22. An approval card waits APPROVAL_WAIT = 1800 s (30 minutes) before it counts as Deny (was 120 s).
  v1.3.2:
  23. The models window shows everything: calls where Fleex waits for the whole answer (the coder) are streamed too, so
      their text shows as it is written; "still working" lines while a model is silent (loading, reading the prompt);
      which models Ollama has loaded and how much runs on the CPU; the calls already running when the window opens;
      and the whole request and answer of every call in the model_calls folder.

Everything here wraps the existing functions (the same pattern the patches in server.py use), so removing the loader line
restores the old behaviour exactly.
"""
import contextvars
import json
import logging
import sys
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from dataclasses import dataclass
from typing import Optional

VERSION = "2.0.70"       # the installed Fleex version: the launcher shows it; every patch updates it
APPROVAL_WAIT = 1800         # seconds an approval card waits before it counts as Deny (30 minutes)
CHAT_CTX = 24576             # the chat model's context window in tokens (was 16384). Lower it (e.g. 20480 or 16384) if the
                             # log says the chat model no longer fits on the graphics card.
CHARS_PER_TOKEN = 3.2        # characters per token, on the safe side (English is about 4, code and JSON about 3)
SAFETY = 0.95                # the one safety margin on the context window
ANSWER_TOKENS = 2048         # room kept free for the model's answer
KEEP_FULL_RESULTS = 2        # the newest tool results always stay whole
FIT_TARGET = 0.6             # when the conversation is too long, shorten it to this part of the room, so it can grow again for a while
OWN_CODE = ("server.py", "qwen_agent.py", "fleex_core.py", "fleex_task.py", "fleex_catalog.py", "fleex_site.py", "fleex_legal.py", "fleex_watch.py",
            "index.html", "launch_agent.ps1", "launch_agent.bat", "Fleex models window.bat", "fake_ollama.py",
            "test_fleex.py", "test_site.py", "test_acceptance.py")
try:        # Fleex 2: the server's program lives in parts\NN_name.py
    OWN_CODE += tuple("parts\\" + _p.name for _p in sorted((Path(__file__).resolve().parent / "parts").glob("*.py")))
except Exception:
    pass
CATALOG_CHUNKS_ON = True      # P2.4a (2.0.19): a big catalog is fed to the coder in chunks of 25 rows (fleex_task.catalog_write); False = today's one-prompt path (the coverage check still runs)
NEW_PROJECT_ON = False     # P2.4b (2.0.41): every new project built as approved steps under a parent record (fleex_task.np_*); OFF since 2.0.42 (blind sets np_v1/np_v2 failed recall); switch on only after a fix passes a new blind set; False = 2.0.40 (build_project as before)
EXPAND_SEARCH_ON = True       # P1.3 (2.0.39, FLEEX_EXPANSION_V1): the planner also gets the lines around the places in the code the message is about
                              # (fleex_task.add_expansion), inside the same code budget. ON since 2.0.40 (the frozen E2 set passed); False = the 2.0.38 planner prompt
EXPAND_HOPS = 0               # P1.3 E2 candidate: with EXPAND_SEARCH_ON, also the code N call(s) away from those places, in the same budget; 0 = off
OWN_DATA = ("agent_data.json", "agent_data.bak", "agent_data.tmp", "embeddings.json", "chat_index.json", "chat_index.tmp")
STATES = ("pending", "planning", "running", "awaiting_approval", "awaiting_input", "verifying",
          "completed", "incomplete", "failed", "cancelled")
VERIFY_TOOLS = {"test_code", "preview_page", "security_scan", "review_file", "review_project", "check_page"}

S = None   # the server module, set by install()
_SITE = None   # fleex_site, when it loaded
_LEGAL = None  # fleex_legal, when it loaded
_WATCH = None  # fleex_watch, when it loaded
_TASK = None   # fleex_task, when it loaded


# ---------------------------------------------------------------------------------------------------------------
# FLEEX_TYPED_RESULT_V1 (2026-11-18, P0.2): what the task engine's handle() returns, and the ONE adapter the chat route uses.
# ---------------------------------------------------------------------------------------------------------------
# status -> may the normal chat agent (with its tools) run after the engine? ONE table; may_execute is only ever derived from it,
# never set on its own. A status that is not a key here is "no execution".
#   not_handled  the engine did not take the message (ordinary chat, a question): the chat agent runs as before
#   delegated    the engine did its part and hands steps to the chat agent ("Steps left for you", "Steps for you to do now")
#   needs_input  the engine asked the user a question (needs `question`)      held       a hold: declined plan, nothing to do, stopped
#   completed / partial / failed / cancelled   a finished job (or audit) report: the no-tools reporter tells the user
ENGINE_STATUS_EXECUTES = {"not_handled": True, "delegated": True, "needs_input": False, "held": False,
                          "completed": False, "partial": False, "failed": False, "cancelled": False}
HANDOFF_MARKERS = ("Steps left for you", "Steps for you to do now")     # legacy notes that hand work to the chat agent
_ENGINE_UNUSABLE = ("[Fleex task engine] The engine gave an answer Fleex cannot use ({why}), so nothing was run. Tell the user that in one "
                    "sentence and ask them to try again. Do not change any file.")


class EngineNote(str):
    """The note text handle() has always returned (so every caller and test that reads it as a string keeps working), carrying its status."""
    status, question, job_id = "completed", None, None


def engine_note(status: str, text: str, question=None, job_id=None) -> "EngineNote":
    n = EngineNote(text)
    n.status, n.question, n.job_id = status, question, job_id
    return n


@dataclass(frozen=True)
class EngineResult:
    """{status, text, may_execute, question, job_id}. job_id is reserved for the job record (P2.1) and is None today."""
    status: str
    text: str = ""
    question: Optional[str] = None
    job_id: Optional[str] = None

    @property
    def may_execute(self) -> bool:
        return ENGINE_STATUS_EXECUTES.get(self.status, False)

    def as_dict(self) -> dict:
        return {"status": self.status, "text": self.text, "may_execute": self.may_execute, "question": self.question, "job_id": self.job_id}


def _engine_failed(why: str) -> "EngineResult":
    return EngineResult("failed", _ENGINE_UNUSABLE.format(why=why))


def as_engine_result(raw, handoff_markers=HANDOFF_MARKERS) -> "EngineResult":
    """The one adapter: None, a legacy string note, an EngineNote, an EngineResult or a dict -> a validated EngineResult.
    Anything malformed or inconsistent becomes status 'failed' (no execution, plain text)."""
    try:
        if raw is None:
            return EngineResult("not_handled")
        if isinstance(raw, EngineNote):
            status, text, question, job_id = raw.status, str(raw), raw.question, raw.job_id
        elif isinstance(raw, EngineResult):
            status, text, question, job_id = raw.status, raw.text, raw.question, raw.job_id
        elif isinstance(raw, str):         # a legacy note: handed to the chat agent only when it says so, otherwise a report
            status = "not_handled" if not raw else "delegated" if any(m in raw for m in handoff_markers) else "completed"
            text, question, job_id = raw, None, None
        elif isinstance(raw, dict):
            status, text, question, job_id = raw.get("status"), raw.get("text", ""), raw.get("question"), raw.get("job_id")
            if "may_execute" in raw and raw["may_execute"] is not ENGINE_STATUS_EXECUTES.get(status, False):
                return _engine_failed("its permission to run did not fit its status")
        else:
            return _engine_failed(f"unknown result type {type(raw).__name__}")
        if status not in ENGINE_STATUS_EXECUTES:
            return _engine_failed(f"unknown status {status!r}")
        if not isinstance(text, str) or not all(x is None or isinstance(x, str) for x in (question, job_id)):
            return _engine_failed("a field has the wrong type")
        if status == "not_handled" and text:
            return _engine_failed("a note came with 'not handled'")
        if status != "not_handled" and not text.strip():
            return _engine_failed("no text came with the status")
        if status == "needs_input" and not (question or "").strip():
            return _engine_failed("a question was expected")
        if status == "delegated" and not any(m in text for m in handoff_markers):
            return _engine_failed("it hands over work but names no steps")
        return EngineResult(status, text, question, job_id)
    except Exception as exc:       # never let a bad result stop the reply or run a tool
        return _engine_failed(type(exc).__name__)


def engine_plain_text(res: "EngineResult") -> str:
    """The engine's note as plain text for the user, for when the reporter cannot be built or fails while streaming: the
    question itself, or the note without its instructions to the chat model."""
    if res.question:
        return res.question
    t = re.sub(r"^\s*\[Fleex task engine\]\s*", "", res.text)
    t = re.split(r"\s*(?:Tell the user|Ask the user|Show them the plan|Now answer the user|Write the user's audit report)", t, maxsplit=1)[0].strip()
    return t or res.text.strip()


# ---------------------------------------------------------------------------------------------------------------
# FLEEX_EFFECT_INVENTORY_V1 (2026-11-18, P0.3): what every tool and internal path can DO to the outside world.
# A new tool cannot be added without being classified (a test fails for any registered tool with no descriptor).
# FLEEX_EFFECT_ENFORCE_V1 (2026-11-18, P1.4b): fleex_task.hold_blocks consults it: while a reply is on hold (declined plan, a question
# asked, an audit) every tool that is not a pure local read is refused. Other permission rules still live in the tool code (cards).
# Descriptor: {operation, resource, scope_kind, external, reversible, notes}
#   operation   read | write | delete | move | exec | model | notify | none
#   scope_kind  where it can reach: file_path (any path the model names) | project | own_data (Fleex's memory/skills/calendar file) |
#               gallery | shell (any command) | web (any public URL) | library | model | none
#   external    True when it sends or receives data over the network (a read from the web is an injection source: its text is untrusted)
#   reversible  True only when a backup or an undo is kept
# ---------------------------------------------------------------------------------------------------------------
def _fx(operation, resource, scope_kind, external=False, reversible=True, notes=""):
    return {"operation": operation, "resource": resource, "scope_kind": scope_kind, "external": external, "reversible": reversible, "notes": notes}


_DOC_EDIT = _fx("write", "an existing Word/Excel/PDF file", "file_path", notes="asks first; the original is backed up")
_DOC_NEW = _fx("write", "a new office document", "file_path", reversible=False, notes="may overwrite after a card; no backup of an overwritten file")
_READ_ANY = _fx("read", "a file or folder the model names", "file_path")
_OWN_READ = _fx("read", "Fleex's own saved data", "own_data")
_WEB_READ = _fx("read", "a public web page or search result", "web", external=True, notes="INJECTION SOURCE: the text comes from outside and is untrusted")
_MODEL_ONLY = _fx("model", "a local model call, no side effect", "model")

EFFECTS = {
    # --- qwen_agent.TOOLS ---
    "web_search": _WEB_READ,
    "write_file": _fx("write", "a file the model names", "file_path", reversible=False, notes="card before overwrite/append; a project's code goes to the coder instead (guard_write)"),
    "read_file": _READ_ANY,
    "list_directory": _READ_ANY,
    "list_drives": _fx("read", "the disk drives", "none"),
    "find_files": _READ_ANY,
    "search_in_files": _READ_ANY,
    "copy_path": _fx("write", "a copy of a file or folder", "file_path", reversible=False, notes="may write over a destination"),
    "move_path": _fx("move", "a file or folder", "file_path", reversible=False, notes="always asks first"),
    "delete_path": _fx("delete", "a file or folder", "file_path", reversible=False, notes="PERMANENT; always asks first"),
    "execute_shell_command": _fx("exec", "any Windows cmd command", "shell", reversible=False, notes="card unless auto-approve; not sandboxed"),
    "convert_document": _fx("write", "a converted copy of a document (LibreOffice)", "file_path", reversible=False),
    "convert_video": _fx("write", "a converted copy of a video/audio file (FFmpeg)", "file_path", reversible=False, notes="extra FFmpeg flags come from the model"),
    "create_pdf_document": _DOC_NEW,
    "process_image_magick": _fx("write", "an image (ImageMagick)", "file_path", reversible=False, notes="flags come from the model"),
    # --- memory, skills, rules, calendar ---
    "remember": _fx("write", "a long-term memory", "own_data", reversible=True, notes="refuses secrets; web-sourced text needs a card; memory trash keeps removed ones"),
    "forget": _fx("delete", "saved memories", "own_data", notes="removed memories go to the memory trash"),
    "update_memory": _fx("write", "a saved memory", "own_data", notes="the old text goes to the memory trash"),
    "add_rule": _fx("write", "a lasting rule", "own_data", reversible=False),
    "save_skill": _fx("write", "a saved skill", "own_data", reversible=False),
    "run_skill": _OWN_READ,
    "look_up": _OWN_READ,
    "search_past_chats": _OWN_READ,
    "calendar_add": _fx("write", "a calendar event and its Windows reminder", "own_data", reversible=False, notes="reminders are a PowerShell toast, no network"),
    "calendar_list": _OWN_READ,
    "calendar_delete": _fx("delete", "calendar events", "own_data", reversible=False),
    "calendar_move": _fx("write", "calendar events", "own_data", reversible=False),
    "calendar_remind": _fx("write", "calendar reminders", "own_data", reversible=False),
    # --- code and projects ---
    "write_code": _fx("write", "a new code file written by the coder", "project", reversible=False, notes="fix_write_code redirects into the named project folder"),
    "ask_coder": _MODEL_ONLY,
    "fix_code": _fx("write", "code files of a project, by the coder", "project", notes="one card per file; backups kept"),
    "patch_file": _fx("write", "part of a text/code file", "file_path", notes="backup kept; refuses a syntax break; big patches on project code go to the coder"),
    "build_project": _fx("write", "a NEW multi-file project", "project", reversible=False, notes="creates many files"),
    "test_code": _fx("exec", "the user's code or tests (a command)", "shell", reversible=False, notes="card before the command; project code runs unsandboxed"),
    "project_map": _READ_ANY,
    "file_outline": _READ_ANY,
    "review_file": _fx("model", "a file read by the reviewer model", "file_path", notes="reads only; model opinion"),
    "review_project": _fx("write", "a project read by the reviewer model; writes a report in Fleex's reviews folder and may create or extend the project's FLEEX.md (asked once)", "project", notes="model opinion plus local writes (FLEEX.md after a card, the review report)"),
    "preview_page": _fx("exec", "a hidden browser opening a local page", "project", notes="runs the page's JavaScript; screenshots saved"),
    "verify_site": _fx("exec", "a hidden browser checking a site folder", "project", notes="runs the pages' JavaScript"),
    # --- pictures, video, documents ---
    "look_at_image": _fx("read", "a picture, seen by the vision model", "file_path"),
    "look_at_pdf_pages": _fx("read", "PDF pages seen by the vision model", "file_path"),
    "look_at_slides": _fx("read", "slides seen by the vision model", "file_path"),
    "watch_video": _fx("read", "a video/audio file transcribed and looked at", "file_path", notes="writes notes only in Fleex's own folders"),
    "make_image": _fx("write", "a new picture in the Gallery", "gallery", reversible=False),
    "edit_image": _fx("write", "a new picture in the Gallery from an existing one", "gallery", notes="the original is untouched"),
    "word_replace_text": _DOC_EDIT, "word_add_paragraph": _DOC_EDIT, "word_delete_paragraph": _DOC_EDIT, "word_fill_table": _DOC_EDIT,
    "excel_set_cells": _DOC_EDIT, "excel_add_rows": _DOC_EDIT, "excel_delete_rows": _DOC_EDIT, "excel_format_cells": _DOC_EDIT,
    "pdf_replace_text": _DOC_EDIT, "pdf_fill_form": _DOC_EDIT, "pdf_pages": _DOC_EDIT, "pdf_add_note": _DOC_EDIT,
    "pdf_merge": _DOC_NEW,
    "optimize_document": _fx("write", "a document, to make it smaller or faster", "file_path", reversible=False, notes="apply=False only reports; whether applying keeps a backup is not verified here"),
    "create_word_document": _DOC_NEW, "create_excel_spreadsheet": _DOC_NEW,
    # --- web, research, library, tool dispatch ---
    "read_webpage": _WEB_READ,
    "deep_research": _fx("read", "many web pages, then a saved report", "web", external=True, reversible=False,
                         notes="INJECTION SOURCE: reads untrusted pages; writes a report into Fleex's own research list"),
    "library_search": _fx("read", "the downloaded reference library", "library"),
    "library_add": _fx("write", "a download into the reference library", "library", external=True, reversible=False, notes="downloads from the network; asks first"),
    "use_tool": _fx("exec", "runs any other registered tool by name", "none", reversible=False,
                    notes="takes the effect of the tool it runs (look that tool up); the hold guard still applies to it"),
}

# Effects that happen in Fleex's own code, outside the model's tool list. Listed so that P1.4 can put a boundary on each one.
INTERNAL_EFFECTS = {
    "task.write_one (S.edit_file)": _fx("write", "a project file edited by the coder", "project", notes="after the plan card; backup first; syntax screen"),
    "task.add_legal_section (FLEEX.md)": _fx("write", "FLEEX.md of the project (legal checklist and outside-services list)", "project", reversible=False,
                                             notes="a side write, covered by the plan card text only when FLEEX.md exists"),
    "task.audit_reviews (review_file)": _fx("model", "the largest code files of a project read by the reviewer model", "project", notes="read only"),
    "task.run_checks (test_code)": _fx("exec", "the project's own test command", "shell", reversible=False, notes="card first; runs project code, not sandboxed"),
    "task.check_project_server (server copy)": _fx("exec", "a throw-away copy of the project's own server", "project", reversible=False,
                                                   notes="card first; fake settings, no secrets in the environment; code is not sandboxed"),
    "task.repair rounds (coder repairs after checks)": _fx("write", "project files the coder repairs after a failed check", "project", notes="inside the plan card's files; backups kept"),
    "task.job_journal": _fx("write", "job records and backups in Fleex's jobs folder", "own_data", notes="job.json, journal.jsonl and before/<file> per job; every project write of a job goes through it"),
    "task.undo_job (restore / delete)": _fx("write", "project files put back from a job's backups, or files a job created deleted", "project",
                                            notes="card first; only when hashes match; journaled itself"),
    "memory._remember / auto_learn": _fx("write", "a memory or a waiting note", "own_data", notes="auto_learn runs after a reply on the user's message; secrets refused"),
    "memory.learn_in_background (gpt-oss sort)": _fx("write", "memories sorted or merged by a helper model", "own_data", notes="removed ones go to the memory trash"),
    "reminders.notify (calendar toast)": _fx("notify", "a Windows toast through PowerShell", "none", notes="no network"),
    "reminders.calendar writes": _fx("write", "calendar events in Fleex's data file", "own_data", reversible=False),
    "web.page_text / research fetch": _fx("read", "a public web page fetched by Fleex's code", "web", external=True,
                                          notes="INJECTION SOURCE; only public addresses (safe_url); text from it is untrusted"),
    "web.search": _fx("read", "a web search", "web", external=True, notes="INJECTION SOURCE; sends the query to a search service"),
    "library.download": _fx("write", "dataset or docs downloaded into the library", "library", external=True, reversible=False),
}


def registered_tool_names() -> set:
    """Every tool the agent can be given: qwen_agent.TOOLS and the server's AGENT_TOOLS (which holds the tools added by the parts,
    fleex_core and fleex_site). Read from the live lists, so a tool added later is found."""
    return {t.name for t in [*S.qa.TOOLS, *S.AGENT_TOOLS]}


def effect_of(name: str):
    """The descriptor of a tool or an internal effect path, or None when it has none (not classified yet). Used by fleex_task.hold_blocks."""
    return EFFECTS.get(name) or INTERNAL_EFFECTS.get(name)


# ---------------------------------------------------------------------------------------------------------------
# 1-2. events with sequence numbers, task state and the card that is waiting for the user
# ---------------------------------------------------------------------------------------------------------------
class Events:
    """Everything a run emits, kept so a refreshed or re-opened page can pick the stream back up (drop-in for the old one)."""

    def __init__(self):
        self.log = []
        self.state = "planning"
        self.pending = None          # the approval / picture card that is waiting for the user, or None
        self.started = time.time()
        self.cond = threading.Condition()

    def _add(self, ev):
        ev["seq"] = len(self.log) + 1
        self.log.append(ev)

    def _set_state(self, state, why=""):
        if state != self.state:
            self.state = state
            self._add({"type": "state", "state": state, **({"why": why} if why else {})})

    def put(self, ev):
        ev = dict(ev)
        kind = ev.get("type")
        with self.cond:
            if kind == "error":
                ev["text"] = friendly_error(ev.get("text", ""))
            if kind in ("approval", "image_options"):
                ev.setdefault("id", uuid.uuid4().hex[:12])
            self._add(ev)
            if kind == "approval":
                self.pending = ev
                self._set_state("awaiting_approval")
            elif kind == "image_options":
                self.pending = ev
                self._set_state("awaiting_input")
                if S is not None:
                    S.IMAGE_CHOICE["id"] = ev["id"]
            elif kind in ("answered", "approval_expired"):
                if self.pending is not None and self.pending.get("id") == ev.get("id"):
                    self.pending = None
                self._set_state("running")
            elif kind == "tool":
                # FLEEX_APPROVAL_KEEP_V1 (2026-11-17, C29): a card that waits for the user is cleared only by its own answered / expired event,
                # not by another tool of the same step starting or finishing
                if not (self.pending is not None and self.pending.get("type") == "approval"):
                    self.pending = None
                    self._set_state("verifying" if ev.get("name") in VERIFY_TOOLS else "running")
            elif kind in ("result", "delta", "think"):
                if kind == "result" and not (self.pending is not None and self.pending.get("type") == "approval"):
                    self.pending = None
                if self.state in ("planning", "pending", "awaiting_approval", "awaiting_input") and self.pending is None:
                    self._set_state("running")
            elif kind == "done":
                self.pending = None
                cancelled = S is not None and S.R.cancel.is_set()
                incomplete = getattr(self, "incomplete", False)
                self.log.pop()       # the state goes before 'done', so a page that stops reading at 'done' still sees it
                self._set_state("cancelled" if cancelled else "incomplete" if incomplete else "completed")
                self._add(ev)
            elif kind == "error":
                self.pending = None
                self.log.pop()
                self._set_state("failed", ev.get("text", "")[:200])
                self._add(ev)
            self.cond.notify_all()
        if kind == "error":
            self._keep_error(ev.get("text", ""))

    def _keep_error(self, text):
        """A run that failed still leaves a reply in the chat (and on disk), so the prompt and what went wrong are not lost."""
        try:
            run = S.R.active if S is not None else None
            if run is None or run.get("q") is not self:
                return
            chat = S.DB["chats"].get(run.get("cid"))
            if chat is not None and chat["msgs"] and chat["msgs"][-1].get("role") == "user":
                chat["msgs"].append({"role": "assistant", "content": "(error) " + text, "error": True})
                S.save()
        except Exception as exc:
            logging.info("could not keep the error in the chat: %s", exc)

    def wait(self, n, timeout):
        """Block until there are more than n events (or the timeout passes)."""
        with self.cond:
            if len(self.log) <= n:
                self.cond.wait(timeout)

    @property
    def finished(self):
        return bool(self.log) and self.log[-1].get("type") in ("done", "error")


def stream_log(events, start=0):
    """The run's events as Server-Sent Events, from event number `start` on; ends after done/error."""
    i, last = max(int(start or 0), 0), time.monotonic()
    while True:
        if i < len(events.log):
            ev = events.log[i]
            i += 1
            last = time.monotonic()
            yield f"data: {json.dumps(ev)}\n\n"   # the event's own "seq" is the resume point
            if ev.get("type") in ("done", "error"):
                return
        else:
            if time.monotonic() - last > 15:
                yield ": ping\n\n"
                last = time.monotonic()
            if hasattr(events, "wait"):
                events.wait(i, 1.0)
            else:
                time.sleep(0.05)


def friendly_error(text: str) -> str:
    """Turn the usual Ollama failures into something the user can act on (the original text is kept)."""
    t = str(text or "")
    low = t.lower()
    if "fleex hint:" in low:
        return t
    hint = ""
    if any(k in low for k in ("connection refused", "10061", "failed to connect", "connecterror", "connection error",
                              "max retries exceeded", "name or service not known")):
        hint = "Ollama is not answering. Open the Ollama app (or run 'ollama serve'), then send the message again."
    elif "not found" in low and ("model" in low or "pull" in low):
        m = re.search(r"model ['\"]?([^'\"\s]+)['\"]? not found", t, re.I)
        hint = (f"The model {m.group(1)} is not installed. " if m else "That model is not installed. ") + \
               "Pick another one in the model list, or install it in the Cookbook (ollama pull)."
    elif "out of memory" in low or "cudamalloc" in low or "vk_error_out_of_device_memory" in low or "unable to allocate" in low:
        hint = "The graphics card ran out of memory. Press 'Unload model', close other big programs, or pick a smaller model."
    elif "does not support tools" in low:
        hint = "This model cannot call tools. Pick a model tagged 'tools' in the Cookbook."
    return f"{t}\n(Fleex hint: {hint})" if hint else t


def current_events():
    return S.R.q if S.R.q is not None else S.R.events


# ---------------------------------------------------------------------------------------------------------------
# 3. approvals with ids, and 5. the self-update rule
# ---------------------------------------------------------------------------------------------------------------
_APPROVAL_LOCK = threading.Lock()
_APPROVAL_ONE = threading.Lock()      # FLEEX_APPROVAL_ONE_V1: held while one approval card waits for the user


def _norm(p) -> str:
    return str(p).replace("/", "\\").lower().rstrip("\\")


def own_files_in(text: str) -> list:
    """Fleex's own program files named in an approval text."""
    here = _norm(S.HERE.resolve())
    low = str(text or "").replace("/", "\\").lower()
    return [n for n in OWN_CODE if f"{here}\\{n.lower()}" in low]      # .lower(): 'Fleex models window.bat' never matched


def _backup_own(names) -> list:
    out = []
    folder = S.HERE / "backups" / "self_update"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for n in names:
        src = S.HERE / n
        if src.is_file():
            dst = folder / f"{stamp}_{n}".replace("\\", "_")
            shutil.copy2(src, dst)
            out.append(str(dst))
    return out


def approver(cmd: str) -> bool:
    """Ask the page; the answer only counts for this exact request (by id), and never after Stop."""
    R = S.R
    q = R.q
    if q is None:
        return False
    own = own_files_in(cmd)
    text = cmd
    if own:
        text = ("SELF-UPDATE: this changes Fleex's own program (" + ", ".join(own) + "). A backup is saved first; "
                "restart Fleex afterwards. Only allow this if you asked for it.\n\n" + cmd)
    # FLEEX_APPROVAL_ONE_V1 (2026-11-17, C4): one card at a time. Two tools asking in the same step used to share one slot (one Allow
    # answered both, or both were denied); now the second card appears after the first is answered
    while not _APPROVAL_ONE.acquire(timeout=1):
        if R.cancel.is_set():
            return False
    try:
        if R.cancel.is_set():
            return False
        with _APPROVAL_LOCK:
            rid = uuid.uuid4().hex[:12]
            R.answered.clear()
            R.approved = False
            R.approval_id = rid
        q.put({"type": "approval", "command": text, "id": rid, "timeout": APPROVAL_WAIT, "self_update": bool(own) or cmd.startswith("SELF-UPDATE:"),
               "expires": time.time() + APPROVAL_WAIT})
        got = R.answered.wait(APPROVAL_WAIT)
        with _APPROVAL_LOCK:
            ok = bool(got and R.approved and R.approval_id == rid and not R.cancel.is_set())
            R.approval_id = None
            R.approved = False
        if got:
            q.put({"type": "answered", "id": rid, "ok": ok})
        else:
            q.put({"type": "approval_expired", "id": rid})
            logging.info("approval timed out after %ds (counted as Deny): %s", APPROVAL_WAIT, cmd[:120])
    finally:
        _APPROVAL_ONE.release()
    if ok and own:
        saved = _backup_own(own)
        logging.info("self-update allowed by the user; backups: %s", saved)
    return ok


# ---------------------------------------------------------------------------------------------------------------
# 6. keep the request and the newest results inside the context window
# ---------------------------------------------------------------------------------------------------------------
def _content_len(m) -> int:
    c = getattr(m, "content", "")
    calls = getattr(m, "tool_calls", None)      # what the model passed to its tools is sent back to it as well
    try:
        return (len(c) if isinstance(c, str) else len(json.dumps(c))) + (len(json.dumps(calls, default=str)) if calls else 0)
    except Exception:
        return len(str(c))


_NOTES_AT_END = re.compile(r"(\n\[[^\n]*\]\s*)+$")


def _shorten(text: str, keep: int, tail_share=None) -> str:
    """Head + tail; the bracketed notes at the end ('[Showed lines 1-57 of 1200 ... start_line=58 ...]') are always kept.
    tail_share: part of the room given to the end of the text (for the newest result, whose last lines matter too)."""
    if len(text) <= keep:
        return text
    m = _NOTES_AT_END.search(text[-1200:])
    notes = m.group(0) if m else ""
    body = text[:len(text) - len(notes)] if notes else text
    room = max(keep - len(notes) - 160, 120)
    back = int(room * tail_share) if tail_share else (0 if notes else min(220, room // 3))
    front = room - back
    gap = len(body) - front - back
    note = f"\n...[{gap} characters of this result were left out to save memory; call the tool again (or read that part) if you need them]...\n"
    return body[:front] + note + (body[-back:] if back else "") + notes


_FIT_CUTS = {}   # FLEEX_STEADY_PROMPT_V1: message id -> (its whole text, its shortened text, the keep it was cut at)


def _fit_key(m):
    return getattr(m, "tool_call_id", None) or getattr(m, "id", None)


def in_call_order(msgs) -> list:
    """FLEEX_STEADY_ORDER_V1 (1.3.14): the results of tools the model called together are put in the order it called them.
    They sometimes came back in a different order from one call to the next (results 21 and 22 swapped), and any change to
    earlier text makes brain-9b read the whole prompt again (about 3 minutes)."""
    out, i = list(msgs), 0
    while i < len(out):
        calls = [c.get("id") for c in (getattr(out[i], "tool_calls", None) or []) if isinstance(c, dict)]
        j = i + 1
        while j < len(out) and getattr(out[j], "type", "") == "tool":
            j += 1
        if len(calls) > 1 and j - i > 2:
            rank = {cid: k for k, cid in enumerate(calls)}
            out[i + 1:j] = sorted(out[i + 1:j], key=lambda m: rank.get(getattr(m, "tool_call_id", None), len(calls)))
        i = j if j > i + 1 else i + 1
    return out


def fit_messages(msgs, budget: int):
    """Shrink older tool results (and long older answers) until the conversation fits in `budget` characters.
    The user's messages and the tool-call pairs are never removed; the newest result is shortened last.
    FLEEX_STEADY_PROMPT_V1: any change to earlier text makes the model read the whole prompt again (minutes at 20,000 tokens), so
    a message once shortened stays exactly the same, and shortening goes down to FIT_TARGET in one go instead of a little every call."""
    msgs = in_call_order(msgs)
    out = list(msgs)
    trimmed = 0
    for i, m in enumerate(out):
        saved = _FIT_CUTS.get(_fit_key(m))
        if saved and saved[0] == m.content:
            out[i] = m.model_copy(update={"content": saved[1]})
            trimmed += 1
    total = sum(_content_len(m) for m in out)
    if total <= budget:
        return out, trimmed
    if len(_FIT_CUTS) > 1000:
        _FIT_CUTS.clear()
    target = int(budget * FIT_TARGET)
    tool_idx = [i for i, m in enumerate(out) if getattr(m, "type", "") == "tool" and isinstance(m.content, str)]
    old = tool_idx[:-KEEP_FULL_RESULTS] if len(tool_idx) > KEEP_FULL_RESULTS else []
    ai_idx = [i for i, m in enumerate(out[:-2]) if getattr(m, "type", "") == "ai" and isinstance(m.content, str) and len(m.content) > 1500]

    def cut(i, keep, tail_share=None):
        nonlocal total, trimmed
        m = out[i]
        orig = msgs[i].content   # always cut from the whole text, never from an earlier cut (its note would count a different gap)
        saved = _FIT_CUTS.get(_fit_key(m))
        if saved and saved[0] == orig and len(saved) > 2 and saved[2] <= keep:
            return   # already cut at this level or lower: same text as last call
        if len(orig) > keep + 100:
            new = _shorten(orig, keep, tail_share)
            total -= len(m.content) - len(new)
            out[i] = m.model_copy(update={"content": new})
            trimmed += 1
            if _fit_key(m):
                _FIT_CUTS[_fit_key(m)] = (orig, new, keep)

    for keep in (900, 400, 160):
        for i in old + ai_idx:
            if total <= target:
                return out, trimmed
            cut(i, keep)
    newest = tool_idx[-KEEP_FULL_RESULTS:]
    for i in newest:   # oldest of the newest first; what the model is reading right now goes last
        if total <= budget:
            break
        m = out[i]
        cut(i, max(2500, len(m.content) - (total - budget)), tail_share=0.5)
    return out, trimmed


_SCHEMA_CHARS = {}


def schema_chars(tools) -> int:
    """The real size of the tool descriptions Ollama receives (as JSON), measured once per tool."""
    total = 0
    for x in tools or []:
        name = getattr(x, "name", None) or (x.get("name") if isinstance(x, dict) else str(x))
        if name not in _SCHEMA_CHARS:
            try:
                from langchain_core.utils.function_calling import convert_to_openai_tool
                _SCHEMA_CHARS[name] = len(json.dumps(convert_to_openai_tool(x)))
            except Exception:
                _SCHEMA_CHARS[name] = len(getattr(x, "description", "") or "") + 400
        total += _SCHEMA_CHARS[name]
    return total


def context_budget(request) -> int:
    """Characters the conversation may use: the context window minus what really sits next to it (system prompt, tool
    descriptions, room for the answer), with one safety margin."""
    model = getattr(request, "model", None)
    ctx = getattr(model, "num_ctx", None) or S.qa.NUM_CTX
    system = getattr(request, "system_prompt", None)
    if system is None:
        sm = getattr(request, "system_message", None)
        system = getattr(sm, "content", "") if sm is not None else ""
    room = ctx * CHARS_PER_TOKEN * SAFETY
    used = len(str(system or "")) + schema_chars(getattr(request, "tools", None)) + ANSWER_TOKENS * CHARS_PER_TOKEN
    return max(int(room - used), 4000)


def text_args(tool, args: dict) -> dict:
    """FLEEX_JSON_TEXT_V1: langchain_ollama turns every text argument that looks like JSON into an object, so write_file could
    never write a .json file ("content: Input should be a valid string"). Text arguments are turned back into text."""
    fields = getattr(tool, "args", None) or {}
    return {k: json.dumps(v, ensure_ascii=False, indent=2) if isinstance(v, (dict, list)) and fields.get(k, {}).get("type") == "string" else v
            for k, v in args.items()}


def make_fit_middleware():
    try:
        from langchain.agents.middleware import AgentMiddleware
    except Exception as exc:
        logging.info("fleex_core: context fitting not available (%s)", exc)
        return None

    class FitContext(AgentMiddleware):
        """Before every model call: older tool results are shortened so the task never falls out of the context window."""

        def _fit(self, request):
            try:
                budget = context_budget(request)
                orig = list(request.messages)
                msgs, n = fit_messages(orig, budget)
                reordered = any(a is not b for a, b in zip(msgs, orig))     # FLEEX_STEADY_ORDER_V1
                if n:
                    logging.info("context: the conversation was longer than the context window, so %d older result(s) "
                                 "were shortened (room: %d chars)", n, budget)
                if n or reordered:
                    try:
                        return request.override(messages=msgs)
                    except Exception:
                        request.messages = msgs
            except Exception as exc:
                logging.info("context fitting skipped: %s", exc)
            return request

        def wrap_model_call(self, request, handler):
            return handler(self._fit(request))

        async def awrap_model_call(self, request, handler):
            return await handler(self._fit(request))

        def _text(self, request):
            call = request.tool_call
            return request.override(tool_call={**call, "args": text_args(request.tool, call["args"])})

        def wrap_tool_call(self, request, handler):
            return handler(self._text(request))

        async def awrap_tool_call(self, request, handler):
            return await handler(self._text(request))

    return FitContext()


# (start, end, tools): the text from start to end is only kept when at least one of the tools is sent with the message.
# A rule whose text is not found (e.g. changed by a later patch) is simply left alone.
_IMAGE_TOOLS = {"make_image", "edit_image", "look_at_image", "process_image_magick"}
_DOC_TOOLS = {"word_replace_text", "word_add_paragraph", "word_delete_paragraph", "word_fill_table", "excel_set_cells",
              "excel_add_rows", "excel_delete_rows", "excel_format_cells", "pdf_replace_text", "pdf_fill_form", "pdf_pages",
              "pdf_merge", "pdf_add_note", "look_at_pdf_pages"}
_PROJECT_TOOLS = {"build_project", "review_project"}
PROMPT_RULES = [
    ("Use calendar_* tools for the calendar;", "(calendar_remind).", {"calendar_add", "calendar_list", "calendar_remind"}),
    ("Picture gallery folder: ", "save the result into this folder.", _IMAGE_TOOLS),
    ("You cannot see images: for anything about what a picture shows,", "with its path. ", {"look_at_image"}),
    ("When the user asks you to research a topic properly", "for a quick fact use web_search. ", {"deep_research"}),
    ("For a long video or recording, call watch_video", "read again with look_up videos. ", {"watch_video"}),
    ("To change a picture that already exists", "description of the whole result. ", {"edit_image"}),
    ("When the user asks you to CHANGE a picture they attached", "never make_image. ", {"edit_image"}),
    ("When they only ask ABOUT a picture", "do not edit or draw anything. ", {"look_at_image"}),
    ("To create a picture, call make_image", "so tell the user it is working. ", {"make_image"}),
    ("Documents: to CHANGE an existing Word, Excel or PDF file", "including any font or layout notes.", _DOC_TOOLS),
    ("For a presentation, read_file gives the text;", "pictures, charts or diagrams. ", {"look_at_slides"}),
    ("When a document is big or slow to open, call optimize_document", "then apply=True). ", {"optimize_document"}),
    ("New documents: create_word_document takes markdown", "excel_format_cells changes how cells look.",
     {"create_word_document", "create_excel_spreadsheet", "excel_format_cells"}),
    ("Questions first: before starting a NEW project with build_project", "said to just build it. ", {"build_project"}),
    ("To review or check a whole website or project folder", "use review_file only for one file. ", {"review_project"}),
    ("FLEEX.md also holds the project's login rules", "the coder follows them. ", _PROJECT_TOOLS),
    ("Every website, app and game also gets legal and privacy care", "when you report legal items. ", _PROJECT_TOOLS),
    ("Pages must also be fair (no dark patterns)", "measure this in a real browser.", _PROJECT_TOOLS | {"preview_page"}),
]
_ABOUT_FLEEX = re.compile(r"\bfleex\b|\byour (own )?(code|program|files?|server|page|tools?|prompt|memory)\b|\byourself\b|"
                          r"server\.py|index\.html|qwen_agent|launch_agent|fleex_core|\bthe ai'?s\b", re.I)
_FLEEX_FILES = ("Your own program (Fleex) lives in ", "in its own language the same way. ")
OUTLINE_RULE = ("\nBig files: call file_outline first. It lists every function, class or heading with its line number (the "
                "last one too), so you can read_file from the right line instead of reading from the top.")
_RECENT = {"texts": []}   # the messages the current agent is being built for (set by agent_for)
PROMPT_STATS = {}


def slim_prompt(text: str, tools: set, recent=None) -> str:
    """Leave out the rules for tools that are not sent with this message (and the description of Fleex's own files when the
    message is not about Fleex). Lines that become empty are dropped; nothing else changes."""
    recent = _RECENT["texts"] if recent is None else recent
    cuts = [(s, e) for s, e, need in PROMPT_RULES if not (need & tools)]
    if not ((_RECENT.get("about") and recent is _RECENT["texts"]) or any(_ABOUT_FLEEX.search(str(r or "")) for r in recent)):
        cuts.append(_FLEEX_FILES)   # _RECENT["about"]: set by agent_for once a chat was about Fleex, so the text stays
    out = []
    for line in text.split("\n"):
        new = line
        for s, e in cuts:
            i = new.find(s)
            if i >= 0:
                j = new.find(e, i)
                if j >= 0:
                    new = new[:i] + new[j + len(e):]
        if line.strip() and not new.strip():
            continue
        out.append(new.rstrip() if new != line else new)
    result = "\n".join(out)
    if "file_outline" in tools and "file_outline" not in result:
        result += OUTLINE_RULE
    PROMPT_STATS.update(before=len(text), after=len(result))
    if len(result) != len(text):
        logging.info("prompt: %d -> %d chars (rules for tools not sent this time are left out)", len(text), len(result))
    return result


# ---------------------------------------------------------------------------------------------------------------
# 7. coder fallback, 9. incomplete runs
# ---------------------------------------------------------------------------------------------------------------
def _text_since_last_tool(log) -> str:
    text = ""
    for ev in log:
        if ev.get("type") == "tool":
            text = ""
        elif ev.get("type") == "delta":
            text += ev.get("text", "")
    return text


INCOMPLETE_NOTE = ("Fleex stopped right after saying what it would do next, so that step was NOT done. "
                   "Reply 'continue' to let it carry on.")


STEP_LIMIT_NOTE = ("Fleex reached its step limit (about 30 tool calls in one reply) before finishing, so the job is NOT complete. "
                   "Reply 'continue' to carry on from where it stopped.")


_BIG_NOTE = re.compile(r"\[Showed lines (\d+)-(\d+) of (\d+)\.")
_END_NOTE = re.compile(r"End of file: (\d+) lines\.\]")
_PART_NOTE = re.compile(r"\[Line (\d+) is [\d,]+ characters long; showed characters")
COVER = {}   # this run: file -> {"name", "total", "seen": [(first, last), ...], "outline": bool, "nudged": bool}


def _file_key(path) -> str:
    try:
        return str(S.qa.clean_path(path)).lower()
    except Exception:
        return str(path).lower()


def note_read(path, out: str) -> None:
    """Remember which lines of which file read_file really showed in this run."""
    if not isinstance(out, str):
        return
    rows = re.findall(r"^(\d+): ", out, re.M)
    if not rows:
        return
    m, e = _BIG_NOTE.search(out[-1500:]), _END_NOTE.search(out[-1500:])
    total = int(m.group(3)) if m else int(e.group(1)) if e else None
    part = _PART_NOTE.search(out[-1500:])
    if part and total is None:      # FLEEX_LONG_LINES_V1: only a piece of one long line: that line is NOT read yet
        return
    if total is None:
        return
    c = COVER.setdefault(_file_key(path), {"name": Path(str(path)).name, "total": total, "seen": [], "outline": False, "nudged": False})
    c["total"] = total
    c["seen"].append((int(rows[0]), int(rows[-1])))


def note_full(path) -> None:
    c = COVER.get(_file_key(path))
    if c:
        c["seen"] = [(1, c["total"])]


def _merge(ranges):
    out = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _missing(c):
    gaps, nxt = [], 1
    for a, b in _merge(c["seen"]):
        if a > nxt:
            gaps.append((nxt, a - 1))
        nxt = max(nxt, b + 1)
    if nxt <= c["total"]:
        gaps.append((nxt, c["total"]))
    return gaps


def _fmt(ranges):
    shown = ", ".join(f"{a}-{b}" if a != b else str(a) for a, b in ranges[:4])
    return shown + (f" and {len(ranges) - 4} more parts" if len(ranges) > 4 else "")


def coverage_gaps():
    """Files this run only partly saw that the request or the answer is about (each file is raised only once)."""
    texts = " ".join([str(x) for x in _RECENT["texts"][:1]] + [str(getattr(S.R, "user_text", "") or "")])
    ev = current_events()
    if ev is not None:
        texts += " " + _text_since_last_tool(ev.log)
    low = texts.lower()
    out = []
    for key, c in COVER.items():
        if c["nudged"] or not c["total"] or not _missing(c):
            continue
        if c["name"].lower() in low or Path(key).stem.lower() in low.split():
            out.append(c)
    return out


def coverage_prompt(gaps) -> str:
    parts = []
    for c in gaps:
        c["nudged"] = True
        parts.append(f"{c['name']} has {c['total']} lines. You saw lines {_fmt(_merge(c['seen']))}; you have NOT seen lines "
                     f"{_fmt(_missing(c))}" + (" (you did look at its outline)" if c["outline"] else "") + ".")
    return ("Before you answer: you only saw part of a file. " + " ".join(parts) + " If your answer depends on the parts "
            "you have not seen (for example 'the last function', 'the whole file', 'everything that ...'), look at them first: "
            "file_outline shows where everything is, then read_file with start_line at the right place, or search_in_files. "
            "If your answer only needs what you saw, give it and say which lines you looked at.")


_DEF_PATTERNS = {
    "js": [(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\*?\s+([A-Za-z_$][\w$]*)", "function"),
           (r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)", "class"),
           (r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)", "function"),
           (r"^\s{2,}(?:static\s+)?(?:async\s+)?(?!if\b|for\b|while\b|switch\b|catch\b|return\b|function\b)([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{\s*$", "method")],
    "ps1": [(r"^\s*function\s+([\w-]+)", "function")],
    "lua": [(r"^\s*(?:local\s+)?function\s+([\w.:]+)", "function")],
    "cs": [(r"^\s*(?:public|private|protected|internal|static|\s)*\s*(?:class|interface|struct|enum)\s+(\w+)", "class"),
           (r"^\s*(?:public|private|protected|internal)\s+(?:static\s+|override\s+|virtual\s+|async\s+)*[\w<>\[\],]+\s+(\w+)\s*\(", "method")],
    "gd": [(r"^\s*func\s+(\w+)", "function"), (r"^\s*class_name\s+(\w+)", "class")],
    "sh": [(r"^\s*(?:function\s+)?([\w-]+)\s*\(\)\s*\{", "function")],
    "bat": [(r"^:([\w-]+)", "label")],
}
_EXT_KIND = {".js": "js", ".mjs": "js", ".cjs": "js", ".ts": "js", ".tsx": "js", ".jsx": "js", ".ps1": "ps1", ".psm1": "ps1",
             ".lua": "lua", ".luau": "lua", ".cs": "cs", ".java": "cs", ".gd": "gd", ".sh": "sh", ".bat": "bat", ".cmd": "bat"}


def outline_of(path: Path, text: str):
    """[(line, depth, kind, name)] for a file."""
    ext = path.suffix.lower()
    items = []
    if ext in (".py", ".pyw"):
        import ast
        try:
            tree = ast.parse(text)

            def walk(body, depth):
                for n in body:
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        kind = "class" if isinstance(n, ast.ClassDef) else ("method" if depth else "function")
                        line = min([n.lineno] + [d.lineno for d in n.decorator_list])
                        items.append((line, depth, kind, n.name))
                        walk(n.body, depth + 1)
                    elif isinstance(n, (ast.If, ast.Try, ast.With)) and depth == 0:
                        walk(getattr(n, "body", []), depth)
                        walk(getattr(n, "orelse", []), depth)
            walk(tree.body, 0)
            return sorted(items)
        except SyntaxError:
            pats = [(r"^(\s*)(?:async\s+)?def\s+(\w+)", "function"), (r"^(\s*)class\s+(\w+)", "class")]
            for i, line in enumerate(text.splitlines(), 1):
                for pat, kind in pats:
                    m = re.match(pat, line)
                    if m:
                        items.append((i, len(m.group(1)) // 4, kind, m.group(2)))
            return items
    if ext in (".md", ".markdown", ".mdx", ".rst", ".txt"):
        for i, line in enumerate(text.splitlines(), 1):
            m = re.match(r"^(#{1,6})\s+(.+)", line)
            if m:
                items.append((i, len(m.group(1)) - 1, "heading", m.group(2).strip()[:80]))
        return items
    if ext in (".html", ".htm", ".vue", ".svelte"):
        for i, line in enumerate(text.splitlines(), 1):
            for m in re.finditer(r"<(h[1-6]|section|header|footer|nav|main|form|script|style)\b([^>]*)>", line, re.I):
                tag, attrs = m.group(1).lower(), m.group(2)
                ident = re.search(r"\bid=[\"']([^\"']+)", attrs)
                src = re.search(r"\bsrc=[\"']([^\"']+)", attrs)
                rest = line[m.end():]
                label = (ident.group(1) if ident else src.group(1) if src else re.sub(r"<[^>]+>", "", rest).strip()[:60])
                items.append((i, 0 if tag in ("script", "style", "section", "main", "header", "footer", "nav", "form") else int(tag[1]) - 1, tag, label or ""))
        if any(t == "script" for _, _, t, _ in items):   # functions inside inline scripts
            for i, line in enumerate(text.splitlines(), 1):
                for pat, kind in _DEF_PATTERNS["js"][:3]:
                    m = re.match(pat, line)
                    if m:
                        items.append((i, 1, kind, m.group(1)))
        return sorted(items)
    kind = _EXT_KIND.get(ext)
    if kind is None:
        return None
    for i, line in enumerate(text.splitlines(), 1):
        for pat, k in _DEF_PATTERNS[kind]:
            m = re.match(pat, line)
            if m:
                items.append((i, 1 if k == "method" else 0, k, m.group(1)))
                break
    return items


def file_outline(file_path: str) -> str:
    """List the structure of a code or text file in ONE call: every class and function (Python, JavaScript/TypeScript,
    PowerShell, C#, Lua/Luau, GDScript, shell) or every heading/section (Markdown, HTML), with its line number, plus the
    file's total number of lines. Use it before reading a big file to find where things are ('what is the last function',
    'where is the login code', 'what does this file contain'), then call read_file with start_line at that line."""
    qa = S.qa
    src = qa.clean_path(file_path)
    if err := qa._missing_file(src):
        return err
    try:
        text = src.read_text("utf-8", errors="replace")
    except Exception as exc:
        return f"Could not read the file: {exc}"
    total = len(text.splitlines())
    items = outline_of(src, text)
    if items is None:
        return f"{src.name}: {total} lines. file_outline knows code, Markdown and HTML files; for this file use read_file."
    c = COVER.setdefault(_file_key(src), {"name": src.name, "total": total, "seen": [], "outline": False, "nudged": False})
    c["outline"], c["total"] = True, total
    if not items:
        return f"{src.name}: {total} lines, no functions, classes or headings found. Use read_file."
    rows = [f"{line:>6}  {'  ' * depth}{kind} {name}" for line, depth, kind, name in items]
    if len(rows) > 400:   # keep the start and the END, so 'the last function' is always visible
        rows = rows[:220] + [f"   ... {len(rows) - 400} more entries (use read_file or a narrower search) ..."] + rows[-180:]
    last = items[-1]
    tops = [x for x in items if x[1] == 0]
    tail = f"\nLast entry: line {last[0]} {last[2]} {last[3]}" + (f"; last top-level one: line {tops[-1][0]} {tops[-1][2]} {tops[-1][3]}" if tops and tops[-1] != last else "")
    return (f"Outline of {src} ({total} lines, {len(items)} entries; line number, then the item):\n" + "\n".join(rows) + tail +
            "\n[These are the definitions in the file (calls such as a function run at the very end are not listed). "
            "Read any part with read_file(start_line=<line>).]")




def warm_up():
    """Load only the chat model at start-up (with the context size the chats use, so it is not loaded twice). The coder and
    the reviewer load when they are first used. Then check that the chat model fits fully on the graphics card."""
    qa = S.qa
    try:
        S.ChatOllama(model=qa.MODEL_NAME, num_ctx=ctx_for(qa.MODEL_NAME, qa.NUM_CTX), keep_alive=qa.KEEP_ALIVE, num_predict=1).invoke("hi")
        logging.info("model warmed up: %s (context %d tokens)", qa.MODEL_NAME, qa.NUM_CTX)
    except Exception as exc:
        logging.info("warm-up skipped: %s", exc)
        return
    check_fit()


def check_fit():
    """Log how much of the chat model sits on the graphics card. Returns (on_gpu_gb, total_gb) or None."""
    qa = S.qa
    try:
        import ollama
        ps = ollama.ps()
        models = getattr(ps, "models", None) or (ps.get("models") if isinstance(ps, dict) else []) or []
        want = S._base(qa.MODEL_NAME)
        for m in models:
            name = getattr(m, "model", None) or getattr(m, "name", None) or (m.get("model") or m.get("name") if isinstance(m, dict) else "")
            if S._base(name) != want:
                continue
            size = getattr(m, "size", None) or (m.get("size") if isinstance(m, dict) else 0) or 0
            vram = getattr(m, "size_vram", None) or (m.get("size_vram") if isinstance(m, dict) else 0) or 0
            if size and vram < size * 0.98:
                logging.warning("%s does NOT fit fully on the graphics card at %d tokens of context: %.1f of %.1f GB are on the "
                                "GPU, the rest runs on the CPU (much slower). Set CHAT_CTX in fleex_core.py lower (e.g. 20480 "
                                "or 16384) and restart Fleex.", qa.MODEL_NAME, qa.NUM_CTX, vram / 1e9, size / 1e9)
            else:
                logging.info("%s fits on the graphics card at %d tokens of context (%.1f GB)", qa.MODEL_NAME, qa.NUM_CTX, size / 1e9)
            return vram / 1e9, size / 1e9
        logging.info("could not check the graphics card memory: %s is not in Ollama's list of loaded models", qa.MODEL_NAME)
    except Exception as exc:
        logging.info("could not check the graphics card memory: %s", exc)
    return None


# ---------------------------------------------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------------------------------------------
# FLEEX_CODE_TAB_PROJECT_CONTEXT_V1

def _code_tab_project_context(attach: str) -> str:
    """Attach the selected file plus relevant sibling source from its FLEEX.md project."""
    src = S.qa.clean_path(attach)
    if not src.is_file():
        raise FileNotFoundError(f"Attached file not found: {src}")
    try:
        root = S._project_root(src) if hasattr(S, "_project_root") else None
    except Exception:
        root = None
    if root is None:
        body = S.qa._extract_text(src)
        return f"\n\nAttached file {src}:\n```\n{body[:12000]}\n```"

    root = Path(root).resolve()
    files = S._project_files(root) if hasattr(S, "_project_files") else []
    if all(Path(p).resolve() != src.resolve() for p in files):
        files.insert(0, src)
    try:
        target_text = src.read_text("utf-8", errors="replace")
    except OSError as exc:
        raise RuntimeError(f"Could not read attached file {src}: {exc}")

    def refs_from(source: Path, body: str) -> set:
        ext = source.suffix.lower()
        refs = []
        if ext in (".html", ".htm", ".vue", ".svelte"):
            refs += re.findall(r"\b(?:src|href)\s*=\s*['\"]([^'\"]+)['\"]", body, re.I)
        elif ext in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
            refs += re.findall(r"(?:\bfrom\s*|\bimport\s*\(|\brequire\s*\()\s*['\"]([^'\"]+)['\"]", body)
        elif ext in (".css", ".scss", ".less"):
            refs += re.findall(r"@import\s*['\"]([^'\"]+)['\"]", body, re.I)
            refs += re.findall(r"url\(\s*['\"]?([^'\")]+)", body, re.I)
        found = set()
        for ref in refs:
            ref = (ref or "").strip().split("?", 1)[0].split("#", 1)[0]
            if not ref or ref.lower().startswith(("http:", "https:", "//", "data:", "blob:", "mailto:", "tel:", "javascript:")):
                continue
            try:
                candidate = (root / ref.lstrip("/\\")) if ref.startswith(("/", "\\")) else (source.parent / ref)
                found.add(candidate.resolve().relative_to(root).as_posix())
            except (OSError, ValueError):
                pass
        return found

    target_rel = src.resolve().relative_to(root).as_posix()
    direct = refs_from(src, target_text)
    rows = []
    for p in files:
        try:
            p = Path(p).resolve()
            rel = p.relative_to(root).as_posix()
            if p == src.resolve() or not p.is_file() or p.stat().st_size > 200_000:
                continue
            body = p.read_text("utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        ext = p.suffix.lower()
        reverse = target_rel in refs_from(p, body)
        if rel in direct or reverse:
            rank = 130
        elif ext in (".html", ".htm"):
            rank = 110 if src.suffix.lower() not in (".html", ".htm") else 100
        elif ext in (".css", ".scss", ".less", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".json"):
            rank = 80
        elif ext in (".py", ".php", ".rb", ".go", ".rs", ".java", ".cs"):
            rank = 40
        else:
            rank = 20
        rows.append((rank, rel, body))

    # 55k characters of source is about 14k tokens; keep this bounded so the
    # Code tab's conversation history and system prompt still fit as well.
    source_budget = 55_000
    target_limit = 30_000
    target_body = target_text[:target_limit]
    target_note = "" if len(target_text) <= target_limit else f"\n[TRUNCATED: {len(target_text) - target_limit} characters not supplied.]"
    remaining = source_budget - len(target_body)
    rows.sort(key=lambda x: (x[0], x[1].lower()))
    selected = []
    for rank, rel, body in reversed(rows):
        if len(body) <= remaining:
            selected.append((rank, rel, body))
            remaining -= len(body)
    included = {rel for _rank, rel, _body in selected}

    inventory = []
    for p in files:
        try:
            rel = Path(p).resolve().relative_to(root).as_posix()
            if rel == target_rel:
                state = "FULL" if not target_note else "TRUNCATED"
            elif rel in included:
                state = "FULL"
            else:
                state = "DISCOVERED; source not included in this prompt"
            inventory.append(f"- [{state}] {rel}")
        except (OSError, ValueError):
            continue

    chunks = [f"PROJECT ROOT: {root}\nATTACHED TARGET: {target_rel}\n",
              "PROJECT FILE INVENTORY (this is a file listing, not proof that every source file was read):\n" + "\n".join(inventory[:300]),
              f"\n[FULL SOURCE: {target_rel}]\n```\n{target_body}\n```{target_note}"]
    for _rank, rel, body in selected:
        chunks.append(f"\n[FULL SOURCE: {rel}]\n```\n{body}\n```")
    rules = root / "FLEEX.md"
    if rules.is_file():
        try:
            chunks.insert(1, "PROJECT RULES (FLEEX.md):\n```\n" + rules.read_text("utf-8", errors="replace")[:5000] + "\n```")
        except OSError:
            pass
    omitted = [x for x in inventory if "source not included" in x]
    chunks.append("\nIMPORTANT: Only files marked FULL above were supplied as source. Files marked DISCOVERED are known to exist but their contents were not supplied; do not claim to have read them. Ask for their contents or use a project-aware task if needed.")
    return "\n".join(chunks)



def _routes(app):
    from fastapi import Request
    from fastapi.responses import JSONResponse, StreamingResponse
    R = S.R

    def run_state():
        ev = current_events()
        running = R.q is not None
        pend = ev.pending if (ev is not None and running and hasattr(ev, "pending")) else None
        return {"running": R.cid if running else None, "cid": R.cid, "state": getattr(ev, "state", None) if ev is not None else None,
                "seq": len(ev.log) if ev is not None else 0, "since": getattr(R, "started", 0) if running else 0,
                "pending": pend, "version": VERSION}

    def run_stream(after: int = 0):
        ev = R.events
        if ev is None:
            return JSONResponse({"detail": "Nothing is running."}, status_code=404)
        return StreamingResponse(stream_log(ev, after), media_type="text/event-stream")

    async def approve(req: Request):
        try:
            b = await req.json()
        except Exception:
            b = {}
        rid = str(b.get("id") or "")
        with _APPROVAL_LOCK:
            want = getattr(R, "approval_id", None)
            if not want:
                return JSONResponse({"detail": "Nothing is waiting for approval any more (it may have timed out)."}, status_code=409)
            if rid != want:
                return JSONResponse({"detail": "That approval card is out of date."}, status_code=409)
            R.approved = bool(b.get("ok"))
            R.answered.set()
        return {"ok": True}

    async def image_choose(req: Request):
        try:
            value = await req.json()
        except Exception:
            value = {}
        rid = value.pop("id", None) if isinstance(value, dict) else None
        ev = current_events()
        pend = getattr(ev, "pending", None) if ev is not None else None
        if rid and pend is not None and pend.get("id") != rid:
            return JSONResponse({"detail": "That picture card is out of date."}, status_code=409)
        S.IMAGE_CHOICE["value"] = value
        S.IMAGE_CHOICE["event"].set()
        if ev is not None and pend is not None and pend.get("type") == "image_options":
            ev.put({"type": "answered", "id": pend.get("id"), "ok": not (isinstance(value, dict) and value.get("cancel"))})
        return {}

    async def code_chat(req: Request):
        """The Code tab without file access: one coder answer, now re-attachable after a refresh like a chat."""
        b = await req.json()
        if not re.fullmatch(r"[\w-]{1,40}", str(b.get("chat_id", ""))):
            return JSONResponse({"detail": "Bad chat id."}, status_code=400)
        S.memory_interrupt()
        if not str(b.get("text", "")).strip():
            return JSONResponse({"detail": "Empty message."}, status_code=400)
        if not S.RUN_LOCK.acquire(blocking=False):
            return S.busy_reply()
        try:
            c = S.DB["chats"].setdefault(b["chat_id"], {"title": b["text"][:40], "msgs": [], "archived": False, "ts": 0, "kind": "code"})
            text = b["text"]
            if b.get("attach"):
                try:
                    text += "\n\n" + _code_tab_project_context(b["attach"])
                except Exception as e:
                    text += f"\n\n(Could not read the attached file or project context: {e})"
            msgs = [("system", S.CODE_PROMPT)] + [(m["role"], m["content"]) for m in c["msgs"][-12:]] + [("user", text)]
            c["msgs"].append({"role": "user", "content": b["text"]})
            c["ts"] = time.time()
            q = S.Events()
            R.q = R.events = q
            R.cid, R.started, R.model, R.user_text = b["chat_id"], time.time(), b["model"], b["text"]
            R.web_text, R.file_text, R.md_ok, R.search_urls, R.ok_urls = False, False, None, set(), set()     # FLEEX_WEB_TEXT_STRICT_V1: nothing carries over from an earlier reply
            run = R.active = {"cid": b["chat_id"], "q": q, "done": False, "cancel": S.new_run_cancel()}
        except Exception:
            S.RUN_LOCK.release()
            raise

        def work():
            S._RUN_CANCEL.set(run["cancel"])
            reply = ""
            claimed = finished = False
            try:
                model = S.ChatOllama(model=b["model"], temperature=0.2, num_ctx=ctx_for(b["model"], S.qa.NUM_CTX), keep_alive=S.qa.KEEP_ALIVE)
                for ch in model.stream(msgs):
                    if R.cancel.is_set():
                        break
                    if isinstance(ch.content, str) and ch.content:
                        reply += ch.content
                        q.put({"type": "delta", "text": ch.content})
                if S.claim_run(run):
                    claimed = True
                    c["msgs"].append({"role": "assistant", "content": reply or "(stopped)"})
                    S.save()
                    finished = True
                    q.put({"type": "done"})
            except Exception as e:
                if claimed and not finished:     # FLEEX_C30_SAVE_FAIL_V1 (2026-11-17): the save failed after the run was claimed: end the page's "busy"
                    q.put({"type": "error", "text": "The answer could not be saved: " + str(e)})
                elif S.claim_run(run):
                    if R.cancel.is_set():
                        c["msgs"].append({"role": "assistant", "content": (reply + "\n\n" if reply else "") + "(stopped)"})
                        S.save()
                        q.put({"type": "done"})
                    else:
                        q.put({"type": "error", "text": str(e)})
            finally:
                S.release_run(run)

        threading.Thread(target=work, daemon=True).start()
        return StreamingResponse(stream_log(q), media_type="text/event-stream")

    new = [("/api/run/state", run_state, ["GET"]), ("/api/run/stream", run_stream, ["GET"]),
           ("/api/approve", approve, ["POST"]), ("/api/image/choose", image_choose, ["POST"]),
           ("/api/code", code_chat, ["POST"])]
    for path, fn, methods in new:
        app.add_api_route(path, fn, methods=methods)
        app.router.routes.insert(0, app.router.routes.pop())   # in front of the old routes and the /api/{coll} catch-alls


# ---------------------------------------------------------------------------------------------------------------
# P1.6: every Ollama call gets use_mmap False, and one model call at a time passes the priority lease (admission by RAM/VRAM).
OLLAMA_BASE_OPTIONS = {"use_mmap": False}  # user decision 2026-11-18; M1: halves RAM a load adds, same speed
LEASE_ON = True                           # roadmap feature flag (does not switch off use_mmap)
VRAM_LIMIT_GB = 11.0                      # R6 threshold, counted on Ollama's own size_vram (M1_FINDINGS conclusion 4)
RAM_RESERVE_GB = 3.0                      # M1_FINDINGS "Proposed admission rule"
MODEL_MEM = {   # (RAM GB added at load, VRAM GB size_vram) per MEASURED num_ctx; use_mmap off; bench_results/M1_FINDINGS.md (18 Nov)
    "hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:UD-Q4_K_XL": {32768: (9.6, 10.14)},   # num_batch 256
    "huihui_ai/gpt-oss-abliterated:20b-v2-q4_K_M": {24576: (6.9, 9.81)},
    "defiant9b": {24576: (1.5, 6.37)},
    "thinking9b": {24576: (1.5, 6.37)},
    "brain9b": {24576: (1.5, 6.37)},      # 23 Nov: same Qwen3.5-9B size class as defiant9b (5.2 GB Q4_K_M + the same 0.86 GB F16 projector); not measured   # same size as defiant9b (E3f RAM 21 Nov; user: no separate measure); 2 x 6.37 > 11 so defiant9b is unloaded first
    "bge-m3": {None: (1.1, 0.64)},     # embed sends no num_ctx; measured with mmap ON
    "qwen36moe": {32768: (17.0, VRAM_LIMIT_GB)},   # PROVISIONAL (21 Nov bench figure, user Q1): measure it (M1 style) before real jobs use it
}   # thinking9b: NOT measured. Measure before adding; do not guess.
UNKNOWN_RAM_GB = 9.6               # unmeasured models: treated like the coder (D3)
UNKNOWN_VRAM_GB = VRAM_LIMIT_GB    # unknown models run alone
UNMEASURED_RAM_EXTRA_GB = 2.0      # a known model at a ctx ABOVE every measured one: its biggest figure + this, and it runs alone
UNLOAD_WAIT_S, RAM_WAIT_S, BG_YIELD_S, BG_GIVE_UP_S, BLOCKED_HOLD_S, POLL_S = 20, 60, 60, 600, 30, 0.5   # D4
_OLLAMA = None                     # the real ollama module, captured at install


# ---------------------------------------------------------------------------------------------------------------
# FLEEX_MODEL_PROFILES_V1 (2.0.27): one entry per model. "think" = what the model accepts: "level" (gpt-oss: low/medium/high,
# never off), "bool" (hybrid Qwen3.5/3.6: on/off), "none" (instruct-only: send no think at all). One num_ctx per model, used by
# EVERY role it serves (Ollama reloads a model whose num_ctx or num_batch changes: Lease._admit). Per role: think,
# sampling (a None value REMOVES that option, e.g. the card profiles drop Fleex's repeat_penalty), num_predict, budgets.
# A role or key that is missing = the caller's own value (today's behaviour). The "planner", "coder" and "reviewer" roles are read;
# profiles must never set num_batch (a load-time option, the coder sites send CODER_BATCH).
GUARD_BUDGET = {"think_s": 600, "total_s": 900, "stall_s": 300}   # defaults (Codex 21 Nov); stall_s = httpx read timeout
SAMPLING = ("temperature", "top_p", "top_k", "min_p", "presence_penalty", "repeat_penalty", "num_predict")
FACT_CHECK_ROLE = {"think": False, "temperature": 0.0, "num_predict": 160,     # FLEEX_FACT_CHECK_V1 (2.0.32): fleex_task.fact_check_question, one short JSON answer
                   "think_s": 20, "total_s": 60, "stall_s": 60}                # total_s 60: the guard's one recovery never runs (it needs > 60 s left, 1535)
MODEL_PROFILES = {
    "defiant9b": {"think": "bool", "num_ctx": CHAT_CTX,                    # chat, router, helper, planner today (one source: CHAT_CTX)
                  "planner": {"think": False, "temperature": 0.3},
                  "coder": {"think": False},
                  "factcheck": FACT_CHECK_ROLE},                            # FLEEX_FACT_CHECK_V1: only models with this role get the check
    "huihui_ai/gpt-oss-abliterated:20b-v2-q4_K_M": {"aliases": ["*gpt-oss*"], "think": "level", "num_ctx": CHAT_CTX,
                  "planner": {"think": "medium", "temperature": 0.8},     # 0.8 + repeat 1.1: 0 loops in 4
                  "reviewer": {"think": "low"}},     # FLEEX_SECOND_OPINION_V2: "low" beat "high" for gpt-oss-20B as a judge (arXiv 2512.01232)
    "hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:UD-Q4_K_XL": {"think": "none", "num_ctx": 32768,
                  "coder": {"temperature": 0.2}},
    "qwen36moe": {"think": "bool", "num_ctx": 32768,                       # one ctx for planner AND coder
                  "planner": {"think": True, "temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
                              "presence_penalty": 1.5, "repeat_penalty": None},       # "think-general" card (E3f 21 Nov)
                  "coder": {"think": False}},                               # think-off: 7/8, 6/8 in 7.5 min (21 Nov)
    "thinking9b": {"think": "bool", "num_ctx": CHAT_CTX,                   # planner pick (user, 21 Nov, after E3f): think ON, think-general card
                   "planner": {"think": True, "temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
                               "presence_penalty": 1.5, "repeat_penalty": None},
                   "coder": {"think": False},
                   "factcheck": FACT_CHECK_ROLE},
    "bge-m3": {"think": "none"},                                            # embed only: no ctx sent today
}


def model_profile(model) -> dict:
    """The model's profile ({} = unknown): exact name (":latest" ignored) first, then an alias pattern (fnmatch, lower case)."""
    import fnmatch
    key = _nm(model)
    if key in MODEL_PROFILES:
        return MODEL_PROFILES[key]
    low = key.lower()
    return next((p for p in MODEL_PROFILES.values() if any(fnmatch.fnmatch(low, a) for a in p.get("aliases", ()))), {})


def think_arg(model, want):
    """What to send as think= for a wish (False / True / "low" / "medium" / "high"); None = send nothing."""
    kind = model_profile(model).get("think", "bool")      # unknown: today's on/off switch
    if kind == "none":
        return None
    if kind == "level":
        return want if isinstance(want, str) else ("medium" if want else "low")
    return bool(want)


def ctx_for(model, default):
    """The model's one num_ctx (its profile), else the caller's default (today's value)."""
    return model_profile(model).get("num_ctx", default)


def role_settings(model, role, opts, think):
    """(options, think arg, budget) for a guarded call: the caller's options and think wish, overlaid by the model's profile."""
    p = model_profile(model)
    r = p.get(role, {})
    out = {**opts, **{k: v for k, v in r.items() if k in SAMPLING}}
    out = {k: v for k, v in out.items() if v is not None}
    if "num_ctx" in out:
        out["num_ctx"] = ctx_for(model, out["num_ctx"])
    budget = {k: r.get(k, v) for k, v in GUARD_BUDGET.items()}
    return out, think_arg(model, r.get("think", think)), budget


# FLEEX_GUARDED_CALL_V1 (2.0.27): planner and coder calls stream through one guard. Outcomes: done | cancelled | looped |
# think_timeout | timed_out | stalled | truncated. Anything but done RAISES ModelStopped: partial text is never returned, so it is
# never parsed as a plan or applied as an edit. One recovery (looped / think_timeout): a fresh call with thinking off
# (gpt-oss "low") and RETRY_NOTE, inside the same total deadline. Stop never retries.
LOOP_TAIL, LOOP_REPEATS = 60, 6   # the same 60 characters 6 times in the last 1,500: the model is going round in circles
RETRY_NOTE = ("\n\n(Your last answer was stopped: it went round in circles or thought for too long. Answer again now, "
              "briefly, in exactly the format asked for above.)")
CLOCK = time.monotonic          # tests replace it
_GUARD_CUT = contextvars.ContextVar("fleex_guard_cut", default=False)   # True while the guard closes its own stream


class ModelStopped(RuntimeError):
    """A guarded model call ended without a whole answer; .outcome says why. Its partial text is thrown away."""
    def __init__(self, outcome, model):
        super().__init__(f"the model call was stopped ({outcome.replace('_', ' ')})")
        self.outcome, self.model = outcome, model


def is_looping(text: str) -> bool:
    return len(text) >= 600 and text[-1500:].count(text[-LOOP_TAIL:]) >= LOOP_REPEATS


def _f(o, k):
    return o.get(k) if isinstance(o, dict) else getattr(o, k, None)


def _rep_rate(text, n=8, window=512):
    """Observation only (logged, never acted on): share of repeated 8-word runs in the last 512 words."""
    w = text.split()[-window:]
    grams = [tuple(w[i:i + n]) for i in range(len(w) - n + 1)]
    return 0.0 if not grams else 1 - len(set(grams)) / len(grams)


def _stream_once(client, model, messages, opts, think, deadline, think_s, check_answer=True, on_chunk=None):
    """(outcome, answer, stats) of ONE streamed call. check_answer False: only the thinking is loop-checked (the coder: code
    repeats on purpose, e.g. list items and table rows; its time limit and num_predict still stop a runaway)."""
    kw = {} if think is None else {"think": think}
    resp = client.chat(model=model, messages=messages, options=opts, keep_alive=S.qa.KEEP_ALIVE, stream=True, **kw)
    chunks = resp if hasattr(resp, "__next__") else iter([resp])        # a test fake / old client: one whole answer
    answer = thought = ""
    seen, t_think, last, outcome = 0, None, {}, "done"
    pause = getattr(S, "PAUSE", None)                                  # parts/44
    epoch, prev = (pause["epoch"] if pause else 0), CLOCK()
    try:
        for chunk in chunks:
            if S.R.cancel.is_set():
                outcome = "cancelled"
                break
            msg = _f(chunk, "message") or {}
            answer += _f(msg, "content") or ""
            t = _f(msg, "thinking") or ""
            thought += t
            if t and on_chunk is not None:        # FLEEX_SECOND_OPINION_V2: live thinking (the reviewer's display)
                on_chunk("think", t)
            last, now = chunk, CLOCK()
            if pause and pause["epoch"] != epoch:      # Pause cut this call before any output and the gate ran it again:
                epoch, deadline = pause["epoch"], deadline + (now - prev)   # the paused gap does not count
            prev = now
            if t and t_think is None:
                t_think = now
            if now > deadline:
                outcome = "timed_out"
                break
            if t_think is not None and not answer and now - t_think > think_s:
                outcome = "think_timeout"
                break
            if len(answer) + len(thought) - seen >= 200:
                seen = len(answer) + len(thought)
                if is_looping(thought) or (check_answer and is_looping(answer)):
                    outcome = "looped"
                    break
        else:
            if _f(last, "done_reason") == "length":                 # missing done_reason (fakes) = done
                outcome = "truncated"
    except Exception as exc:
        if S.R.cancel.is_set():
            outcome = "cancelled"                                  # Stop closed the connection (abort_work, parts/21:170)
        elif isinstance(exc, __import__("httpx").TimeoutException):
            outcome = "stalled"                                    # no byte for stall_s: a real fault (counted by the lease)
        else:
            raise                                                  # S.Paused, ResponseError, ...: the caller decides
    finally:
        close = getattr(chunks, "close", None)                     # list iterators (test fakes) have none
        if close:
            tok = _GUARD_CUT.set(outcome not in ("done", "cancelled"))   # Stop keeps today's accounting (a fault)
            try:
                close()
            finally:
                _GUARD_CUT.reset(tok)
    return outcome, answer, {"done_reason": _f(last, "done_reason"), "prompt_tokens": _f(last, "prompt_eval_count"),
                             "answer_tokens": _f(last, "eval_count"), "thinking_chars": len(thought),
                             "repeat": round(_rep_rate(thought or answer), 2), "deadline": deadline}   # deadline: moved by Pause


def guarded_chat(model, messages, opts, think, budget, role, on_chunk=None, client=None) -> str:
    """The whole answer of a guarded streamed call, or ModelStopped. One recovery; Pause re-runs; Stop never retries.
    FLEEX_SECOND_OPINION_V2: on_chunk(kind, text) gets 'think' pieces as they come and 'reset' before every attempt that replaces an
    earlier one (recovery, no-think retry, Pause re-run: the earlier attempt's thinking is void). client: the caller's own connection
    (so the caller can cut it, e.g. the reviewer's Stop); default a new one with the stall timeout. Stop (S.R.cancel, which is the
    reviewer's own flag in its thread) is checked before EVERY call, so no recovery starts after Stop."""
    import ollama
    if client is None:
        client = ollama.Client(timeout=budget["stall_s"])     # httpx read timeout: covers a stalled stream (not the total)
    deadline = CLOCK() + budget["total_s"]
    recovered = no_think = False
    attempts = 0
    while True:
        if S.R.cancel.is_set():
            raise ModelStopped("cancelled", model)
        if attempts and on_chunk is not None:
            on_chunk("reset", "")
        attempts += 1
        t0 = CLOCK()
        try:
            outcome, answer, st = _stream_once(client, model, messages, opts, think, deadline, budget["think_s"],
                                               check_answer=role not in ("coder", "reviewer"),   # user, 21 Nov: no answer loop check for the coder; a claims reply repeats its line ends
                                               on_chunk=on_chunk)
        except S.Paused:
            logging.info("guard: %s call to %s was cut by Pause; it runs again after Resume", role, model)
            left = max(deadline - t0, 60)
            S._wait_while_paused()                       # parts/44 (raises if Stop is pressed meanwhile)
            deadline = CLOCK() + left                    # re-based AFTER Resume: the paused time does not count
            continue
        except Exception as exc:
            # FLEEX_KEEP_THINK_V1: ONLY a model that cannot take the switch loses it (2.0.26 dropped think on any error, which
            # turned thinking ON for hybrid models). Anything else propagates.
            if think is not None and not no_think and "does not support thinking" in str(exc).lower():
                logging.info("guard: %s does not take think=%r; asked again without it", model, think)
                think, no_think = None, True
                continue
            raise
        deadline = st["deadline"]
        logging.info("model call %s %s: %s, %.1f s, done_reason %s, prompt %s tok, answer %s tok, thinking %d chars, repeat %.2f%s",
                     role, model, outcome, CLOCK() - t0, st["done_reason"], st["prompt_tokens"], st["answer_tokens"],
                     st["thinking_chars"], st["repeat"], " (recovery)" if recovered else "")
        if outcome == "done":
            return answer
        if outcome in ("looped", "think_timeout") and not recovered and deadline - CLOCK() > 60:
            recovered, think = True, think_arg(model, False)
            messages = messages[:-1] + [{**messages[-1], "content": messages[-1]["content"] + RETRY_NOTE}]
            continue
        raise ModelStopped(outcome, model)


def mem_need(model, ctx):
    """(RAM GB, VRAM GB) a load of model at num_ctx ctx adds. Exact measured pair; between two measured ctx: straight line;
    ctx None or below the smallest measured: the smallest measured figure (memory grows with ctx, so that is an upper bound);
    above the biggest: conservative (biggest + margin, alone on the card); unknown model: UNKNOWN_*."""
    pts = MODEL_MEM.get(_nm(model))
    if not pts:
        return UNKNOWN_RAM_GB, UNKNOWN_VRAM_GB
    if ctx in pts:
        return pts[ctx]
    known = sorted((c, v) for c, v in pts.items() if c is not None)
    if not known:
        return next(iter(pts.values()))
    if ctx is None or ctx < known[0][0]:
        return known[0][1]
    for (c0, a), (c1, b) in zip(known, known[1:]):
        if c0 < ctx < c1:
            f = (ctx - c0) / (c1 - c0)
            return a[0] + f * (b[0] - a[0]), a[1] + f * (b[1] - a[1])
    return max(v[0] for _c, v in known) + UNMEASURED_RAM_EXTRA_GB, VRAM_LIMIT_GB


class ModelBlocked(RuntimeError):
    """Fleex will not start the next model step (not enough free memory, or Ollama did not confirm an unload)."""


_BG = contextvars.ContextVar("fleex_background", default=False)   # True inside background learning / memory work


def as_background(fn):
    """fn runs as background work: its model calls wait for the foreground and give way to it."""
    if getattr(fn, "_fleex_bg", False):
        return fn

    def run(*args, **kwargs):
        token = _BG.set(True)
        try:
            return fn(*args, **kwargs)
        finally:
            _BG.reset(token)
    run._fleex_bg = True
    run.__wrapped__ = fn
    run.__name__ = getattr(fn, "__name__", "background")
    return run


def with_base_options(options) -> dict:
    """The call's options plus use_mmap False (a load-time option: every call must send it or Ollama reloads the model)."""
    if options is None:
        base = {}
    elif hasattr(options, "model_dump"):
        base = options.model_dump(exclude_none=True)
    else:
        base = dict(options)
    return {**base, **OLLAMA_BASE_OPTIONS}


def free_ram_gb():
    """Free physical RAM in GB (Windows), None where it cannot be read (the RAM check is then skipped)."""
    try:
        import ctypes

        class _Mem(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = _Mem()
        m.dwLength = ctypes.sizeof(_Mem)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return None
        return m.ullAvailPhys / 2 ** 30
    except Exception:
        return None


def _nm(name) -> str:
    return (name or "").removesuffix(":latest")       # same as server._base


class Lease:
    """One model call at a time. Foreground calls go first-in first-out; background calls wait for them and give way.
    Before a call is admitted /api/ps is read: a model with another context, or too little VRAM/RAM, is unloaded first
    (and the unload is confirmed). The hooks below are attributes so tests can replace them.
    read_ps() returns [{"name", "vram_gb", "context_length"}]."""

    def __init__(self):
        self.cond = threading.Condition()
        self.holder = None
        self.fg, self.bg = [], []
        self.dirty = set()           # models whose last call ended badly (cut stream, Stop, Pause): unloaded before the next call
        self.faults = {}             # thread ident -> count of foreground calls that ended badly (the job journal reads it)
        self.blocked = None          # (message, until): a recent refusal, repeated at once
        self.clock = time.monotonic
        self.wait_fn = self._wait
        self.read_ps = lambda: []
        self.read_ram_gb = free_ram_gb
        self.send_unload = lambda model: None
        self.preempt = []
        self.run_busy = lambda: False
        self.cancelled = lambda: False

    def _wait(self, seconds):
        with self.cond:
            self.cond.wait(seconds)

    def blocked_message(self) -> str:
        b = self.blocked
        return b[0] if b and self.clock() < b[1] else ""

    def _latch(self, text):
        self.blocked = (text, self.clock() + BLOCKED_HOLD_S)
        raise ModelBlocked(text)

    def _ps(self):
        try:
            return list(self.read_ps())
        except Exception as exc:
            logging.info("lease: /api/ps could not be read (%s); the call runs without a memory check", exc)
            return None

    @staticmethod
    def _same_ctx(m, ctx) -> bool:
        have = m.get("context_length")
        return ctx is None or have is None or int(have) == int(ctx)

    def _warm(self, model, ctx) -> bool:
        return any(_nm(m["name"]) == _nm(model) and self._same_ctx(m, ctx) for m in (self._ps() or []))

    def try_reserve_warm_check(self, model):
        """Optional classifiers never queue, unload a model, or wait for memory admission."""
        with self.cond:
            if self.holder is not None or self.fg or self.bg or self.dirty or self.blocked_message() or self.cancelled():
                return None
            self.holder = {"thread": threading.current_thread(), "model": model, "bg": False, "depth": 1}
            return self.holder

    def acquire(self, model, num_ctx=None):
        me = threading.current_thread()
        with self.cond:
            if self.holder is not None and self.holder["thread"] is me:
                self.holder["depth"] += 1
                return self.holder
        bg = _BG.get()
        w = {"thread": me}
        queue = self.bg if bg else self.fg
        t0, pre_at = self.clock(), None
        with self.cond:
            queue.append(w)
        ticket = None
        try:
            while ticket is None:
                ok_bg = True
                if bg and self.run_busy():
                    ok_bg = self._warm(model, num_ctx)           # a cold load must not slow a run that is working
                hooks = False
                with self.cond:
                    h = self.holder
                    if h is not None and not h["thread"].is_alive():
                        logging.info("lease: the holder of %s died; the lease is taken back", h["model"])
                        self.dirty.add(_nm(h["model"]))
                        self.holder = h = None
                    mine = (not self.fg and self.bg[0] is w and ok_bg) if bg else self.fg[0] is w
                    if h is None and mine:
                        ticket = self.holder = {"thread": me, "model": model, "bg": bg, "depth": 1}
                    elif bg:
                        if self.clock() - t0 >= BG_GIVE_UP_S:
                            raise RuntimeError("background model work gave up waiting for the models")
                    else:
                        if self.cancelled():
                            raise RuntimeError("stopped while waiting for the model")
                        if h is not None and h["bg"]:
                            if pre_at is None:
                                pre_at, hooks = self.clock(), True
                            elif self.clock() - pre_at >= BG_YIELD_S:
                                self._latch("Fleex stopped before the next model step: background work still holds the model "
                                            f"({h['model']}) after {BG_YIELD_S} s. Nothing more was run. "
                                            "(Fleex hint: wait a minute and send again.)")
                if hooks:
                    for hook in self.preempt:
                        try:
                            hook()
                        except Exception:
                            pass
                if ticket is None:
                    self.wait_fn(POLL_S)
        finally:
            with self.cond:
                if w in queue:
                    queue.remove(w)
                self.cond.notify_all()
        try:
            self._admit(model, num_ctx)
        except BaseException:
            self.release(ticket, True)
            raise
        return ticket

    def release(self, ticket, clean, fault=True):
        with self.cond:
            ticket["depth"] -= 1
            if not clean:
                self.dirty.add(_nm(ticket["model"]))
                if fault and not ticket.get("bg"):          # a guard's own early close is no fault (FLEEX_GUARDED_CALL_V1)
                    ident = ticket["thread"].ident
                    self.faults[ident] = self.faults.get(ident, 0) + 1
            if ticket["depth"] <= 0 and self.holder is ticket:
                self.holder = None
            self.cond.notify_all()

    def fault_count(self) -> int:
        """How many foreground model calls of the calling thread ended badly so far."""
        with self.cond:
            return self.faults.get(threading.current_thread().ident, 0)

    def unload_confirm(self, model):
        """Asks Ollama to unload model and waits until /api/ps no longer lists it: seconds taken, or None if it stayed."""
        t0 = self.clock()
        for _ in range(2):
            try:
                self.send_unload(model)
            except Exception as exc:
                logging.info("lease: unload of %s failed: %s", model, exc)
            end = self.clock() + UNLOAD_WAIT_S
            while True:
                loaded = self._ps()
                if loaded is None or all(_nm(m["name"]) != _nm(model) for m in loaded):
                    return self.clock() - t0
                if self.clock() >= end:
                    break
                self.wait_fn(POLL_S)
        return None

    def _unload_or_block(self, model):
        if self.unload_confirm(model) is None:
            self._latch(f"Fleex stopped before the next model step: Ollama still has {model} loaded {2 * UNLOAD_WAIT_S} s after "
                        "Fleex asked it to unload. Nothing more was run. (Fleex hint: wait a minute and send again; "
                        "if it repeats, quit Ollama from the tray and start it again.)")

    def _admit(self, model, ctx):
        b = self.blocked
        if b and self.clock() < b[1]:
            raise ModelBlocked(b[0])
        loaded = self._ps()
        if loaded is None:
            return
        key = _nm(model)
        ram_gb, vram_gb = mem_need(model, ctx)
        if self.dirty:
            for d in list(self.dirty):                          # every model a bad call left behind, not only this one
                self._unload_or_block(d)
                self.dirty.discard(d)
            loaded = self._ps() or []
        mine = [m for m in loaded if _nm(m["name"]) == key]
        if mine:
            if self._same_ctx(mine[0], ctx):
                return                                          # warm reuse
            self._unload_or_block(model)
            loaded = [m for m in loaded if _nm(m["name"]) != key]
        others = [m for m in loaded if _nm(m["name"]) != key]
        if sum(m.get("vram_gb") or 0 for m in others) + vram_gb > VRAM_LIMIT_GB:
            for m in others:
                self._unload_or_block(m["name"])
            others = []
        need = ram_gb + RAM_RESERVE_GB
        free = self.read_ram_gb()
        if free is None or free >= need:
            return
        if others:
            for m in others:
                self._unload_or_block(m["name"])
            free = self.read_ram_gb()
        end, said = self.clock() + RAM_WAIT_S, False
        while free is not None and free < need and self.clock() < end:
            if not said:
                said = True
                try:
                    S._say(f"Waiting for free memory to load {model} (needs about {need:.1f} GB, {free:.1f} GB free)")
                except Exception:
                    pass
            if self.cancelled():
                raise RuntimeError("stopped while waiting for memory")
            self.wait_fn(POLL_S)
            free = self.read_ram_gb()
        if free is not None and free < need:
            self._latch(f"Not enough free memory to load {model} safely: it needs about {need:.1f} GB free, the PC has "
                        f"{free:.1f} GB (waited {RAM_WAIT_S} s). Nothing more was run. (Fleex hint: close big programs such "
                        "as browser tabs, Discord or games, then send again.)")


LEASE = Lease()


def _model_gate(method, kind):
    """Wraps Client.chat / generate / embed: use_mmap False on every call, and the lease around it."""
    def _ended_ok(exc):
        return isinstance(exc, getattr(_OLLAMA, "ResponseError", ()) or ())

    def _leased_stream(self, args, kwargs, model, ctx):
        ticket, clean = LEASE.acquire(model, ctx), False
        try:
            for chunk in method(self, *args, **kwargs):
                yield chunk
            clean = True
        except Exception as exc:
            clean = _ended_ok(exc)
            raise
        finally:
            LEASE.release(ticket, clean, fault=not _GUARD_CUT.get())

    def call(self, *args, **kwargs):
        if kind == "generate" and not kwargs.get("prompt") and kwargs.get("keep_alive") in (0, "0", "0s"):
            return method(self, *args, **kwargs)                  # an unload: no options, no lease
        kwargs["options"] = with_base_options(kwargs.get("options"))
        if not LEASE_ON:
            return method(self, *args, **kwargs)
        model = kwargs.get("model", args[0] if args else "")
        ctx = kwargs["options"].get("num_ctx")
        if kwargs.get("stream") and kind != "embed":
            return _leased_stream(self, args, kwargs, model, ctx)
        ticket, clean = LEASE.acquire(model, ctx), False
        try:
            result = method(self, *args, **kwargs)
            clean = True
            return result
        except Exception as exc:
            clean = _ended_ok(exc)
            raise
        finally:
            LEASE.release(ticket, clean)
    call._fleex_lease = True
    call._fleex_watch = getattr(method, "_fleex_watch", False)   # the models-window hook is inside: don't wrap it twice
    call.__wrapped__ = method
    call.__name__ = getattr(method, "__name__", kind)
    call.__doc__ = getattr(method, "__doc__", None)
    return call


def _has_flag(fn, flag) -> bool:
    while fn is not None:
        if getattr(fn, flag, False):
            return True
        fn = getattr(fn, "__wrapped__", None)
    return False


def _install_gate(server):
    import ollama
    global _OLLAMA
    _OLLAMA = ollama
    cls = ollama.Client
    for name in ("chat", "generate", "embed"):
        m = getattr(cls, name, None)
        if m is not None and not _has_flag(m, "_fleex_lease"):
            setattr(cls, name, _model_gate(m, name))
        bound = getattr(ollama, name, None)          # ollama.chat & co. belong to the default Client made at import
        inst = getattr(bound, "__self__", None)
        if isinstance(inst, cls):
            setattr(ollama, name, getattr(inst, name))

    def _read_ps():
        return [{"name": m.model or m.name, "vram_gb": (m.size_vram or 0) / 2 ** 30,
                 "context_length": getattr(m, "context_length", None)} for m in ollama.Client(timeout=5).ps().models]
    LEASE.read_ps = _read_ps
    LEASE.send_unload = lambda model: ollama.generate(model=model, keep_alive=0)
    LEASE.preempt = [lambda: server.memory_interrupt()]
    LEASE.run_busy = lambda: server.RUN_LOCK.locked()
    LEASE.cancelled = lambda: server.R.cancel.is_set()
    server.learn_in_background = as_background(server.learn_in_background)
    server.process_memory = as_background(server.process_memory)


# ---------------------------------------------------------------------------------------------------------------
def install(server):
    """Wire everything into the running server module. Safe to call twice."""
    global S
    S = server
    if getattr(server, "_FLEEX_CORE", False):
        return
    server._FLEEX_CORE = True
    qa = server.qa
    server.Events = Events
    server.stream_log = stream_log
    server.R.approval_id = None
    server.IMAGE_CHOICE.setdefault("id", None)
    server.approver = approver
    qa.shell_approver = approver
    qa.OWN_DIR = server.HERE.resolve()             # the three hooks qwen_agent offers (see there)
    qa.PROJECTS_DIR = lambda: Path(server.CODE_DIR).resolve()   # looked up each time (CODE_DIR can change): new code files inside it need no card
    qa.PROTECTED_FILES = {str(server.HERE.resolve() / n).lower() for n in OWN_DATA}
    qa.on_read = note_read
    qa.prompt_filter = lambda prompt, names: slim_prompt(prompt, names)     # two more hooks of qwen_agent.build_agent
    qa.agent_middleware = lambda: make_fit_middleware()
    qa.CTX_FOR = ctx_for                           # build_agent asks it for the chat model's one num_ctx (FLEEX_MODEL_PROFILES_V1)
    _routes(server.app)
    # v1.1
    qa.NUM_CTX = max(int(qa.NUM_CTX or 0), CHAT_CTX)
    server.warm_up = warm_up
    from langchain_core.tools import StructuredTool
    if not any(x.name == "file_outline" for x in server.AGENT_TOOLS):
        server.AGENT_TOOLS.append(StructuredTool.from_function(file_outline))
    server.CORE.add("file_outline")
    # v1.2
    global _SITE
    try:
        import fleex_site
        fleex_site.install(server)
        _SITE = fleex_site
        VERIFY_TOOLS.add("verify_site")
    except Exception as exc:
        logging.exception("fleex_site could not load (websites are not checked automatically): %s", exc)
    global _LEGAL, _WATCH
    try:
        import fleex_legal
        fleex_legal.install(server)
        _LEGAL = fleex_legal
    except Exception as exc:
        logging.exception("fleex_legal could not load (terms, licence and claims checks are off): %s", exc)
    try:
        import fleex_watch
        _WATCH = fleex_watch if fleex_watch.install(server) else None
    except Exception as exc:
        logging.exception("fleex_watch could not load (no models window): %s", exc)
    try:
        _install_gate(server)       # P1.6: over the models-window hook (Pause goes over this one, in parts/44)
    except Exception as exc:
        logging.exception("the model lease could not load (use_mmap stays on, no memory check): %s", exc)
    global _TASK
    try:
        import fleex_task
        fleex_task.install(server, sys.modules[__name__])
        _TASK = fleex_task
    except Exception as exc:
        logging.exception("fleex_task could not load (short project requests work as before): %s", exc)
    logging.info("fleex_core %s loaded: task states, resumable runs, approval ids, context fitting, coverage check, file_outline, "
                 "website checks %s, task engine %s, legal checks %s, models window %s, chat context %d tokens", VERSION,
                 "on" if _SITE else "OFF", "on" if _TASK else "OFF", "on" if _LEGAL else "OFF", "on" if _WATCH else "OFF", qa.NUM_CTX)
