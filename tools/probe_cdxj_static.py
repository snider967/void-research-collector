"""Run the one-URL Common Crawl static index pilot with bounded HTTPS reads."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

from check_cdxj_capture import find_captures
from plan_cdxj_ranges import IndexRange

COLLECTIONS = ("CC-MAIN-2023-23", "CC-MAIN-2023-40")
INDEX_ROOT = "https://data.commoncrawl.org/cc-index/collections/"
SUMMARY_SIZE = 151_838_583
SUMMARY_ETAG = '"74671d98bb89a3f93549b9a6b9036dc7-19"'
WINDOW_RADIUS = 4096
MAX_SUMMARY_REQUESTS = 32
MAX_SHARD_BYTES = 2 * 1024 * 1024
PATH = "/news/9684754/nb-policy-schools-sexual-orientation-gender-identity"
URL_KEY = f"ca,globalnews){PATH}"
URL_VARIANTS = tuple(
    f"{scheme}://{host}{PATH}{suffix}"
    for scheme in ("https", "http")
    for host in ("globalnews.ca", "www.globalnews.ca")
    for suffix in ("/", "")
)


def read_range(base_url, name, start, stop, *, total=None, etag=None):
    end = stop - 1
    headers = {"Range": f"bytes={start}-{end}"}
    if etag is not None:
        headers["If-Match"] = etag
    request = Request(base_url + name, headers=headers)
    with urlopen(request, timeout=20) as response:
        expected_total = str(total) if total is not None else r"[0-9]+"
        expected_range = rf"bytes {start}-{end}/{expected_total}"
        if response.status != 206 or not re.fullmatch(
            expected_range, response.headers.get("Content-Range", "")
        ):
            raise ValueError(f"unexpected range response for {name}, bytes {start}-{end}")
        if etag is not None and response.headers.get("ETag") != etag:
            raise ValueError("static summary object changed")
        body = response.read(stop - start + 1)
    if len(body) != stop - start:
        raise ValueError(f"unexpected byte count for {name}, bytes {start}-{end}")
    return body


class Summary:
    def __init__(self, size, fetch, max_requests=MAX_SUMMARY_REQUESTS):
        self.size = size
        self.fetch = fetch
        self.max_requests = max_requests
        self.requests = 0
        self.windows = []

    def row_at(self, position):
        for start, window in reversed(self.windows):
            row = self._row_in_window(position, start, window)
            if row is not None:
                return row

        if self.requests >= self.max_requests:
            raise ValueError("summary request budget reached")
        start = max(0, position - WINDOW_RADIUS)
        stop = min(self.size, position + WINDOW_RADIUS)
        self.requests += 1
        window = self.fetch(start, stop)
        self.windows.append((start, window))
        row = self._row_in_window(position, start, window)
        if row is None:
            raise ValueError("summary row exceeds the read window")
        return row

    def _row_in_window(self, position, start, window):
        offset = position - start
        if not 0 <= offset < len(window):
            return None
        before = window.rfind(b"\n", 0, offset)
        after = window.find(b"\n", offset)
        if before < 0 and start != 0:
            return None
        if after < 0:
            if start + len(window) != self.size:
                return None
            after = len(window)
        return (
            start + before + 1,
            min(self.size, start + after + 1),
            window[before + 1 : after],
        )


def select_ranges(summary, url_key):
    prefix = (url_key + " ").encode()
    low, high = 0, summary.size
    previous = None

    while low < high:
        start, stop, row = summary.row_at((low + high) // 2)
        key = row.split(b"\t", 1)[0]
        if key < prefix:
            previous = row
            low = stop
        else:
            high = start

    rows = [previous] if previous is not None else []
    while low < summary.size:
        _, stop, row = summary.row_at(low)
        if not row.startswith(prefix):
            break
        rows.append(row)
        low = stop

    blocks = []
    remaining = MAX_SHARD_BYTES
    for row in rows:
        _, shard, offset, length, _ = row.decode().split("\t")
        if not re.fullmatch(r"cdx-\d+\.gz", shard):
            raise ValueError("invalid CDXJ shard name")
        block = IndexRange(shard, int(offset), int(length))
        if block.offset < 0 or not 0 < block.length <= remaining:
            raise ValueError("invalid block or compressed byte budget exceeded")
        remaining -= block.length
        blocks.append(block)
    return blocks


def summary_identity(base_url, collection):
    if collection == COLLECTIONS[0]:
        return SUMMARY_SIZE, SUMMARY_ETAG

    request = Request(base_url + "cluster.idx", method="HEAD")
    with urlopen(request, timeout=20) as response:
        size = response.headers.get("Content-Length", "")
        etag = response.headers.get("ETag", "")
        if response.status != 200 or not size.isdecimal() or not etag:
            raise ValueError("missing static summary size or identity")
        if int(size) < 1:
            raise ValueError("empty static summary")
        return int(size), etag


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", choices=COLLECTIONS, default=COLLECTIONS[0])
    args = parser.parse_args()
    base_url = f"{INDEX_ROOT}{args.collection}/indexes/"
    try:
        size, etag = summary_identity(base_url, args.collection)
        summary = Summary(
            size,
            lambda start, stop: read_range(
                base_url, "cluster.idx", start, stop, total=size, etag=etag
            ),
        )
        keys = (URL_KEY, URL_KEY + "/")
        blocks = list(dict.fromkeys(
            block for key in keys for block in select_ranges(summary, key)
        ))
        if not blocks:
            raise ValueError("no candidate index block")
        if sum(block.length for block in blocks) > MAX_SHARD_BYTES:
            raise ValueError("combined compressed byte budget exceeded")
        captures = []
        with TemporaryDirectory() as directory:
            path = Path(directory) / "block.gz"
            for block in blocks:
                path.write_bytes(
                    read_range(base_url, block.shard, block.offset, block.offset + block.length)
                )
                for url in URL_VARIANTS:
                    captures.extend(find_captures(path, url))
    except (OSError, EOFError, ValueError) as error:
        print(f"Static index probe untestable: {error}", file=sys.stderr)
        return 2

    print(json.dumps({
        "result": "capture_found" if captures else "no_match_in_supplied_index",
        "collection": args.collection,
        "url_keys": keys,
        "summary_requests": summary.requests,
        "blocks": [asdict(block) for block in blocks],
        "captures": captures,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
