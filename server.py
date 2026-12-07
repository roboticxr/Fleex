"""Fleex 2 web server.   Run: python server.py

The program is kept in small files in the parts folder (parts/01_setup.py ... ), one job per file. They are loaded here,
in name order, into this ONE module, so every part can use the names of every other part, and the add-on files
(fleex_core, fleex_task, fleex_site, fleex_legal, fleex_watch) and the tests still reach everything as server.<name>."""
from pathlib import Path

PARTS = sorted((Path(__file__).parent / "parts").glob("[0-9][0-9]_*.py"))
for _part in PARTS:
    exec(compile(_part.read_text("utf-8-sig"), str(_part), "exec"), globals())

if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            import ctypes
            _handler = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)(_on_console_event)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_handler, True)
        except Exception:
            pass
    threading.Thread(target=warm_up, daemon=True).start()
    threading.Thread(target=reminder_loop, daemon=True).start()
    try:        # P2.2: jobs a crash left running are read back from the disk and the user is told (once per job)
        import fleex_task
        fleex_task.startup_reconcile()
        fleex_task.prune_jobs()     # FLEEX_SECOND_OPINION_V2: job records older than 30 days go (after the reconcile has read them)
    except Exception:
        logging.exception("start-up check of unfinished jobs failed")
    threading.Timer(1.5, lambda: webbrowser.open("http://127.0.0.1:8010")).start()
    uvicorn.run(app, host="127.0.0.1", port=8010, log_level="warning")  # local only
    unload_models()  # normal exit