"""Run a reproducible end-to-end tracker + two-peer demonstration.

The demo uses two torrents at the same time, which exercises the peer's
per-torrent thread pool as well as single- and multi-file metainfo parsing.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.metainfo import MetaInfo, build_torrent, verify_pieces
from peer.peer import PeerNode
from tracker.tracker import Tracker


def write_payloads(source: Path) -> tuple[Path, list[Path]]:
    source.mkdir(parents=True, exist_ok=True)
    single = source / "single_payload.bin"
    single.write_bytes((b"BITTORRENT-SINGLE-FILE\n" * 9000) + bytes(range(251)))
    first = source / "alpha.txt"
    second = source / "beta.txt"
    first.write_text("alpha file: the first file deliberately ends at a piece boundary candidate.\n" * 900, encoding="utf-8")
    second.write_text("beta file: this data is concatenated after alpha for multi-file piece hashing.\n" * 1100, encoding="utf-8")
    return single, [first, second]


def copy_seed_layout(source_single: Path, source_multi: list[Path], seed_dir: Path) -> None:
    seed_dir.mkdir(parents=True, exist_ok=True)
    (seed_dir / "sample-single.bin").write_bytes(source_single.read_bytes())
    bundle = seed_dir / "sample-bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    for source in source_multi:
        (bundle / source.name).write_bytes(source.read_bytes())


def main() -> int:
    runtime = ROOT / "evidence" / "runtime"
    if runtime.exists():
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True)
    for log_path in [
        ROOT / "tracker" / "logs" / "tracker.log",
        ROOT / "peer" / "logs" / "seed.log",
        ROOT / "peer" / "logs" / "leecher.log",
        ROOT / "peer" / "logs" / "seed_sample-bundle.log",
        ROOT / "peer" / "logs" / "seed_sample-single.bin.log",
        ROOT / "peer" / "logs" / "leecher_sample-bundle.log",
        ROOT / "peer" / "logs" / "leecher_sample-single.bin.log",
    ]:
        if log_path.exists():
            log_path.unlink()
    source = runtime / "source"
    seed_dir = runtime / "seed-data"
    leecher_dir = runtime / "leecher-data"
    torrents_dir = ROOT / "peer" / "torrents"
    torrents_dir.mkdir(parents=True, exist_ok=True)
    for old in torrents_dir.glob("*.torrent"):
        old.unlink()

    tracker = Tracker("127.0.0.1", 0, interval=1, log_path=ROOT / "tracker" / "logs" / "tracker.log")
    tracker_thread = threading.Thread(target=tracker.serve_forever, name="demo-tracker", daemon=True)
    tracker_thread.start()
    single_source, multi_source = write_payloads(source)
    announce = f"http://127.0.0.1:{tracker.port}/announce"
    single_torrent = build_torrent(single_source, torrents_dir / "sample-single.torrent", announce, 16 * 1024, "sample-single.bin")
    multi_torrent = build_torrent(multi_source, torrents_dir / "sample-multi.torrent", announce, 16 * 1024, "sample-bundle")
    copy_seed_layout(single_source, multi_source, seed_dir)

    seed = PeerNode(
        [single_torrent, multi_torrent],
        seed_dir,
        port=0,
        peer_id=b"-PYBTSEED-0000000001",
        log_path=ROOT / "peer" / "logs" / "seed.log",
    )
    leecher = PeerNode(
        [single_torrent, multi_torrent],
        leecher_dir,
        port=0,
        peer_id=b"-PYBTLEECH-000000001",
        log_path=ROOT / "peer" / "logs" / "leecher.log",
    )
    seed.start()
    time.sleep(0.6)
    leecher.start()
    deadline = time.time() + 30
    while time.time() < deadline and not all(session.store.complete for session in leecher.sessions.values()):
        time.sleep(0.2)
    completed = all(session.store.complete for session in leecher.sessions.values())
    time.sleep(1.2)
    summaries = []
    for torrent_path, session in sorted(leecher.sessions.items(), key=lambda item: item[1].meta.name):
        meta = session.meta
        verification = verify_pieces(meta, leecher_dir)
        summaries.append({
            "name": meta.name,
            "info_hash": meta.info_hash.hex(),
            "piece_count": len(meta.pieces),
            "verified_pieces": sum(verification),
            "complete": session.store.complete,
            "downloaded_bytes": session.client.downloaded,
            "uploaded_bytes": session.client.uploaded,
            "tracker": meta.announce,
        })
    result = {
        "status": "PASS" if completed else "FAIL",
        "tracker": {"host": tracker.host, "port": tracker.port, "interval": tracker.state.interval},
        "seed": {"port": seed.port, "peer_id": seed.peer_id.decode("ascii")},
        "leecher": {"port": leecher.port, "peer_id": leecher.peer_id.decode("ascii")},
        "torrents": summaries,
    }
    (ROOT / "evidence" / "results.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    transcript = [
        "BITTORRENT FINAL PROJECT - END-TO-END TRANSCRIPT",
        "=" * 64,
        f"TRACKER_READY host={tracker.host} port={tracker.port} interval={tracker.state.interval}s",
        f"SEED_READY peer_id={seed.peer_id!r} port={seed.port} torrents={len(seed.sessions)}",
        f"LEECHER_READY peer_id={leecher.peer_id!r} port={leecher.port} torrents={len(leecher.sessions)}",
        "",
        "APPLICATION-LEVEL CHECKS",
        "- Tracker HTTP announce: started / regular / completed / stopped",
        "- Peer handshake: protocol string, info_hash, peer_id",
        "- Peer wire messages: bitfield, interested, unchoke, request, piece, have",
        "- SHA-1 verification: every downloaded piece",
        "",
    ]
    for summary in summaries:
        transcript.extend([
            f"TORRENT {summary['name']}",
            f"  info_hash       = {summary['info_hash']}",
            f"  piece_count     = {summary['piece_count']}",
            f"  verified_pieces = {summary['verified_pieces']}/{summary['piece_count']}",
            f"  downloaded      = {summary['downloaded_bytes']} bytes",
            f"  result          = {'PASS' if summary['complete'] else 'FAIL'}",
        ])
    transcript.extend(["", f"FINAL_RESULT = {result['status']}"])
    (ROOT / "evidence" / "demo_output.txt").write_text("\n".join(transcript) + "\n", encoding="utf-8")

    leecher.stop()
    seed.stop()
    tracker.close()
    tracker_thread.join(timeout=3)
    print(json.dumps(result, indent=2))
    return 0 if completed else 1


if __name__ == "__main__":
    raise SystemExit(main())
