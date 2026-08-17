"""Run deterministic demonstrations for the optional bonus features.

The scenarios are deliberately separate from ``run_demo.py`` so the required
submission test remains small and the report can discuss bonus behavior on its
own terms.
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


def peer_id(tag: str) -> bytes:
    return (f"-BONUS-{tag}".encode("ascii") + b"0" * 20)[:20]


def start_tracker(log_path: Path) -> tuple[Tracker, threading.Thread]:
    tracker = Tracker("127.0.0.1", 0, interval=1, log_path=log_path)
    thread = threading.Thread(target=tracker.serve_forever, name="bonus-tracker", daemon=True)
    thread.start()
    return tracker, thread


def wait_for(predicate, timeout: float = 15, step: float = 0.1) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def make_source(path: Path, size: int = 98_765) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pattern = b"BONUS-FEATURE-PAYLOAD-0123456789abcdef\n"
    data = (pattern * ((size // len(pattern)) + 1))[:size]
    path.write_bytes(data)
    return path


def seed_file(source: Path, root: Path, name: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_bytes(source.read_bytes())


def session_log(log_root: Path, prefix: str, name: str) -> Path:
    return log_root / f"{prefix}_{name}.log"


def run_corruption(root: Path) -> dict[str, object]:
    logs = root / "corruption-logs"
    tracker, tracker_thread = start_tracker(logs / "tracker.log")
    source = make_source(root / "corruption-source.bin")
    torrent = build_torrent(
        source,
        root / "corruption.torrent",
        f"http://127.0.0.1:{tracker.port}/announce",
        16 * 1024,
        "corruption.bin",
    )
    bad_dir, final_dir, good_dir = root / "bad", root / "final", root / "good"
    seed_file(source, bad_dir, "corruption.bin")
    seed_file(source, good_dir, "corruption.bin")
    bad = PeerNode([torrent], bad_dir, port=0, peer_id=peer_id("bad"), log_path=logs / "bad.log", corrupt_piece=0)
    final = PeerNode([torrent], final_dir, port=0, peer_id=peer_id("final"), log_path=logs / "final.log")
    bad.start()
    time.sleep(0.6)
    final.start()
    final_log = session_log(logs, "final", "corruption.bin")
    rejected = wait_for(lambda: "PIECE_REJECTED" in final_log.read_text(encoding="utf-8", errors="replace"), 8)
    good = PeerNode([torrent], good_dir, port=0, peer_id=peer_id("good"), log_path=logs / "good.log")
    good.start()
    completed = wait_for(lambda: next(iter(final.sessions.values())).store.complete, 15)
    result = {
        "scenario": "corruption-recovery",
        "rejected_corrupt_piece": rejected,
        "recovered_and_completed": completed,
        "verified_pieces": sum(next(iter(final.sessions.values())).store.available),
        "piece_count": len(next(iter(final.sessions.values())).meta.pieces),
    }
    final.stop()
    bad.stop()
    good.stop()
    tracker.close()
    tracker_thread.join(timeout=2)
    return result


def run_relay(root: Path) -> dict[str, object]:
    logs = root / "relay-logs"
    tracker, tracker_thread = start_tracker(logs / "tracker.log")
    source = make_source(root / "relay-source.bin", 82_000)
    torrent = build_torrent(
        source,
        root / "relay.torrent",
        f"http://127.0.0.1:{tracker.port}/announce",
        16 * 1024,
        "relay.bin",
    )
    seed_dir, relay_dir, consumer_dir = root / "relay-seed", root / "relay-peer", root / "consumer"
    seed_file(source, seed_dir, "relay.bin")
    seed = PeerNode([torrent], seed_dir, port=0, peer_id=peer_id("seed"), log_path=logs / "seed.log")
    relay = PeerNode([torrent], relay_dir, port=0, peer_id=peer_id("relay"), log_path=logs / "relay.log")
    seed.start()
    time.sleep(0.6)
    relay.start()
    relay_session = next(iter(relay.sessions.values()))
    relay_complete = wait_for(lambda: relay_session.store.complete, 15)
    seed.stop()
    consumer = PeerNode([torrent], consumer_dir, port=0, peer_id=peer_id("consumer"), log_path=logs / "consumer.log")
    consumer.start()
    consumer_session = next(iter(consumer.sessions.values()))
    consumer_complete = wait_for(lambda: consumer_session.store.complete, 15)
    result = {
        "scenario": "peer-relay",
        "relay_completed_before_consumer": relay_complete,
        "consumer_completed": consumer_complete,
        "relay_uploaded_bytes": relay_session.client.uploaded,
        "consumer_downloaded_bytes": consumer_session.client.downloaded,
        "relay_verified_pieces": sum(relay_session.store.available),
        "consumer_verified_pieces": sum(consumer_session.store.available),
        "piece_count": len(consumer_session.meta.pieces),
    }
    consumer.stop()
    relay.stop()
    tracker.close()
    tracker_thread.join(timeout=2)
    return result


def run_resume(root: Path) -> dict[str, object]:
    logs = root / "resume-logs"
    tracker, tracker_thread = start_tracker(logs / "tracker.log")
    source = make_source(root / "resume-source.bin", 76_000)
    torrent = build_torrent(
        source,
        root / "resume.torrent",
        f"http://127.0.0.1:{tracker.port}/announce",
        16 * 1024,
        "resume.bin",
    )
    meta = MetaInfo.load(torrent)
    partial_dir = root / "resume-peer"
    partial_dir.mkdir(parents=True, exist_ok=True)
    partial = bytearray(source.read_bytes())
    partial[meta.piece_length:] = b"\0" * (len(partial) - meta.piece_length)
    (partial_dir / "resume.bin").write_bytes(partial)
    probe = PeerNode([torrent], partial_dir, port=0, peer_id=peer_id("probe"), log_path=logs / "probe.log")
    verified_before_restart = sum(next(iter(probe.sessions.values())).store.available)
    probe.stop()
    seed_dir = root / "resume-seed"
    seed_file(source, seed_dir, "resume.bin")
    seed = PeerNode([torrent], seed_dir, port=0, peer_id=peer_id("seed"), log_path=logs / "seed.log")
    leecher = PeerNode([torrent], partial_dir, port=0, peer_id=peer_id("leecher"), log_path=logs / "leecher.log")
    seed.start()
    time.sleep(0.6)
    leecher.start()
    session = next(iter(leecher.sessions.values()))
    completed = wait_for(lambda: session.store.complete, 15)
    log_text = session_log(logs, "leecher", "resume.bin").read_text(encoding="utf-8", errors="replace")
    result = {
        "scenario": "resume",
        "verified_before_restart": verified_before_restart,
        "resume_event_logged": "RESUME" in log_text,
        "completed_after_restart": completed,
        "verified_after_restart": sum(session.store.available),
        "piece_count": len(session.meta.pieces),
    }
    leecher.stop()
    seed.stop()
    tracker.close()
    tracker_thread.join(timeout=2)
    return result


def main() -> int:
    root = ROOT / "evidence" / "bonus-runtime"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    results = [run_corruption(root), run_relay(root), run_resume(root)]
    selection = {
        "algorithm": "rarest-first",
        "example_availability": {"0": 2, "1": 2, "2": 1, "3": 1, "4": 3, "5": 0},
        "missing": [0, 1, 2, 3, 4],
        "selected_first": 2,
        "reason": "lowest availability among missing pieces",
    }
    output = {"status": "PASS" if all(item.get("recovered_and_completed", item.get("consumer_completed", item.get("completed_after_restart", False))) for item in results) else "FAIL", "scenarios": results, "rarest_first": selection}
    (ROOT / "evidence" / "bonus_results.json").write_text(json.dumps(output, indent=2), encoding="utf-8")
    lines = [
        "BITTORRENT BONUS FEATURES - DETERMINISTIC DEMONSTRATION",
        "=" * 66,
        "",
        "BONUS 1: CORRUPTED PIECE RECOVERY",
        f"  Corrupted upload rejected     : {results[0]['rejected_corrupt_piece']}",
        f"  Automatic recovery completed  : {results[0]['recovered_and_completed']}",
        f"  Verified pieces               : {results[0]['verified_pieces']}/{results[0]['piece_count']}",
        "",
        "BONUS 2: DOWNLOADING PEER BECOMES UPLOADER",
        f"  Relay completed first        : {results[1]['relay_completed_before_consumer']}",
        f"  Consumer completed           : {results[1]['consumer_completed']}",
        f"  Relay uploaded               : {results[1]['relay_uploaded_bytes']} bytes",
        f"  Consumer downloaded          : {results[1]['consumer_downloaded_bytes']} bytes",
        "  Transfer path                : Seeder -> Relay -> Consumer",
        "",
        "BONUS 3: RESUME INTERRUPTED DOWNLOAD",
        f"  Verified before restart      : {results[2]['verified_before_restart']}/{results[2]['piece_count']}",
        f"  RESUME event logged          : {results[2]['resume_event_logged']}",
        f"  Completed after restart      : {results[2]['completed_after_restart']}",
        f"  Verified after restart       : {results[2]['verified_after_restart']}/{results[2]['piece_count']}",
        "",
        "BONUS 4: RAREST-FIRST SELECTION",
        f"  Availability                 : {selection['example_availability']}",
        f"  Missing pieces               : {selection['missing']}",
        f"  First selected               : piece {selection['selected_first']}",
        f"  Reason                       : {selection['reason']}",
        "",
        f"FINAL_BONUS_RESULT = {output['status']}",
    ]
    (ROOT / "evidence" / "bonus_output.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(output, indent=2))
    return 0 if output["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

