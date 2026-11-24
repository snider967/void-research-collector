"""Check local Common Crawl CDXJ metadata for one literal URL."""

import argparse
from datetime import datetime
import gzip
import json
from pathlib import Path
import sys


def find_captures(path: Path, target: str) -> list[dict[str, str | None]]:
    open_index = gzip.open if path.suffix == ".gz" else open
    captures = []
    with open_index(path, "rt", encoding="utf-8") as index:
        first_line = True
        for line in index:
            first_line = False
            _key, timestamp, payload = line.split(maxsplit=2)
            datetime.strptime(timestamp, "%Y%m%d%H%M%S")
            if len(timestamp) != 14:
                raise ValueError("invalid capture timestamp")
            metadata = json.loads(payload)
            if not isinstance(metadata, dict) or not isinstance(metadata.get("url"), str):
                raise ValueError("missing CDXJ URL")
            if metadata["url"] == target:
                status = metadata.get("status")
                if status is not None and not isinstance(status, str):
                    raise ValueError("invalid capture status")
                captures.append({"url": target, "timestamp": timestamp, "status": status})
    if first_line:
        raise ValueError("empty CDXJ input")
    return captures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path, help="local CDXJ text or .gz file")
    parser.add_argument("url", help="literal capture URL, including the scheme")
    args = parser.parse_args()
    try:
        captures = find_captures(args.index, args.url)
    except (OSError, EOFError, ValueError) as error:
        print(f"Unable to check index file: {error}", file=sys.stderr)
        return 2
    result = "capture_found" if captures else "no_match_in_supplied_index"
    print(json.dumps({"result": result, "captures": captures}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
