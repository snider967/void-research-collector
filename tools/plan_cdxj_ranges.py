"""Plan bounded static CDXJ index reads from a local ZipNum summary."""

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys


@dataclass(frozen=True)
class IndexRange:
    shard: str
    offset: int
    length: int

    @property
    def range_header(self) -> str:
        return f"bytes={self.offset}-{self.offset + self.length - 1}"


def plan_ranges(summary: Path, url_key: str, max_bytes: int) -> list[IndexRange]:
    if not url_key or any(character.isspace() for character in url_key):
        raise ValueError("supply a single CDXJ URL key without its timestamp")
    if max_bytes < 1:
        raise ValueError("byte budget must be positive")
    target = f"{url_key} "
    previous_key = ""
    preceding_block = None
    ranges = []
    with summary.open(encoding="utf-8") as index:
        for line in index:
            key, shard, offset, length, _line_number = line.rstrip("\r\n").split("\t")
            if key < previous_key or not key:
                raise ValueError("summary keys must be nonempty and sorted")
            previous_key = key
            if not re.fullmatch(r"cdx-\d+\.gz", shard):
                raise ValueError("invalid CDXJ shard name")
            block = IndexRange(shard, int(offset), int(length))
            if block.offset < 0 or block.length < 1:
                raise ValueError("invalid block offset or length")
            if key < target:
                preceding_block = block
            elif key.startswith(target):
                ranges.append(block)
                max_bytes -= block.length
                if max_bytes < 0:
                    raise ValueError("selected ranges exceed the byte budget")
            else:
                break
    if not previous_key:
        raise ValueError("empty ZipNum summary")
    if preceding_block is not None:
        if preceding_block.length > max_bytes:
            raise ValueError("selected ranges exceed the byte budget")
        ranges.insert(0, preceding_block)
    return ranges


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path, help="local cluster.idx summary")
    parser.add_argument("url_key", help="CDXJ URL key in SURT form, without its capture timestamp")
    parser.add_argument("--max-bytes", type=int, default=2 * 1024 * 1024)
    args = parser.parse_args()
    try:
        ranges = plan_ranges(args.summary, args.url_key, args.max_bytes)
    except (OSError, ValueError) as error:
        print(f"Unable to plan index ranges: {error}", file=sys.stderr)
        return 2
    print(json.dumps([dict(asdict(block), range_header=block.range_header) for block in ranges]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
