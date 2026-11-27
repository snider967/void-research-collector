# Research Collector Foundation third-party notices

Research Collector uses only the Python 3.12 standard library at run time. The macOS build bundles the CPython interpreter and its compiled modules, and stages four licence files beside the application bundle: the CPython licence, the matching OpenSSL licence, [the notices for software incorporated in CPython](packaging/macos/licenses/CPython-3.12-incorporated-software.txt) and [the Tcl/Tk licence terms](packaging/macos/licenses/Tcl-Tk-8.6-license.terms.txt). From 0.5.3 the Mac app uses Python's `tkinter` (no window) so that it answers macOS's reopen and quit requests.

| Component | License | Role |
|---|---|---|
| [CPython 3.12](https://docs.python.org/3.12/license.html) | Python Software Foundation and included historical and third-party notices | Interpreter and standard library |
| [SQLite](https://sqlite.org/copyright.html) 3.49.1 | Public domain | Database, compiled into Python's sqlite3 module |
| [Expat](https://github.com/libexpat/libexpat) 2.7.1 | MIT | XML parser compiled into Python's pyexpat module (used by the standard library) |
| libmpdec 2.5.1 | BSD-2-Clause | Decimal arithmetic compiled into Python's decimal module |
| [zlib](https://zlib.net/zlib_license.html) 1.2.11 | zlib | Compression compiled into Python's zlib module (ZIP backups, Word and Excel files) |
| liblzma ([XZ Utils](https://tukaani.org/xz/)) 5.2.3 | Public domain | Compression compiled into Python's lzma module |
| Mersenne Twister, SipHash, dtoa and the other components listed in the notices file | As listed there | Parts of the CPython interpreter |
| [Tcl/Tk 8.6](https://www.tcl-lang.org/software/tcltk/license.html) | Tcl/Tk licence (BSD-style) | Bundled with Python's tkinter; the Mac app's hidden event loop for reopen and quit |
| [OpenSSL 3.0.16](https://github.com/openssl/openssl/blob/openssl-3.0.16/LICENSE.txt) | Apache-2.0 | Bundled libraries supplied by the build interpreter |
| [PyInstaller 6.16.0](https://pyinstaller.org/en/v6.16.0/license.html) | GPL v2 with the distribution exception for generated bundles; selected files Apache 2.0 | Build tool and bootloader |
| [PyInstaller Community Hooks 2025.9](https://pypi.org/project/pyinstaller-hooks-contrib/2025.9/) | GPL-2.0-or-later for standard hooks; Apache-2.0 for runtime hooks, per the [upstream license](https://github.com/pyinstaller/pyinstaller-hooks-contrib/blob/master/LICENSE) | Packaging support |
| [altgraph 0.17.4](https://pypi.org/project/altgraph/0.17.4/) | MIT | Build dependency |
| [macholib 1.16.3](https://pypi.org/project/macholib/1.16.3/) | MIT | Build dependency |
| [packaging 25.0](https://pypi.org/project/packaging/25.0/) | Apache-2.0 or BSD | Build dependency |
| [setuptools 80.9.0](https://pypi.org/project/setuptools/80.9.0/) | MIT | Build dependency |

Versions of the compiled-in libraries were read from the v0.5.1.dev0 package (CPython 3.12.10 from the GitHub macOS runner). The macOS system's own `libedit` and `libbz2` are linked, not bundled. Review the bundled-library inventory before distributing each proof. If the build interpreter changes OpenSSL versions, verify the new version's licence, add its upstream text under `packaging/macos/licenses/`, and update this inventory.
