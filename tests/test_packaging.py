"""The macOS build's helper that writes the app version into Info.plist (runs on Linux too)."""

import importlib.util
from pathlib import Path
import plistlib
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("bundle_version", ROOT / "packaging/macos/bundle_version.py")
bundle_version = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bundle_version)


class BundleVersionTest(unittest.TestCase):
    def test_release_numbers_from_labels(self):
        for label, expected in (("0.5.2.dev0", "0.5.2"), ("0.6.0", "0.6.0"), ("1.0", "1.0"), ("2", "2"),
                                ("0.9.0rc1", "0.9.0"), ("1.0.0.post1", "1.0.0")):
            self.assertEqual(bundle_version.bundle_version(label), expected, label)
        for bad in ("", "v1.0", "1.0.0.0", "0.5.2 dev", "0.5.2;rm", "1..2", "0.5.2.dev0\n"):
            with self.assertRaises(ValueError, msg=bad):
                bundle_version.bundle_version(bad)

    def test_current_version_has_a_bundle_version(self):
        label = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        self.assertRegex(bundle_version.bundle_version(label), r"^[0-9]+(\.[0-9]+){0,2}$")

    def test_writes_both_keys_and_keeps_the_rest(self):
        with tempfile.TemporaryDirectory() as folder:
            plist = Path(folder) / "Info.plist"
            # PyInstaller's plist sets the short version to 0.0.0 and may omit CFBundleVersion.
            plist.write_bytes(plistlib.dumps({"CFBundleIdentifier": "org.researchcollector.foundation",
                                              "CFBundleShortVersionString": "0.0.0"}))
            self.assertEqual(bundle_version.set_bundle_version(plist, "0.5.2.dev0"), "0.5.2")
            info = plistlib.loads(plist.read_bytes())
            self.assertEqual(info, {"CFBundleIdentifier": "org.researchcollector.foundation",
                                    "CFBundleShortVersionString": "0.5.2", "CFBundleVersion": "0.5.2"})
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["Info.plist"])


class NoticesTest(unittest.TestCase):
    def test_build_stages_every_licence_file(self):
        script = (ROOT / "packaging/macos/build-foundation.sh").read_text(encoding="utf-8")
        self.assertIn('cp THIRD_PARTY_NOTICES.md "$staging/"', script)
        self.assertIn('cp "$python_license" "$staging/CPython-LICENSE.txt"', script)
        self.assertIn('cp "$openssl_license" "$staging/"', script)
        for licence in (ROOT / "packaging/macos/licenses").iterdir():
            if not licence.name.startswith("OpenSSL-"):
                self.assertIn(f"packaging/macos/licenses/{licence.name}", script, licence.name)
        self.assertIn('cp "$tcl_license" "$staging/Tcl-Tk-license.txt"', script)
        self.assertLess(script.index("bundle_version.py"), script.index("codesign --force"))
        self.assertLess(script.index("codesign --force"), script.index("codesign --verify"))

    def test_build_bundles_tk_and_checks_reopen_on_the_mac(self):
        script = (ROOT / "packaging/macos/build-foundation.sh").read_text(encoding="utf-8")
        self.assertIn("--hidden-import tkinter", script)
        self.assertIn("did not answer a reopen request", script)
        # The live check runs on the signed app, before it is staged and zipped.
        self.assertLess(script.index("codesign --verify --deep --strict --verbose=2"), script.index("wait_for_opens 1"))
        self.assertLess(script.index("wait_for_opens 2"), script.index('staging="$build_dir/staging"'))
        self.assertIn("Tcl/Tk", (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8"))

    def test_incorporated_notices_cover_the_compiled_in_libraries(self):
        notices = (ROOT / "packaging/macos/licenses/CPython-3.12-incorporated-software.txt").read_text(encoding="utf-8")
        for section in ("Mersenne Twister", "SipHash24", "strtod and dtoa", "expat", "zlib", "libmpdec"):
            self.assertRegex(notices, rf"(?m)^{section}\n-+$", section)
        inventory = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("CPython-3.12-incorporated-software.txt", inventory)


if __name__ == "__main__":
    unittest.main()
