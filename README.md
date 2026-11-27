# Research Collector

Research Collector is a local research application in development. Its intended workflow covers article discovery, screening, and reporting. The current development build is **v0.5.3.dev0** (database schema 7; schema 7 adds indexes only, for speed with large collections). It is designed for Safari and also supports Firefox and Google Chrome. It adds an offline collection rehearsal and the collection model behind it: durable retrying jobs, route-specific permissions enforced where operations run, article identity, retrieval states, queued retrieval jobs, manual link entry and coverage reporting. It also checks an independently compiled reference list, which is used to measure how many known articles discovery finds. It also includes the first part of the research engine: versioned study criteria, keyword matching with evidence, language and date checks, word counts, duplicate detection and both human screening stages. Nothing is excluded automatically. All of it uses synthetic records. The browser interface has eleven pages with a grouped sidebar: Overview, Collect, Screen, Duplicates, Library, Reports, Reference list, Sources, Backups, Settings and Help. Collect adds links one at a time or many at once (with a check before saving) and runs retrieval jobs. Screen runs the automated checks and covers both screening stages, with highlighted text, reasons, undo, notes, decision history, revision comparison and keyboard shortcuts. Duplicates resolves possible copies. Reports makes the Word table and the Excel or CSV research log, checks finalization and makes immutable corpus snapshots with a permission-gated corpus export. Backups makes verified ZIP backups and restores them safely. On a Mac, the app answers the Dock and Finder: clicking it while it runs opens its page again, and Quit from the Dock stops it cleanly (it uses Python's built-in Tk for this, with no window). It follows the system's light or dark appearance and uses no scripts.

## Current status

| Area | Status |
|---|---|
| Local proof | Starts a browser interface on numeric localhost without hostname resolution. **Overview** shows counts and what can be done now. **Collect** has an article link form, bulk link import from a CSV file or pasted links with a line-by-line preview, retrieval job controls (offline sample source only) and a collection test. **Screen** checks articles and holds the initial and full-text queues, each article with highlighted terms, automated reasons, include, defer, exclude with a reason, undo, the publication date, a note and history. **Reference list** checks a list with problems by row and found or missed counts by outlet and year. **Sources** shows routes, permissions and study-month coverage. **Duplicates** confirms or rejects possible copies, chooses a group's representative and removes an article from a group. **Library** searches and filters every saved article. **Reports** shows reconciled outlet totals, downloads the Word table and the research log, runs the finalization checks and makes snapshots. **Backups** makes, verifies, downloads, restores and deletes backups. **Settings** has the opt-in daily pass, automatic backups and the criteria. Uploaded files are read in memory and not stored. Error pages are full pages in plain language. |
| Data safety | A verified backup is made before any database upgrade, once a day while the app is open (can be turned off), on request and before every restore. Restore checks the file, keeps a copy of the current data and never reuses an ID. Nothing runs while the app is closed. |
| Publisher collection | Disabled. The researcher may save links they enter by hand. Every other publisher permission is unknown, the database refuses to permit any internet route in this build, and no network adapter exists. |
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

The launcher opens your browser and stores the proof database in a separate user data directory, with backups in its `backups` folder. On the **Collect** page, in **Collection test**, start a run and process one page at a time. You can pause and reopen the app to verify the saved checkpoint. Use **Quit Research Collector** in the sidebar, or Quit from the app's Dock icon on a Mac, to stop the local server.

On November 27, 2026, the 207-test suite passed in full on Linux (it adds tests for the Mac app shell, the catch-up note after a relaunch and backup counts of old databases); on November 26 the 197-test suite passed, including the strict live localhost test. It includes tests that check the faster queue, log, search and keyword-matching code against the original per-article rules, a request-forgery matrix over every form route, the macOS packaging helper, and the Common Crawl tools in `tools/`. Line coverage measured with the standard library's `trace` module was 93.7% of the app's executable lines. Hosts that deny localhost TCP skip that one test unless `RC_REQUIRE_LOOPBACK=1` is set. The Word and Excel files were checked by opening them in LibreOffice and openpyxl, which are not app dependencies.

A filled reference list is research data and stays out of this repository; `.csv` files are git-ignored. The app offers the blank template on the **Reference list** page, and `research_collector.reference.template_csv()` returns the same header row.

## Supported browsers

The app is designed for **Safari** and also supports **Firefox** and **Google Chrome**. The pages use no scripts, and the forms and downloads are plain HTML, so the three behave the same. On November 26, 2026, a scripted check drove the whole workflow on invented data in each engine on Linux: links, the CSV and pasted link checks, the collection test, the reference list, both screening stages with undo, notes, dates and a keyboard shortcut, revision comparison, duplicates, library search and filters, every report and snapshot download, backup, download, restore and delete, settings, the error page and quit. It passed in WebKitGTK 2.52 (Safari's engine family; the keyboard step is not scriptable there), Firefox 160, Chromium 157 and Google Chrome 158. Real Safari on a Mac is still to be checked on the target Mac. The Help page has a Browsers section with download and keyboard notes for each.

## Common Crawl feasibility tools

[The range planner](tools/plan_cdxj_ranges.py) reads a local ZipNum summary and selects the compressed CDXJ index blocks for one URL key. [The capture checker](tools/check_cdxj_capture.py) checks downloaded blocks for one literal URL and reports capture timestamps and HTTP status. Both are offline developer tools. [The reference-list probe](tools/probe_reference_list.py) checks every link in a reference list against one crawl's index: by default it only plans, with no network access, and prints the worst-case transfer; `--live` reads within fixed request and byte budgets. Run any of them with `python3.12 PATH_TO_TOOL --help`. The static pilot read live index blocks from two 2023 snapshots and found no match for the first reference URL in the blocks checked. A block-scoped result cannot establish publisher coverage.

## Build the macOS proof

The [Foundation macOS ARM64 workflow](.github/workflows/foundation-macos.yml) runs on GitHub's hosted Apple Silicon VM. It runs the strict test suite, builds the app archive, checks ARM64 architecture and signing, and uploads the versioned ZIP and its SHA-256 checksum as a private workflow artifact. The v0.2.0.dev0 build passed all 70 tests on native ARM64 on November 25, 2026. Its target-Mac check was skipped in favour of v0.3.0.dev0. Its first build passed all 134 tests on native ARM64 on November 25 and was sent for the target-Mac check. The redesigned pages and screening screens passed all 142 tests on native ARM64 on November 26. The reports, backups, schedule and workspace pages passed all 177 tests on native ARM64 as v0.5.0.dev0. The performance work passed all 181 tests on native ARM64 on November 26 as v0.5.1.dev0. v0.5.2.dev0 passed all 197 tests on native ARM64 and was tested on the target Mac in Safari. From v0.5.3.dev0 the build also opens the built app on the runner, asks the running app to reopen and then quits it, and fails if the app does not answer. The app shows its version in the sidebar, and builds from v0.5.2.dev0 on set the version Finder shows (the numbers only, for example 0.5.2).

The workflow runs manually from the default branch. Before setting `FOUNDATION_ZERO_OVERAGE_VERIFIED` to `true` and dispatching a build, verify the remaining included allowance and zero-overage protections for Actions compute and artifact storage. Recheck both before each run. A successful VM build still needs an installation, launch, and quit check on the target Mac.

The [first successful build](https://github.com/snider967/void-research-collector/actions/runs/45432109179) includes a private artifact with the app ZIP and its SHA-256 checksum. Workflow artifacts expire after three days.

The first archive's OpenSSL licence is available [separately](packaging/macos/licenses/OpenSSL-3.0.16-LICENSE.txt). Future builds stage the matching licence alongside the app. If the build interpreter changes OpenSSL versions, update the notice inventory and add the matching upstream licence before packaging.

## Cost policy

The project defaults to **$0 in charges** across development, hosting, packaging, distribution, and everyday use. Prefer local and free, open-source tooling and minimize use of metered services. Any exception requires explicit advance approval of what will be charged, the maximum amount and currency, and any recurring commitment.

Research records, original client planning materials, and credentials stay outside this repository. See [third-party notices](THIRD_PARTY_NOTICES.md) for the current dependency inventory.
