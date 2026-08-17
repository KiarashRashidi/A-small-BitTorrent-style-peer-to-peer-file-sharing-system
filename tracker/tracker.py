"""A threaded HTTP BitTorrent tracker.

Only the tracker responsibilities live here: peer registration, liveness
refresh, completion state, and returning the current peer list.  The tracker
never reads torrent payload files.
"""

from __future__ import annotations

import argparse
import json
import signal
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote_to_bytes, urlsplit

import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.bencode import encode
from common.logger import EventLogger


def _parse_query(raw_query: str) -> dict[bytes, bytes]:
    result: dict[bytes, bytes] = {}
    for field in raw_query.split("&"):
        if not field:
            continue
        key, separator, value = field.partition("=")
        if not separator:
            value = ""
        result[unquote_to_bytes(key)] = unquote_to_bytes(value)
    return result


def _int_param(params: dict[bytes, bytes], key: bytes, default: int | None = None) -> int:
    value = params.get(key)
    if value is None:
        if default is None:
            raise ValueError(f"missing parameter {key.decode()}")
        return default
    try:
        number = int(value.decode("ascii"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"invalid integer parameter {key.decode()}") from exc
    return number


@dataclass
class PeerRecord:
    peer_id: bytes
    ip: str
    port: int
    uploaded: int
    downloaded: int
    left: int
    last_seen: float


class TrackerState:
    def __init__(self, interval: int, logger: EventLogger):
        self.interval = interval
        self.logger = logger
        self._lock = threading.RLock()
        self._torrents: dict[bytes, dict[bytes, PeerRecord]] = {}
        self._stop = threading.Event()
        self._cleanup_thread: threading.Thread | None = None

    def start(self) -> None:
        if self._cleanup_thread is None:
            self._cleanup_thread = threading.Thread(target=self._cleanup_loop, name="tracker-cleanup", daemon=True)
            self._cleanup_thread.start()

    def _cleanup_loop(self) -> None:
        while not self._stop.wait(max(1, self.interval)):
            self.expire_stale()

    def expire_stale(self) -> None:
        now = time.time()
        stale_after = max(1, self.interval * 3)
        with self._lock:
            for info_hash, peers in self._torrents.items():
                for old_peer_id, record in list(peers.items()):
                    if now - record.last_seen > stale_after:
                        del peers[old_peer_id]
                        self.logger.event(
                            "PEER_EXPIRED",
                            f"info_hash={info_hash.hex()} peer_id={old_peer_id!r} timeout={stale_after}s",
                        )

    def stop(self) -> None:
        self._stop.set()
        if self._cleanup_thread is not None:
            self._cleanup_thread.join(timeout=2)

    def announce(self, params: dict[bytes, bytes], remote_ip: str) -> bytes:
        info_hash = params.get(b"info_hash")
        peer_id = params.get(b"peer_id")
        if info_hash is None or len(info_hash) != 20:
            raise ValueError("info_hash must be exactly 20 bytes")
        if peer_id is None or len(peer_id) != 20:
            raise ValueError("peer_id must be exactly 20 bytes")
        port = _int_param(params, b"port")
        uploaded = _int_param(params, b"uploaded", 0)
        downloaded = _int_param(params, b"downloaded", 0)
        left = _int_param(params, b"left")
        if not 1 <= port <= 65535:
            raise ValueError("port must be in the range 1..65535")
        if min(uploaded, downloaded, left) < 0:
            raise ValueError("counters cannot be negative")
        event = params.get(b"event", b"").decode("ascii", errors="replace")
        now = time.time()
        with self._lock:
            peers = self._torrents.setdefault(info_hash, {})
            if event == "stopped":
                peers.pop(peer_id, None)
                self.logger.event("ANNOUNCE_STOPPED", f"info_hash={info_hash.hex()} peer_id={peer_id!r}")
            else:
                peers[peer_id] = PeerRecord(
                    peer_id=peer_id,
                    ip=remote_ip,
                    port=port,
                    uploaded=uploaded,
                    downloaded=downloaded,
                    left=left,
                    last_seen=now,
                )
                self.logger.event(
                    "ANNOUNCE",
                    f"event={event or 'regular'} info_hash={info_hash.hex()} peer_id={peer_id!r} "
                    f"endpoint={remote_ip}:{port} left={left}",
                )
            visible = [record for key, record in peers.items() if key != peer_id]
            complete = sum(record.left == 0 for record in peers.values())
            incomplete = sum(record.left > 0 for record in peers.values())
            response = {
                b"interval": self.interval,
                b"complete": complete,
                b"incomplete": incomplete,
                b"peers": [
                    {b"peer_id": item.peer_id, b"ip": item.ip, b"port": item.port}
                    for item in visible
                ],
            }
            self.logger.event(
                "RESPONSE",
                f"info_hash={info_hash.hex()} peer_id={peer_id!r} peers={len(visible)} "
                f"complete={complete} incomplete={incomplete}",
            )
            return encode(response)

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            result = {}
            for info_hash, peers in self._torrents.items():
                result[info_hash.hex()] = [
                    {
                        "peer_id": peer.peer_id.decode("latin-1"),
                        "ip": peer.ip,
                        "port": peer.port,
                        "left": peer.left,
                        "last_seen": datetime.fromtimestamp(peer.last_seen).astimezone().isoformat(timespec="seconds"),
                    }
                    for peer in peers.values()
                ]
            return result


class TrackerRequestHandler(BaseHTTPRequestHandler):
    server: "TrackerHTTPServer"

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        parsed = urlsplit(self.path)
        try:
            if parsed.path == "/announce":
                params = _parse_query(parsed.query)
                body = self.server.tracker_state.announce(params, self.client_address[0])
                self._send(HTTPStatus.OK, body, "text/plain")
                return
            if parsed.path in {"/", "/health"}:
                self._send(HTTPStatus.OK, b"BitTorrent tracker is running\n", "text/plain")
                return
            if parsed.path == "/status":
                body = json.dumps(self.server.tracker_state.snapshot(), indent=2).encode("utf-8")
                self._send(HTTPStatus.OK, body, "application/json")
                return
            self._send(HTTPStatus.NOT_FOUND, b"not found\n", "text/plain")
        except ValueError as exc:
            message = encode({b"failure reason": str(exc)})
            self.server.tracker_state.logger.event("FAILURE", f"client={self.client_address[0]} reason={exc}")
            self._send(HTTPStatus.BAD_REQUEST, message, "text/plain")
        except Exception as exc:  # keep malformed requests from killing the HTTP worker
            self.server.tracker_state.logger.event("ERROR", f"client={self.client_address[0]} error={exc!r}")
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR, encode({b"failure reason": b"internal tracker error"}), "text/plain")

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        return


class TrackerHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, address, tracker_state: TrackerState):
        super().__init__(address, TrackerRequestHandler)
        self.tracker_state = tracker_state
        self.daemon_threads = True


class Tracker:
    def __init__(self, host: str = "127.0.0.1", port: int = 6969, interval: int = 2, log_path: str | Path = "tracker/logs/tracker.log"):
        self.logger = EventLogger(log_path, "tracker")
        self.state = TrackerState(interval, self.logger)
        self.server = TrackerHTTPServer((host, port), self.state)
        self.host, self.port = self.server.server_address
        self._closed = False
        self.state.start()
        self.logger.event("START", f"listening_on={self.host}:{self.port} interval={interval}s")

    def serve_forever(self) -> None:
        self.server.serve_forever(poll_interval=0.2)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.logger.event("STOP", f"listening_on={self.host}:{self.port}")
        self.state.stop()
        self.server.shutdown()
        self.server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Threaded BitTorrent tracker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6969)
    parser.add_argument("--interval", type=int, default=2)
    parser.add_argument("--log", default="tracker/logs/tracker.log")
    args = parser.parse_args()
    tracker = Tracker(args.host, args.port, args.interval, args.log)
    print(f"TRACKER_READY host={tracker.host} port={tracker.port} interval={args.interval}", flush=True)
    stop = threading.Event()

    def shutdown(_signum, _frame):
        if not stop.is_set():
            stop.set()
            tracker.close()

    signal.signal(signal.SIGINT, shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, shutdown)
    try:
        tracker.serve_forever()
    except KeyboardInterrupt:
        shutdown(None, None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
