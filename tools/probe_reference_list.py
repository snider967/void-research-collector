"""Check every link in a reference list against one Common Crawl index, with bounded reads.

Extends the one-URL pilot (probe_cdxj_static.py) to a whole reference list, so
discovery coverage can be measured by outlet and year instead of from one URL.

Two modes:
  --plan (default)  No network. Prints each row's index keys and URL variants and the
                    worst-case transfer, so the run can be approved before it starts.
  --live            Reads the collection's static summary and the selected index blocks
                    over HTTPS ranged requests, within the stated budgets. Run it only
                    after the route and the budget are approved, from a terminal that can
                    reach data.commoncrawl.org.

The reference list is research data: keep the file and the output outside the repository.
A "no match" applies only to the blocks read and the URL spellings tried; it is not proof
that the collection lacks the article.

Usage:
  python3.12 tools/probe_reference_list.py REFERENCE.csv --collection CC-MAIN-2023-23 [--plan | --live]
"""

import argparse
import csv
from dataclasses import asdict
import io
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, urlencode, urlsplit

from check_cdxj_capture import find_captures
import probe_cdxj_static as probe

COLLECTION = re.compile(r"CC-MAIN-20[0-9]{2}-[0-9]{2}")
MAX_ROWS = 200
SUMMARY_REQUESTS_BASE = 16
SUMMARY_REQUESTS_PER_ROW = 16
MAX_SUMMARY_REQUESTS = 1200
DEFAULT_TOTAL_MIB = 32


def url_key(url: str) -> str:
    """The SURT-style key Common Crawl sorts its index by: reversed host without www, then the path."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ValueError("not an http or https link")
    host = re.sub(r"^www[0-9]*\.", "", parts.hostname.lower().rstrip("."))
    if not re.fullmatch(r"[a-z0-9.-]+", host) or ".." in host:
        raise ValueError("unusual host name")
    key = ",".join(reversed(host.split("."))) + ")" + (parts.path or "/").lower()
    if parts.query:
        key += "?" + urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True))).lower()
    return key


def keys_for(url: str) -> tuple[str, ...]:
    """The key with and without a trailing slash, since publishers link both ways."""
    key = url_key(url)
    if "?" in key or key.endswith(")/"):
        return (key,)
    bare = key.rstrip("/")
    return (bare, bare + "/")


def variants_for(url: str) -> tuple[str, ...]:
    """Capture URLs to look for: both schemes, with and without www, with and without the slash."""
    parts = urlsplit(url.strip())
    host = re.sub(r"^www[0-9]*\.", "", parts.hostname.lower())
    path = parts.path or "/"
    stems = {path.rstrip("/") or "/", path if path.endswith("/") else path + "/"}
    query = f"?{parts.query}" if parts.query else ""
    return tuple(sorted({f"{scheme}://{h}{p}{query}" for scheme in ("https", "http")
                         for h in (host, "www." + host) for p in stems}))


def read_reference(data: bytes) -> list[dict]:
    """Rows with ref_id, outlet, url and publication_date, from the app's reference template."""
    text = data.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    header = [name.strip().lower() for name in (reader.fieldnames or [])]
    if "url" not in header:
        raise ValueError("the file has no url column; start from the reference list template")
    reader.fieldnames = header
    rows = []
    for line, raw in enumerate(reader, start=2):
        url = (raw.get("url") or "").strip()
        if not url:
            continue
        if len(rows) >= MAX_ROWS:
            raise ValueError(f"more than {MAX_ROWS} links; split the list")
        row = {"line": line, "ref_id": (raw.get("ref_id") or "").strip(), "outlet": (raw.get("outlet") or "").strip(),
               "year": (raw.get("publication_date") or "").strip()[:4], "url": url}
        try:
            row["keys"], row["variants"] = keys_for(url), variants_for(url)
        except ValueError as error:
            row["problem"] = str(error)
        rows.append(row)
    return rows


def plan(rows: list[dict], total_mib: int) -> dict:
    usable = [row for row in rows if "problem" not in row]
    requests = min(MAX_SUMMARY_REQUESTS, SUMMARY_REQUESTS_BASE + SUMMARY_REQUESTS_PER_ROW * len(usable))
    window = 2 * probe.WINDOW_RADIUS
    return {
        "rows": len(rows), "usable": len(usable), "problems": [(r["line"], r["problem"]) for r in rows if "problem" in r],
        "max_summary_requests": requests, "max_summary_bytes": requests * window,
        "max_block_bytes": min(total_mib * 1024 * 1024, len(usable) * probe.MAX_SHARD_BYTES),
        "keys": [(r["line"], r["ref_id"], r["keys"]) for r in usable],
    }


def run_live(rows: list[dict], collection: str, total_mib: int, fetch_range=probe.read_range,
             identity=probe.summary_identity) -> dict:
    base_url = f"{probe.INDEX_ROOT}{collection}/indexes/"
    budget = plan(rows, total_mib)
    size, etag = identity(base_url, collection)
    summary = probe.Summary(size, lambda start, stop: fetch_range(base_url, "cluster.idx", start, stop,
                                                                  total=size, etag=etag),
                            max_requests=budget["max_summary_requests"])
    remaining = budget["max_block_bytes"]
    fetched: dict = {}
    results = []
    with TemporaryDirectory() as directory:
        for row in rows:
            entry = {k: row[k] for k in ("line", "ref_id", "outlet", "year")}
            if "problem" in row:
                results.append({**entry, "result": "not_checked", "detail": row["problem"]})
                continue
            try:
                blocks = list(dict.fromkeys(b for key in row["keys"] for b in probe.select_ranges(summary, key)))
                if not blocks:
                    raise ValueError("no candidate index block")
                captures = []
                for block in blocks:
                    if block not in fetched:
                        if block.length > remaining:
                            raise ValueError("total compressed byte budget reached")
                        remaining -= block.length
                        path = Path(directory) / f"block-{len(fetched)}.gz"
                        path.write_bytes(fetch_range(base_url, block.shard, block.offset, block.offset + block.length))
                        fetched[block] = path
                    for url in row["variants"]:
                        captures.extend(find_captures(fetched[block], url))
                results.append({**entry, "result": "capture_found" if captures else "no_match_in_selected_blocks",
                                "blocks": [asdict(b) for b in blocks], "captures": captures})
            except (OSError, EOFError, ValueError) as error:
                results.append({**entry, "result": "untestable", "detail": str(error)})
    found = [r for r in results if r["result"] == "capture_found"]
    by_outlet: dict = {}
    for r in results:
        counts = by_outlet.setdefault(r["outlet"] or "(blank)", {"checked": 0, "found": 0})
        if r["result"] in ("capture_found", "no_match_in_selected_blocks"):
            counts["checked"] += 1
            counts["found"] += r["result"] == "capture_found"
    return {"collection": collection, "summary_requests": summary.requests,
            "block_bytes": sum(b.length for b in fetched), "found": len(found), "by_outlet": by_outlet,
            "results": results}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--max-total-mib", type=int, default=DEFAULT_TOTAL_MIB)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="no network (the default)")
    mode.add_argument("--live", action="store_true", help="read the index within the budgets")
    args = parser.parse_args(argv)
    if not COLLECTION.fullmatch(args.collection):
        parser.error("collection must look like CC-MAIN-2023-23")
    if not 1 <= args.max_total_mib <= 256:
        parser.error("--max-total-mib must be between 1 and 256")
    try:
        rows = read_reference(args.reference.read_bytes())
        if args.live:
            output = run_live(rows, args.collection, args.max_total_mib)
        else:
            output = {"mode": "plan, no network", "collection": args.collection, **plan(rows, args.max_total_mib)}
    except (OSError, UnicodeDecodeError, ValueError, csv.Error) as error:
        print(f"Reference probe stopped: {error}", file=sys.stderr)
        return 2
    print(json.dumps(output, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
