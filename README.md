# Research Collector

Research Collector is a local research application in development. Its intended workflow covers article discovery, screening, and reporting. This repository currently contains the **v0.1.0 foundation proof**, which uses a synthetic record to verify the local SQLite database, browser interface, and application lifecycle.

## Current status

| Area | Status |
|---|---|
| Local proof | Starts a browser interface on numeric localhost without hostname resolution, reads the synthetic record from SQLite, and provides a Quit button. |
| Publisher collection | Disabled. Route-specific permissions and coverage still need validation. |
| macOS ARM64 | The first native VM build passed all eight tests and produced a signed ARM64 bundle. Independent installation, launch, and quit on the target M4 Mac are pending. |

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

The strict Linux suite passed all nine tests, including live localhost HTTP, on November 24, 2026.

## Common Crawl feasibility tools

[The range planner](tools/plan_cdxj_ranges.py) reads a local ZipNum summary and selects the compressed CDXJ index blocks for one URL key. [The capture checker](tools/check_cdxj_capture.py) checks downloaded blocks for one literal URL and reports capture timestamps and HTTP status. Both are offline developer tools. Run either with `python3.12 PATH_TO_TOOL --help`. The static pilot has synthetic verification and still needs a real index block. A block-scoped result cannot establish publisher coverage.

## Build the macOS proof

The [Foundation macOS ARM64 workflow](.github/workflows/foundation-macos.yml) runs on GitHub's hosted Apple Silicon VM. It runs the strict test suite, builds the app archive, checks ARM64 architecture and signing, and uploads the ZIP and its SHA-256 checksum as a private workflow artifact.

The workflow runs manually from the default branch. Before setting `FOUNDATION_ZERO_OVERAGE_VERIFIED` to `true` and dispatching a build, verify the remaining included allowance and zero-overage protections for Actions compute and artifact storage. Recheck both before each run. A successful VM build still needs an installation, launch, and quit check on the target Mac.

The [first successful build](https://github.com/snider967/void-research-collector/actions/runs/45432109179) includes a private artifact with the app ZIP and its SHA-256 checksum. Workflow artifacts expire after three days.

The first archive's OpenSSL licence is available [separately](packaging/macos/licenses/OpenSSL-3.0.16-LICENSE.txt). Future builds stage the matching licence alongside the app. If the build interpreter changes OpenSSL versions, update the notice inventory and add the matching upstream licence before packaging.

## Cost policy

The project defaults to **$0 in charges** across development, hosting, packaging, distribution, and everyday use. Prefer local and free, open-source tooling and minimize use of metered services. Any exception requires explicit advance approval of what will be charged, the maximum amount and currency, and any recurring commitment.

Research records, original client planning materials, and credentials stay outside this repository. See [third-party notices](THIRD_PARTY_NOTICES.md) for the current dependency inventory.
