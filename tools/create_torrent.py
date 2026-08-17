"""Command-line metainfo generator for the project."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.metainfo import MetaInfo, build_torrent


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a bencoded .torrent metainfo file")
    parser.add_argument("--announce", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--piece-length", type=int, default=32 * 1024)
    parser.add_argument("--name")
    parser.add_argument("source", nargs="+", help="one source file, or multiple files for a multi-file torrent")
    args = parser.parse_args()
    output = build_torrent(args.source if len(args.source) > 1 else args.source[0], args.output, args.announce, args.piece_length, args.name)
    print(json.dumps(MetaInfo.load(output).summary(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

