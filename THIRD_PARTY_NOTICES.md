# Research Collector Foundation third-party notices

The v0.1.0 synthetic proof uses the Python 3.12 standard library. The macOS build stages the CPython license and the matching OpenSSL license alongside the application bundle.

| Component | License | Role |
|---|---|---|
| [CPython 3.12](https://docs.python.org/3.12/license.html) | Python Software Foundation and included historical and third-party notices | Interpreter and standard library |
| [SQLite](https://sqlite.org/copyright.html) | Public domain | Database via Python's sqlite3 module |
| [OpenSSL 3.0.16](https://github.com/openssl/openssl/blob/openssl-3.0.16/LICENSE.txt) | Apache-2.0 | Bundled libraries supplied by the build interpreter |
| [PyInstaller 6.16.0](https://pyinstaller.org/en/v6.16.0/license.html) | GPL v2 with the distribution exception for generated bundles; selected files Apache 2.0 | Build tool and bootloader |
| [PyInstaller Community Hooks 2025.9](https://pypi.org/project/pyinstaller-hooks-contrib/2025.9/) | GPL-2.0-or-later for standard hooks; Apache-2.0 for runtime hooks, per the [upstream license](https://github.com/pyinstaller/pyinstaller-hooks-contrib/blob/master/LICENSE) | Packaging support |
| [altgraph 0.17.4](https://pypi.org/project/altgraph/0.17.4/) | MIT | Build dependency |
| [macholib 1.16.3](https://pypi.org/project/macholib/1.16.3/) | MIT | Build dependency |
| [packaging 25.0](https://pypi.org/project/packaging/25.0/) | Apache-2.0 or BSD | Build dependency |
| [setuptools 80.9.0](https://pypi.org/project/setuptools/80.9.0/) | MIT | Build dependency |

Review the bundled-library inventory before distributing each proof. If the build interpreter changes OpenSSL versions, verify the new version's licence, add its upstream text under `packaging/macos/licenses/`, and update this inventory.
