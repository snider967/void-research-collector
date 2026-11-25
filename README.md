# Research Collector

Research Collector is a local research application in development. Its intended workflow covers article discovery, screening, and reporting. The current development build is **v0.2.0.dev0**. It adds an offline collection rehearsal with synthetic records and a durable SQLite checkpoint.

## Current status

| Area | Status |
|---|---|
| Local proof | Starts a browser interface on numeric localhost without hostname resolution, shows the synthetic foundation record and a collection test with start, process next page, pause, resume and cancel controls. |
| Publisher collection | Disabled. Route-specific permissions and coverage still need validation. |
| macOS ARM64 | The first native VM build passed all eight tests and produced a signed ARM64 bundle. The verified foundation package passed installation, launch, and quit on the target M4 Mac running macOS Tahoe 26.6.2. |

## Develop and test on Linux

Use Python 3.12. The development build uses the Python standard library.

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3.12 -m unittest discover -s tests -v
```

Set `RC_REQUIRE_LOOPBACK=1` to make the live HTTP smoke test mandatory. Run it on a host that permits localhost TCP. Launch the synthetic development app with the following command.

```bash
PYTHONPATH=src python3.12 -m research_collector
```

The launcher opens your browser and stores the proof database in a separate user data directory. In **Collection test**, start a run and process one page at a time. You can pause and reopen the app to verify the saved checkpoint. Use **Quit Research Collector** in the browser to stop the local server.

The v0.1.0 strict Linux suite passed all nine tests on November 24, 2026. On November 25, the 14-test v0.2.0 development suite passed in full, including the strict live localhost test, on a Linux host that permits TCP sockets. Hosts that deny localhost TCP skip that one test unless `RC_REQUIRE_LOOPBACK=1` is set.

## Common Crawl feasibility tools

[The range planner](tools/plan_cdxj_ranges.py) reads a local ZipNum summary and selects the compressed CDXJ index blocks for one URL key. [The capture checker](tools/check_cdxj_capture.py) checks downloaded blocks for one literal URL and reports capture timestamps and HTTP status. Both are offline developer tools. Run either with `python3.12 PATH_TO_TOOL --help`. The static pilot read live index blocks from two 2023 snapshots and found no match for the first reference URL in the blocks checked. A block-scoped result cannot establish publisher coverage.

## Build the macOS proof

The [Foundation macOS ARM64 workflow](.github/workflows/foundation-macos.yml) runs on GitHub's hosted Apple Silicon VM. It runs the strict test suite, builds the app archive, checks ARM64 architecture and signing, and uploads the versioned ZIP and its SHA-256 checksum as a private workflow artifact. The v0.2.0 build has yet to run on native ARM64.

The workflow runs manually from the default branch. Before setting `FOUNDATION_ZERO_OVERAGE_VERIFIED` to `true` and dispatching a build, verify the remaining included allowance and zero-overage protections for Actions compute and artifact storage. Recheck both before each run. A successful VM build still needs an installation, launch, and quit check on the target Mac.

The [first successful build](https://github.com/snider967/void-research-collector/actions/runs/45432109179) includes a private artifact with the app ZIP and its SHA-256 checksum. Workflow artifacts expire after three days.

The first archive's OpenSSL licence is available [separately](packaging/macos/licenses/OpenSSL-3.0.16-LICENSE.txt). Future builds stage the matching licence alongside the app. If the build interpreter changes OpenSSL versions, update the notice inventory and add the matching upstream licence before packaging.

## Cost policy

The project defaults to **$0 in charges** across development, hosting, packaging, distribution, and everyday use. Prefer local and free, open-source tooling and minimize use of metered services. Any exception requires explicit advance approval of what will be charged, the maximum amount and currency, and any recurring commitment.

Research records, original client planning materials, and credentials stay outside this repository. See [third-party notices](THIRD_PARTY_NOTICES.md) for the current dependency inventory.
