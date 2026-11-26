"""Write the app version into the built bundle's Info.plist, so Finder shows it.

PyInstaller leaves CFBundleShortVersionString at 0.0.0. Apple expects up to three
numbers there, so the bundle carries the release numbers (0.5.2 for 0.5.2.dev0);
the full label stays in the ZIP name and the app's sidebar.

Usage: python3.12 bundle_version.py PATH_TO_Info.plist VERSION
Standard library only, so it runs on Linux for tests and on the macOS build host.
"""

import plistlib
import re
import sys
from pathlib import Path

LABEL = re.compile(r"([0-9]+(?:\.[0-9]+){0,2})(?:(?:\.?(?:dev|a|b|rc)[0-9]*)|\.post[0-9]+)?")


def bundle_version(label: str) -> str:
    """Return the numeric release part of a version label, or raise ValueError."""
    match = LABEL.fullmatch(label)
    if not match:
        raise ValueError(f"cannot derive a bundle version from {label!r}")
    return match.group(1)


def set_bundle_version(plist: Path, label: str) -> str:
    version = bundle_version(label)
    with plist.open("rb") as handle:
        info = plistlib.load(handle)
    info["CFBundleShortVersionString"] = version
    info["CFBundleVersion"] = version
    temporary = plist.with_suffix(".tmp")
    with temporary.open("wb") as handle:
        plistlib.dump(info, handle)
    temporary.replace(plist)
    return version


if __name__ == "__main__":
    print(set_bundle_version(Path(sys.argv[1]), sys.argv[2]))
