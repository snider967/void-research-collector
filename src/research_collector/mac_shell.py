"""Keep the packaged Mac app answering macOS while the local server runs.

When Research Collector is already running (for example after its browser tab
was closed) and someone clicks it in Applications or the Dock, macOS does not
start a second copy: it asks the running copy to "reopen". A plain Python
process has no macOS event loop, so it never answers, and the Dock shows the
app as still opening until it is forced to quit (Void's 0.5.2 test, V052-1).

This module runs a hidden Tk event loop on the main thread, which turns those
requests into actions: reopen opens the app's page in the browser again, and
Quit (from the Dock or the app menu) shuts the server down cleanly, the same
as the Quit button in the page. The server itself runs on a background thread.
Tk ships with Python, so no extra dependency is needed.
"""

from __future__ import annotations

from collections.abc import Callable
import threading

POLL_MS = 200


def run(server, open_page: Callable[[], None], tk_module=None) -> bool:
    """Serve until the app quits, answering reopen and quit. Returns False,
    without serving, when Tk is unavailable, so the caller can serve plainly."""
    try:
        tkinter = tk_module or __import__("tkinter")
        root = tkinter.Tk()
    except Exception:  # Tk missing or no window server: fall back to the plain server
        return False
    root.withdraw()
    stopped = threading.Event()

    def serve() -> None:
        try:
            server.serve_forever()
        finally:
            stopped.set()

    def request_quit(*_args) -> None:
        # shutdown() waits for serve_forever to return, so never call it on the Tk thread.
        threading.Thread(target=server.shutdown, name="research-collector-quit", daemon=True).start()

    def reopen(*_args) -> None:
        try:
            open_page()
        except Exception:
            pass  # a failed browser open must not stop the app; the next click tries again

    def poll() -> None:
        if stopped.is_set():
            root.quit()
        else:
            root.after(POLL_MS, poll)

    root.createcommand("::tk::mac::ReopenApplication", reopen)
    root.createcommand("::tk::mac::Quit", request_quit)
    # Tk's own About box would describe Tcl/Tk rather than the app; leave it out.
    root.createcommand("tkAboutDialog", lambda *_args: None)
    thread = threading.Thread(target=serve, name="research-collector-server", daemon=True)
    thread.start()
    root.after(POLL_MS, poll)
    try:
        root.mainloop()
    finally:
        if not stopped.is_set():
            request_quit()
        thread.join(10)
        try:
            root.destroy()
        except Exception:
            pass
    return True
