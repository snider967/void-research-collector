#!/usr/bin/env bash
set -euo pipefail

if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
  printf '%s\n' 'Run this build on a native Apple Silicon macOS host.' >&2
  exit 1
fi

cd "$(dirname "$0")/../.."
python3.12 -c 'import platform, sqlite3, sys; assert platform.machine() == "arm64"; print(sys.version, sqlite3.sqlite_version)'
build_dir="$(mktemp -d)"
trap 'rm -rf -- "$build_dir"' EXIT
python3.12 -m venv "$build_dir/venv"
python="$build_dir/venv/bin/python"
python_license="$("$python" -c 'from pathlib import Path; import sysconfig; print(Path(sysconfig.get_path("stdlib")) / "LICENSE.txt")')"
if [[ ! -r "$python_license" ]]; then
  printf 'CPython license missing at %s\n' "$python_license" >&2
  exit 1
fi

# OpenSSL 3 encodes its patch release in the fourth field of OPENSSL_VERSION_INFO,
# so 3.0.16 is (3, 0, 0, 16, 0). Older releases are not expected here.
openssl_version="$("$python" -c 'import ssl; v = ssl.OPENSSL_VERSION_INFO; assert v[0] >= 3, ssl.OPENSSL_VERSION; print(f"{v[0]}.{v[1]}.{v[3]}")')"
openssl_license="packaging/macos/licenses/OpenSSL-${openssl_version}-LICENSE.txt"
if [[ ! -r "$openssl_license" ]]; then
  printf 'OpenSSL %s license missing at %s\n' "$openssl_version" "$openssl_license" >&2
  exit 1
fi

"$python" -m pip install --only-binary=:all: --require-hashes -r packaging/macos/requirements-build.lock
"$python" -m pip check
RC_REQUIRE_LOOPBACK=1 PYTHONPATH=src "$python" -m unittest discover -s tests -v

version="$("$python" -c 'import tomllib; from pathlib import Path; print(tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])')"
artifact_dir="$build_dir/artifact"
app_name='Research Collector Foundation'
"$python" -m PyInstaller --noconfirm --windowed --onedir --target-architecture arm64 \
  --name "$app_name" --osx-bundle-identifier org.researchcollector.foundation \
  --paths src --specpath "$build_dir" --workpath "$build_dir/build" \
  --distpath "$artifact_dir" src/research_collector/__main__.py
app="$artifact_dir/$app_name.app"
plist="$app/Contents/Info.plist"
# Finder shows CFBundleShortVersionString; PyInstaller leaves it at 0.0.0.
bundle_version="$("$python" packaging/macos/bundle_version.py "$plist" "$version")"
# Editing Info.plist invalidates PyInstaller's ad hoc signature, so sign again the same way.
/usr/bin/codesign --force --deep --sign - "$app"
[[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$plist")" == "$bundle_version" ]]
printf 'Bundle version %s (app %s)\n' "$bundle_version" "$version"
/usr/bin/lipo -archs "$app/Contents/MacOS/$app_name" | /usr/bin/grep -x arm64
/usr/bin/codesign --verify --deep --strict --verbose=2 "$app"
staging="$build_dir/staging"
mkdir -p "$staging" dist
/usr/bin/ditto "$app" "$staging/$app_name.app"
cp THIRD_PARTY_NOTICES.md "$staging/"
cp "$python_license" "$staging/CPython-LICENSE.txt"
cp "$openssl_license" "$staging/"
cp packaging/macos/licenses/CPython-3.12-incorporated-software.txt "$staging/"
zip_name="Research-Collector-Foundation-${version}-arm64.zip"
/usr/bin/ditto -c -k --sequesterRsrc "$staging" "$build_dir/$zip_name"
mv "$build_dir/$zip_name" "dist/$zip_name"
(cd dist && /usr/bin/shasum -a 256 "$zip_name" > "$zip_name.sha256")
