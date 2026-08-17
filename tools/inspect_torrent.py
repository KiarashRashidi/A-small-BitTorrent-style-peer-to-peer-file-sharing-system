"""Human-readable metainfo inspector and deterministic piece checker."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.metainfo import MetaInfo, verify_pieces


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect a .torrent file")
    parser.add_argument("torrent")
    parser.add_argument("--data-dir")
    args = parser.parse_args()
    meta = MetaInfo.load(args.torrent)
    summary = meta.summary()
    if args.data_dir:
        present = verify_pieces(meta, args.data_dir)
        summary["verified_pieces"] = sum(present)
        summary["piece_verification"] = present
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

