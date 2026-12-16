"""The Mac app shell answers macOS's reopen and quit requests (Void's 0.5.2 test, V052-1).

Tk is replaced by a stand-in that plays the part of macOS: it delivers a reopen
and then a quit request, and runs scheduled callbacks like Tk's event loop.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from research_collector import launcher, mac_shell


class FakeServer:
    def __init__(self):
        self.stopping = threading.Event()
        self.served = threading.Event()

    def serve_forever(self):
        self.served.set()
        self.stopping.wait(10)

    def shutdown(self):
        self.stopping.set()


class FakeTk:
    """Records Tk commands; mainloop sends the given macOS requests, then pumps `after` callbacks."""

    def __init__(self, requests):
        self.requests = requests
        self.commands = {}
        self.pending = []
        self.withdrawn = self.destroyed = self.quitting = False

    def Tk(self):  # the module-level constructor
        return self

    def withdraw(self):
        self.withdrawn = True

    def createcommand(self, name, function):
        self.commands[name] = function

    def after(self, _ms, function):
        self.pending.append(function)

    def quit(self):
        self.quitting = True

    def destroy(self):
        self.destroyed = True

    def mainloop(self):
        for name in self.requests:
            self.commands[name]()
        deadline = time.monotonic() + 10
        while not self.quitting and time.monotonic() < deadline:
            callbacks, self.pending = self.pending, []
            for function in callbacks:
                function()
            time.sleep(0.01)


class MacShellTest(unittest.TestCase):
    def test_reopen_opens_the_page_and_quit_stops_the_server(self):
        server, opened = FakeServer(), []
        tk = FakeTk(["::tk::mac::ReopenApplication", "::tk::mac::ReopenApplication", "::tk::mac::Quit"])
        lines = []
        self.assertTrue(mac_shell.run(server, lambda: opened.append(1), tk_module=tk, note=lines.append))
        time.sleep(0.2)  # opens run on their own threads
        self.assertEqual(len(opened), 3)  # the first page, then two reopens
        self.assertEqual(lines, ["shell tk"])
        self.assertTrue(server.served.is_set())
        self.assertTrue(server.stopping.is_set())
        self.assertTrue(tk.withdrawn and tk.quitting and tk.destroyed)
        self.assertIn("tkAboutDialog", tk.commands)

    def test_quit_from_the_page_ends_the_event_loop(self):
        server = FakeServer()
        tk = FakeTk([])
        threading.Timer(0.1, server.shutdown).start()  # the page's Quit button
        self.assertTrue(mac_shell.run(server, lambda: None, tk_module=tk))
        self.assertTrue(tk.quitting)

    def test_a_failing_browser_open_does_not_stop_the_app(self):
        server = FakeServer()
        tk = FakeTk(["::tk::mac::ReopenApplication", "::tk::mac::Quit"])

        def broken():
            raise OSError("no browser")

        with TemporaryDirectory() as directory:
            server.database = Path(directory) / "research.sqlite3"
            self.assertTrue(mac_shell.run(server, broken, tk_module=tk))
            self.assertTrue(server.stopping.is_set())
            for _ in range(50):  # the open runs on its own thread
                if (Path(directory) / "logs" / "errors.log").exists():
                    break
                time.sleep(0.02)
            self.assertIn("OSError", (Path(directory) / "logs" / "errors.log").read_text())  # review 2026-12-15

    def test_without_tk_the_caller_serves_plainly(self):
        class NoTk:
            def Tk(self):
                raise RuntimeError("no display")

        server, lines, opened = FakeServer(), [], []
        self.assertFalse(mac_shell.run(server, lambda: opened.append(1), tk_module=NoTk(), note=lines.append))
        self.assertFalse(server.served.is_set())
        self.assertEqual(opened, [])
        self.assertEqual(lines, ["shell unavailable RuntimeError"])


class OpenCheckTest(unittest.TestCase):
    def test_open_check_writes_only_when_the_build_check_created_the_file(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            launcher.note_open(folder)
            self.assertFalse((folder / launcher.OPEN_CHECK).exists())
            (folder / launcher.OPEN_CHECK).touch()
            launcher.note_open(folder)
            launcher.note_open(folder)
            self.assertEqual((folder / launcher.OPEN_CHECK).read_text(encoding="ascii"), "open\nopen\n")

    def test_launch_on_a_mac_hands_the_server_to_the_shell(self):
        with TemporaryDirectory() as directory:
            calls = []

            def shell(server, open_page, note):
                calls.append(server.launch_url)
                note("shell tk")
                open_page()  # the first page
                open_page()  # a reopen request
                return True

            opened = []
            with patch.object(launcher.sys, "platform", "darwin"), patch.object(launcher, "run_mac_shell", shell), \
                    patch.object(launcher, "Scheduler") as scheduler:
                launcher.launch(Path(directory), opened.append)
            self.assertEqual(len(calls), 1)
            self.assertEqual(opened, [calls[0], calls[0]])
            scheduler.return_value.stop.assert_called_once()
            self.assertFalse((Path(directory) / "local-endpoint").exists())

    def test_launch_falls_back_to_the_plain_server_without_tk(self):
        with TemporaryDirectory() as directory:
            opened = []

            class Server:
                def __init__(self, database):
                    self.launch_url = "http://127.0.0.1:1/open?key=" + "A" * 43

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def serve_forever(self):
                    opened.append("served")

                def stop_collecting(self):
                    opened.append("collecting stopped")

            with patch.object(launcher.sys, "platform", "darwin"), \
                    patch.object(launcher, "run_mac_shell", lambda *a, **k: False), \
                    patch.object(launcher, "FoundationServer", Server), patch.object(launcher, "Scheduler"):
                launcher.launch(Path(directory), opened.append)
            self.assertEqual(opened, ["http://127.0.0.1:1/open?key=" + "A" * 43, "served", "collecting stopped"])


if __name__ == "__main__":
    unittest.main()
