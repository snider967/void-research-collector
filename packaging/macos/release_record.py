"""Release record and bundled-library notice check for the macOS package.

  python3.12 packaging/macos/release_record.py inventory PATH
      PATH is the staging folder (during the build) or a package ZIP. Lists every
      Mach-O binary in the bundle, maps it to a component, and fails (exit 1) when a
      binary belongs to no known component, a component has no row in
      THIRD_PARTY_NOTICES.md, or its licence file is not staged beside the app.
      The macOS build runs this before it makes the ZIP.

  python3.12 packaging/macos/release_record.py record (--run RUN_ID | --package ZIP) [--out FILE]
      Writes one Markdown release record: commit, version, workflow run, artifact
      digest, package SHA-256 (checked against the build's .sha256 file), Finder
      version, the staged licence files compared with the repository at that commit,
      and the bundle inventory. --run downloads the run's artifact with `gh` into a
      temporary folder (no research data is involved; the package is synthetic).

Standard library only; runs on Linux and on the macOS build host.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import plistlib
import re
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MACHO = {b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xfe\xed\xfa\xcf", b"\xbe\xba\xfe\xca"}
APP_SUFFIX = ".app/Contents/"


@dataclass(frozen=True)
class Component:
    name: str          # as it appears in THIRD_PARTY_NOTICES.md
    licences: tuple    # glob patterns of licence files staged beside the app
    versioned: bool = False  # the version in the licence file name must appear in the notices


CPYTHON = Component("CPython 3.12", ("CPython-LICENSE.txt", "CPython-3.12-incorporated-software.txt"))
OPENSSL = Component("OpenSSL", ("OpenSSL-*-LICENSE.txt",), versioned=True)
TCLTK = Component("Tcl/Tk", ("Tcl-Tk-*-license.terms.txt",), versioned=True)
PYINSTALLER = Component("PyInstaller", ())
COMPILED_IN = {  # libraries compiled into CPython's extension modules
    "SQLite": CPYTHON, "Expat": CPYTHON, "libmpdec": CPYTHON, "zlib": CPYTHON, "liblzma": CPYTHON,
}
COMPONENTS = {c.name: c for c in (CPYTHON, OPENSSL, TCLTK, PYINSTALLER)} | {
    n: Component(n, CPYTHON.licences) for n in COMPILED_IN}

# (pattern relative to Contents/, components). First match wins.
RULES = (
    ("MacOS/*", ("PyInstaller",)),  # the PyInstaller bootloader
    ("Frameworks/Python.framework/Versions/*/Python", ("CPython 3.12",)),
    ("Frameworks/libssl.*.dylib", ("OpenSSL",)),
    ("Frameworks/libcrypto.*.dylib", ("OpenSSL",)),
    ("Frameworks/libtcl*.dylib", ("Tcl/Tk",)),
    ("Frameworks/libtk*.dylib", ("Tcl/Tk",)),
    ("Frameworks/python3__dot__12/lib-dynload/_sqlite3.*.so", ("CPython 3.12", "SQLite")),
    ("Frameworks/python3__dot__12/lib-dynload/pyexpat.*.so", ("CPython 3.12", "Expat")),
    ("Frameworks/python3__dot__12/lib-dynload/_decimal.*.so", ("CPython 3.12", "libmpdec")),
    ("Frameworks/python3__dot__12/lib-dynload/zlib.*.so", ("CPython 3.12", "zlib")),
    ("Frameworks/python3__dot__12/lib-dynload/_lzma.*.so", ("CPython 3.12", "liblzma")),
    ("Frameworks/python3__dot__12/lib-dynload/_ssl.*.so", ("CPython 3.12", "OpenSSL")),
    ("Frameworks/python3__dot__12/lib-dynload/_hashlib.*.so", ("CPython 3.12", "OpenSSL")),
    ("Frameworks/python3__dot__12/lib-dynload/_tkinter.*.so", ("CPython 3.12", "Tcl/Tk")),
    ("Frameworks/python3__dot__12/lib-dynload/*.cpython-312-darwin.so", ("CPython 3.12",)),
)


@dataclass
class Inventory:
    binaries: dict = field(default_factory=dict)   # path -> components
    unknown: list = field(default_factory=list)
    licences: dict = field(default_factory=dict)   # top-level file name -> SHA-256
    problems: list = field(default_factory=list)

    @property
    def by_component(self) -> dict:
        out: dict = {}
        for path, names in self.binaries.items():
            for n in names:
                out.setdefault(n, []).append(path)
        return dict(sorted(out.items()))


def _members(path: Path):
    """Yield (relative path, first bytes reader, full bytes reader) for regular files only."""
    if path.is_dir():
        for p in sorted(path.rglob("*")):
            if p.is_file() and not p.is_symlink():
                yield p.relative_to(path).as_posix(), p.read_bytes
    else:
        archive = zipfile.ZipFile(path)
        for info in archive.infolist():
            if info.is_dir() or (info.external_attr >> 16) & 0o170000 == 0o120000:
                continue  # folders and symbolic links (framework aliases)
            yield info.filename, (lambda i=info: archive.read(i))


def _classify(inner: str) -> tuple | None:
    # fnmatch's * also matches "/", so a rule only applies at its own folder depth.
    for pattern, names in RULES:
        if pattern.count("/") == inner.count("/") and fnmatch.fnmatchcase(inner, pattern):
            return names
    return None


def inventory(path: Path, notices: str | None = None) -> Inventory:
    result = Inventory()
    for name, read in _members(path):
        if "/" not in name:
            result.licences[name] = hashlib.sha256(read()).hexdigest()
            continue
        data = read()
        if data[:4] not in MACHO:
            continue
        inner = name.split(APP_SUFFIX, 1)[1] if APP_SUFFIX in name else name
        names = _classify(inner)
        if names is None:
            result.unknown.append(name)
        else:
            result.binaries[name] = names
    if notices is None:
        notices = result_notices(path, result)
    _check(result, notices)
    return result


def result_notices(path: Path, result: Inventory) -> str:
    if path.is_dir() and (path / "THIRD_PARTY_NOTICES.md").is_file():
        return (path / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    if not path.is_dir():
        with zipfile.ZipFile(path) as archive:
            if "THIRD_PARTY_NOTICES.md" in archive.namelist():
                return archive.read("THIRD_PARTY_NOTICES.md").decode("utf-8")
    return ""


def _check(result: Inventory, notices: str) -> None:
    if not notices:
        result.problems.append("THIRD_PARTY_NOTICES.md is not staged beside the app.")
    if not result.binaries:
        result.problems.append("No binaries were found: this is not a built package.")
    for path in result.unknown:
        result.problems.append(f"{path} is a bundled binary with no known component; add a notice and a rule.")
    rows = [line for line in notices.splitlines() if line.startswith("|")]
    for name in result.by_component:
        component = COMPONENTS[name]
        row = next((r for r in rows if name in r), None)
        if row is None:
            result.problems.append(f"{name} is bundled but has no row in THIRD_PARTY_NOTICES.md.")
        for pattern in component.licences:
            staged = [f for f in result.licences if fnmatch.fnmatchcase(f, pattern)]
            if not staged:
                result.problems.append(f"{name}: no licence file matching {pattern} is staged beside the app.")
            elif component.versioned and row is not None:
                version = re.search(r"([0-9]+(?:\.[0-9]+)+)", staged[0]).group(1)
                if version not in row:
                    result.problems.append(f"{name}: the staged licence is for {version}, the notices row says "
                                           f"otherwise; update THIRD_PARTY_NOTICES.md.")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def _git(*args: str) -> str | None:
    done = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True)
    return done.stdout.decode("utf-8") if done.returncode == 0 else None


def record(package: Path, run: dict | None = None, artifact: dict | None = None) -> tuple[str, bool]:
    """Return (Markdown, ok)."""
    ok = True
    lines = [f"# Release record: {package.name}", "",
             f"Made {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')} by `packaging/macos/release_record.py`.", ""]
    match = re.fullmatch(r"Research-Collector-Foundation-(.+)-arm64\.zip", package.name)
    version = match.group(1) if match else "unknown"
    sha = _sha256(package)
    expected_file = package.with_name(package.name + ".sha256")
    expected = expected_file.read_text().split()[0] if expected_file.exists() else None
    with zipfile.ZipFile(package) as archive:
        plists = [n for n in archive.namelist() if n.endswith(".app/Contents/Info.plist")]
        info = plistlib.loads(archive.read(plists[0])) if plists else {}
    commit = (run or {}).get("headSha")
    rows = [("Version (ZIP name)", version),
            ("Finder version (Info.plist)", info.get("CFBundleShortVersionString", "missing")),
            ("Bundle identifier", info.get("CFBundleIdentifier", "missing")),
            ("Package SHA-256", f"`{sha}`"), ("Package size", f"{package.stat().st_size:,} bytes"),
            ("Build's .sha256 file", "matches" if expected == sha else ("**does not match**" if expected else "absent"))]
    if expected and expected != sha:
        ok = False
    if run and "url" in run:
        rows += [("Workflow run", f"[{run['databaseId']}]({run['url']}) ({run['conclusion']}, {run['createdAt']})"),
]
        ok &= run["conclusion"] == "success"
    if commit:
        rows.append(("Commit", f"`{commit}`"))
    if artifact:
        rows += [("Artifact", f"`{artifact['name']}`, {artifact['size_in_bytes']:,} bytes"),
                 ("Artifact digest", f"`{artifact['digest']}`"), ("Artifact expires", artifact["expires_at"])]
    if commit:
        at_commit = _git("show", f"{commit}:pyproject.toml")
        source_version = re.search(r'(?m)^version = "([^"]+)"', at_commit).group(1) if at_commit else None
        rows.append(("Version at that commit", source_version or "**commit not in the local repository**"))
        ok &= source_version == version
    lines += ["| Item | Value |", "|---|---|", *(f"| {k} | {v} |" for k, v in rows), ""]

    result = inventory(package)
    lines += ["## Licence files beside the app", "", "| File | SHA-256 | Same as the repository |", "|---|---|---|"]
    repo_paths = {"THIRD_PARTY_NOTICES.md": "THIRD_PARTY_NOTICES.md"}
    for name, digest in sorted(result.licences.items()):
        path = repo_paths.get(name, f"packaging/macos/licenses/{name}")
        same = "n/a (from the interpreter)" if name == "CPython-LICENSE.txt" else "no commit given"
        if commit and name != "CPython-LICENSE.txt":
            text = subprocess.run(["git", "-C", str(ROOT), "show", f"{commit}:{path}"], capture_output=True).stdout
            same = "yes" if text and hashlib.sha256(text).hexdigest() == digest else "**no**"
            ok &= same == "yes"
        lines.append(f"| `{name}` | `{digest[:16]}…` | {same} |")
    lines += ["", "## Bundled binaries by component", "", "| Component | Binaries | Examples |", "|---|---|---|"]
    for name, paths in result.by_component.items():
        short = ", ".join(f"`{p.rsplit('/', 1)[1]}`" for p in paths[:3]) + (" …" if len(paths) > 3 else "")
        lines.append(f"| {name} | {len(paths)} | {short} |")
    lines += ["", "## Notice check", ""]
    lines += [f"- **Problem:** {p}" for p in result.problems] or ["Every bundled binary maps to a component with a "
                                                                  "notices row and a staged licence file."]
    ok &= not result.problems
    lines += ["", f"**Result: {'complete' if ok else 'INCOMPLETE, do not distribute'}.**", ""]
    return "\n".join(lines), ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory")
    inv.add_argument("path", type=Path)
    inv.add_argument("--json", type=Path, help="also write the inventory here")
    rec = sub.add_parser("record")
    source = rec.add_mutually_exclusive_group(required=True)
    source.add_argument("--run", help="GitHub Actions run ID (downloads its artifact with gh)")
    source.add_argument("--package", type=Path, help="a package ZIP already on disk")
    rec.add_argument("--commit", help="with --package: the commit it was built from")
    rec.add_argument("--out", type=Path)
    args = parser.parse_args(argv)

    if args.command == "inventory":
        result = inventory(args.path)
        for name, paths in result.by_component.items():
            print(f"{name}: {len(paths)} binaries")
        for problem in result.problems:
            print(f"PROBLEM: {problem}", file=sys.stderr)
        if args.json:
            args.json.write_text(json.dumps({"binaries": result.binaries, "licences": result.licences,
                                             "problems": result.problems}, indent=1, sort_keys=True))
        print("Notice check passed." if not result.problems else "Notice check FAILED.")
        return 1 if result.problems else 0

    run = artifact = None
    with tempfile.TemporaryDirectory() as folder:
        package = args.package
        if args.run:
            run = json.loads(_gh("run", "view", args.run, "--json", "databaseId,headSha,conclusion,url,createdAt"))
            repo = re.search(r"github\.com/([^/]+/[^/]+)/actions", run["url"]).group(1)
            artifacts = json.loads(_gh("api", f"repos/{repo}/actions/runs/{args.run}/artifacts"))["artifacts"]
            artifact = next((a for a in artifacts if not a["expired"]), None)
            if artifact is None:
                print("The run has no unexpired artifact.", file=sys.stderr)
                return 1
            _gh("run", "download", args.run, "-n", artifact["name"], "-D", folder)
            package = next(Path(folder).glob("Research-Collector-Foundation-*-arm64.zip"))
        if args.commit and not run:
            run = {"headSha": args.commit}
        text, ok = record(package, run, artifact)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
