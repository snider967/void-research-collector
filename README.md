# Research Collector

Research Collector is a local research application in development. Its intended workflow covers article discovery, screening, and reporting. This repository currently contains the **v0.1.0 foundation proof**, which uses a synthetic record to verify the local SQLite database, browser interface, and application lifecycle.

## Current status

| Area | Status |
|---|---|
| Local proof | Starts a loopback-only browser interface, reads the synthetic record from SQLite, and provides a Quit button. |
| Publisher collection | Disabled. Route-specific permissions and coverage still need validation. |
| macOS ARM64 | A manual build workflow is available. Native packaging and independent installation on the target M4 Mac are pending. |

## Develop and test on Linux

Use Python 3.12. The foundation proof's runtime uses the standard library.

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3.12 -m unittest discover -s tests -v
```

Set `RC_REQUIRE_LOOPBACK=1` to make the live HTTP smoke test mandatory. Run it on a host that permits localhost TCP. To launch the synthetic proof locally:

```bash
PYTHONPATH=src python3.12 -m research_collector
```

The launcher opens your browser and stores the proof database in a separate user data directory. Use **Quit Research Collector** in the browser to stop the local server.

## Build the macOS proof

The [Foundation macOS ARM64 workflow](.github/workflows/foundation-macos.yml) runs on GitHub's hosted Apple Silicon VM. It runs the strict test suite, builds the app archive, checks ARM64 architecture and signing, and uploads the ZIP and its SHA-256 checksum as a private workflow artifact.

The workflow runs manually from the default branch. The repository owner must verify that the account has included Actions usage available and that overage is blocked before setting `FOUNDATION_ZERO_OVERAGE_VERIFIED` to `true` and dispatching the build. A successful VM build still needs an installation, launch, and quit check on the target Mac.

Research records, original client planning materials, and credentials stay outside this repository. See [third-party notices](THIRD_PARTY_NOTICES.md) for the current dependency inventory.
