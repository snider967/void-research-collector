"""The release record and the bundled-library notice check (runs on Linux on invented packages)."""

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("release_record", ROOT / "packaging/macos/release_record.py")
release_record = importlib.util.module_from_spec(SPEC)
sys.modules["release_record"] = release_record  # dataclasses look the module up
SPEC.loader.exec_module(release_record)

APP = "Research Collector Foundation.app/Contents/"
MACHO = b"\xcf\xfa\xed\xfe" + b"\0" * 28
BINARIES = [
    "MacOS/Research Collector Foundation",
    "Frameworks/Python.framework/Versions/3.12/Python",
    "Frameworks/libssl.3.dylib", "Frameworks/libcrypto.3.dylib",
    "Frameworks/libtcl8.6.dylib", "Frameworks/libtk8.6.dylib",
    *(f"Frameworks/python3__dot__12/lib-dynload/{m}.cpython-312-darwin.so" for m in
      ("_sqlite3", "pyexpat", "_decimal", "zlib", "_lzma", "_ssl", "_hashlib", "_tkinter", "_json", "math")),
]
LICENCES = ["CPython-LICENSE.txt", "CPython-3.12-incorporated-software.txt", "OpenSSL-3.0.16-LICENSE.txt",
            "Tcl-Tk-8.6-license.terms.txt"]


def notices() -> str:
    return (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")


def package(folder: Path, binaries=BINARIES, licences=LICENCES, notice_text=None, name="0.6.0.dev0") -> Path:
    path = folder / f"Research-Collector-Foundation-{name}-arm64.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for binary in binaries:
            archive.writestr(APP + binary, MACHO)
        archive.writestr(APP + "Resources/base_library.zip", b"PK\x03\x04 not a binary")
        archive.writestr(APP + "Info.plist", (
            b'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
            b"<key>CFBundleIdentifier</key><string>org.researchcollector.foundation</string>"
            b"<key>CFBundleShortVersionString</key><string>0.6.0</string></dict></plist>"))
        link = zipfile.ZipInfo(APP + "Frameworks/Python")
        link.external_attr = 0o120777 << 16  # a framework alias: skipped, not read as a file
        archive.writestr(link, "Python.framework/Versions/3.12/Python")
        for licence in licences:
            archive.writestr(licence, f"text of {licence}")
        archive.writestr("THIRD_PARTY_NOTICES.md", notices() if notice_text is None else notice_text)
    return path


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())

    def test_every_binary_maps_and_passes(self):
        result = release_record.inventory(package(self.folder))
        self.assertEqual(result.problems, [])
        self.assertEqual(len(result.binaries), len(BINARIES))
        self.assertEqual(set(result.by_component), {"CPython 3.12", "OpenSSL", "Tcl/Tk", "PyInstaller", "SQLite",
                                                    "Expat", "libmpdec", "zlib", "liblzma"})
        self.assertEqual(len(result.by_component["OpenSSL"]), 4)

    def test_unknown_binary_fails(self):
        result = release_record.inventory(package(self.folder, BINARIES + ["Frameworks/libwebp.7.dylib"]))
        self.assertTrue(any("libwebp.7.dylib" in p and "no known component" in p for p in result.problems))

    def test_binary_in_an_unexpected_folder_fails(self):
        # A rule only applies at its own depth: a nested .so is not quietly called CPython.
        result = release_record.inventory(package(
            self.folder, BINARIES + ["Frameworks/python3__dot__12/lib-dynload/extra/x.cpython-312-darwin.so"]))
        self.assertEqual(len(result.unknown), 1)

    def test_missing_notice_row_fails(self):
        text = "\n".join(line for line in notices().splitlines() if "Tcl/Tk 8.6" not in line)
        result = release_record.inventory(package(self.folder, notice_text=text))
        self.assertIn("Tcl/Tk is bundled but has no row in THIRD_PARTY_NOTICES.md.", result.problems)

    def test_missing_licence_file_fails(self):
        result = release_record.inventory(package(self.folder, licences=LICENCES[:2] + LICENCES[3:]))
        self.assertTrue(any(p.startswith("OpenSSL: no licence file") for p in result.problems))

    def test_licence_version_must_match_the_notices(self):
        licences = [lic.replace("3.0.16", "3.0.17") for lic in LICENCES]
        result = release_record.inventory(package(self.folder, licences=licences))
        self.assertTrue(any("staged licence is for 3.0.17" in p for p in result.problems))

    def test_no_notices_file_fails(self):
        result = release_record.inventory(package(self.folder, notice_text=""))
        self.assertIn("THIRD_PARTY_NOTICES.md is not staged beside the app.", result.problems)

    def test_staging_folder_with_symlinks(self):
        staging = self.folder / "staging"
        for binary in BINARIES:
            (staging / APP / binary).parent.mkdir(parents=True, exist_ok=True)
            (staging / APP / binary).write_bytes(MACHO)
        (staging / APP / "Frameworks/Python").symlink_to("Python.framework/Versions/3.12/Python")
        for licence in LICENCES:
            (staging / licence).write_text("x")
        (staging / "THIRD_PARTY_NOTICES.md").write_text(notices())
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(release_record.main(["inventory", str(staging)]), 0)
            (staging / APP / "Frameworks/libextra.dylib").write_bytes(MACHO)
            self.assertEqual(release_record.main(["inventory", str(staging)]), 1)
        self.assertIn("libextra.dylib", err.getvalue())

    def test_build_runs_the_check_before_the_zip(self):
        script = (ROOT / "packaging/macos/build-foundation.sh").read_text(encoding="utf-8")
        check = script.index('release_record.py inventory "$staging"')
        self.assertLess(script.index('cp "$tcl_license" "$staging/"'), check)
        self.assertLess(check, script.index("/usr/bin/ditto -c -k"))


class RecordTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())

    def test_record_without_a_commit(self):
        path = package(self.folder)
        text, ok = release_record.record(path)
        self.assertTrue(ok)
        self.assertIn("| Finder version (Info.plist) | 0.6.0 |", text)
        self.assertIn(release_record._sha256(path), text)
        self.assertIn("| Build's .sha256 file | absent |", text)
        self.assertIn("**Result: complete.**", text)

    def test_checksum_file_mismatch_is_incomplete(self):
        path = package(self.folder)
        path.with_name(path.name + ".sha256").write_text("0" * 64 + "  " + path.name + "\n")
        text, ok = release_record.record(path)
        self.assertFalse(ok)
        self.assertIn("**does not match**", text)
        self.assertIn("INCOMPLETE, do not distribute", text)

    def test_licences_compared_with_the_commit(self):
        head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True)
        if head.returncode:
            self.skipTest("not a git checkout")
        # The invented licence texts differ from the repository's, so the record must say so.
        text, ok = release_record.record(package(self.folder), {"headSha": head.stdout.strip()})
        self.assertFalse(ok)
        self.assertIn("| `OpenSSL-3.0.16-LICENSE.txt` |", text)
        self.assertIn("| **no** |", text)
        self.assertIn("n/a (from the interpreter)", text)


if __name__ == "__main__":
    unittest.main()
