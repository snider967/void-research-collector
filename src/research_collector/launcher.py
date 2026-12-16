"""Start and reopen the single local proof instance."""

import fcntl
import os
from pathlib import Path
import re
import sys
import time
import webbrowser

from .collection import recover_on_startup
from .database import initialize, utc_now
from .mac_shell import run as run_mac_shell
from .schedule import Scheduler
from .web import FoundationServer


def proof_directory() -> Path:
    if sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return root / "ResearchCollectorFoundation"


def launch(directory: Path, open_browser=webbrowser.open) -> None:
    # A separate private path keeps synthetic proof data out of future research data.
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    endpoint = directory / "local-endpoint"
    database = directory / "foundation.sqlite3"
    with (directory / "instance.lock").open("a") as lock_file:
        for _ in range(40):
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if reopen(endpoint, open_browser):
                    return
                time.sleep(0.05)
        else:
            raise RuntimeError("Another Research Collector instance is still starting.")

        endpoint.unlink(missing_ok=True)
        initialize(database)
        # Collection runs only while the app is open; resume interrupted work here.
        recover_on_startup(database)
        with FoundationServer(database) as server:
            server.started_at = utc_now()
            # While the app is open only: today's backup and at most one catch-up
            # pass run in the background, so the window opens straight away.
            scheduler = Scheduler(database)
            scheduler.start()
            pending = endpoint.with_suffix(".tmp")
            pending.write_text(server.launch_url, encoding="ascii")
            pending.replace(endpoint)

            def open_page() -> None:
                note_open(directory)
                open_browser(server.launch_url)

            try:
                # On a Mac the app must answer macOS's reopen and quit requests itself
                # (see mac_shell), which also opens the first page; elsewhere a second
                # launch finds this one instead.
                if not (sys.platform == "darwin"
                        and run_mac_shell(server, open_page, note=lambda line: note_open(directory, line))):
                    open_page()
                    server.serve_forever()
            finally:
                server.stop_collecting()
                scheduler.stop()
                endpoint.unlink(missing_ok=True)


OPEN_CHECK = "open-check.log"


def note_open(directory: Path, line: str = "open") -> None:
    """For the build's reopen check only: when the check has created this file, add a
    line each time the app opens its page (and which macOS shell started). Nothing is
    written otherwise, and no line holds an address, key or research data."""
    check = directory / OPEN_CHECK
    if check.is_file():
        with check.open("a", encoding="ascii") as log:
            log.write(line + "\n")


def reopen(endpoint: Path, open_browser) -> bool:
    try:
        url = endpoint.read_text(encoding="ascii")
    except (FileNotFoundError, UnicodeError):
        return False
    if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/open\?key=[A-Za-z0-9_-]{43}", url):
        return False
    open_browser(url)
    return True


def main() -> None:
    os.umask(0o077)
    launch(proof_directory())


if __name__ == "__main__":
    main()
