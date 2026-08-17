"""A small threaded BitTorrent peer client.

The implementation covers the parts required by the assignment:

* tracker announce/response handling;
* torrent parsing and SHA-1 piece verification;
* a listening TCP peer service with the standard handshake and wire messages;
* upload and download of 16 KiB blocks with a small request pipeline;
* one session thread per torrent file; and
* event logging for the peer and all torrent sessions.

The code uses only Python's standard library.
"""

from __future__ import annotations

import argparse
import json
import hashlib
import os
import secrets
import signal
import socket
import struct
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import quote_from_bytes, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.bencode import decode, encode, text
from common.logger import EventLogger
from common.metainfo import (
    MetaInfo,
    ensure_layout,
    read_concatenated,
    verify_pieces,
    write_concatenated,
)


PROTOCOL_NAME = b"BitTorrent protocol"
HANDSHAKE_LENGTH = 49 + len(PROTOCOL_NAME)
BLOCK_SIZE = 16 * 1024
MAX_PIPELINE = 4
MAX_MESSAGE = 4 * 1024 * 1024


def recv_exact(sock: socket.socket, length: int) -> bytes:
    buffer = bytearray()
    while len(buffer) < length:
        chunk = sock.recv(length - len(buffer))
        if not chunk:
            raise ConnectionError("peer closed the connection")
        buffer.extend(chunk)
    return bytes(buffer)


def make_handshake(info_hash: bytes, peer_id: bytes) -> bytes:
    if len(info_hash) != 20 or len(peer_id) != 20:
        raise ValueError("BitTorrent handshake fields must be 20 bytes")
    return bytes([len(PROTOCOL_NAME)]) + PROTOCOL_NAME + (b"\0" * 8) + info_hash + peer_id


def parse_handshake(raw: bytes) -> tuple[bytes, bytes]:
    if len(raw) != HANDSHAKE_LENGTH or raw[0] != len(PROTOCOL_NAME) or raw[1:20] != PROTOCOL_NAME:
        raise ValueError("invalid BitTorrent handshake")
    return raw[28:48], raw[48:68]


def bitfield_from_pieces(pieces: list[bool]) -> bytes:
    field = bytearray((len(pieces) + 7) // 8)
    for index, available in enumerate(pieces):
        if available:
            field[index // 8] |= 1 << (7 - (index % 8))
    return bytes(field)


def pieces_from_bitfield(field: bytes, count: int) -> set[int]:
    return {
        index
        for index in range(count)
        if index // 8 < len(field) and field[index // 8] & (1 << (7 - (index % 8)))
    }


class TrackerClient:
    def __init__(self, meta: MetaInfo, peer_id: bytes, port: int, logger: EventLogger):
        self.meta = meta
        self.peer_id = peer_id
        self.port = port
        self.logger = logger
        self.uploaded = 0
        self.downloaded = 0

    def announce(self, left: int, event: str = "") -> tuple[int, list[dict[str, object]]]:
        fields = [
            (b"info_hash", self.meta.info_hash),
            (b"peer_id", self.peer_id),
            (b"port", str(self.port).encode("ascii")),
            (b"uploaded", str(self.uploaded).encode("ascii")),
            (b"downloaded", str(self.downloaded).encode("ascii")),
            (b"left", str(left).encode("ascii")),
        ]
        if event:
            fields.append((b"event", event.encode("ascii")))
        query = "&".join(f"{key.decode()}={quote_from_bytes(value)}" for key, value in fields)
        url = self.meta.announce + ("&" if "?" in self.meta.announce else "?") + query
        self.logger.event("TRACKER_REQUEST", f"GET {url}")
        request = Request(url, headers={"User-Agent": "PyBitTorrentProject/1.0"})
        # Localhost tracker traffic must never be sent through an ambient HTTP
        # proxy; using an explicit proxy-free opener also makes the demo
        # deterministic on machines with corporate proxy variables set.
        opener = build_opener(ProxyHandler({}))
        with opener.open(request, timeout=5) as response:
            body = response.read()
        value = decode(body)
        if not isinstance(value, dict):
            raise ValueError("tracker response is not a dictionary")
        failure = value.get(b"failure reason")
        if failure is not None:
            raise RuntimeError(f"tracker failure: {text(failure)}")
        interval = int(value.get(b"interval", 10))
        peers_raw = value.get(b"peers", [])
        peers: list[dict[str, object]] = []
        if isinstance(peers_raw, list):
            for item in peers_raw:
                if not isinstance(item, dict):
                    continue
                peer_id = item.get(b"peer id", item.get(b"peer_id"))
                ip = item.get(b"ip")
                port = item.get(b"port")
                if isinstance(peer_id, bytes) and isinstance(ip, bytes) and isinstance(port, int):
                    peers.append({"peer_id": peer_id, "ip": text(ip), "port": port})
        self.logger.event(
            "TRACKER_RESPONSE",
            f"interval={interval} peers={len(peers)} complete={value.get(b'complete', 0)} incomplete={value.get(b'incomplete', 0)}",
        )
        return interval, peers


class PieceStore:
    def __init__(self, meta: MetaInfo, root: Path, logger: EventLogger):
        self.meta = meta
        self.root = root
        self.logger = logger
        self.layout = meta.layout(root)
        ensure_layout(self.layout)
        self.state_path = root / ".torrent-state" / f"{meta.info_hash.hex()}.json"
        previous_state = self._load_state()
        self.available = verify_pieces(meta, root)
        self._lock = threading.RLock()
        self._pending: dict[tuple[int, int], str] = {}
        self._blocks: dict[int, dict[int, bytes]] = {}
        if previous_state is not None:
            requested = set(previous_state.get("completed_pieces", []))
            valid = {index for index, present in enumerate(self.available) if present}
            invalidated = sorted(requested - valid)
            self.logger.event(
                "RESUME",
                f"torrent={meta.name} state={self.state_path.name} "
                f"verified_existing={len(valid)} invalidated={invalidated or 'none'}",
            )
        self._persist_state()
        self.logger.event(
            "PIECE_SCAN",
            f"torrent={meta.name} pieces={len(meta.pieces)} available={sum(self.available)} total={meta.total_length}",
        )

    def _load_state(self) -> dict[str, object] | None:
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    def _persist_state(self) -> None:
        state = {
            "info_hash": self.meta.info_hash.hex(),
            "completed_pieces": [index for index, present in enumerate(self.available) if present],
            "downloaded": sum(self.meta.piece_size(index) for index, present in enumerate(self.available) if present),
            "complete": all(self.available),
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
        temporary.replace(self.state_path)

    @property
    def complete(self) -> bool:
        with self._lock:
            return all(self.available)

    @property
    def left(self) -> int:
        with self._lock:
            return sum(self.meta.piece_size(index) for index, present in enumerate(self.available) if not present)

    def has_piece(self, index: int) -> bool:
        with self._lock:
            return 0 <= index < len(self.available) and self.available[index]

    def available_indices(self) -> set[int]:
        with self._lock:
            return {index for index, present in enumerate(self.available) if present}

    def claim_next(
        self,
        remote_pieces: set[int],
        owner: str,
        availability: dict[int, int] | None = None,
    ) -> tuple[int, int, int] | None:
        with self._lock:
            candidates = sorted(
                remote_pieces,
                key=lambda index: ((availability or {}).get(index, 1_000_000), index),
            )
            for index in candidates:
                if not 0 <= index < len(self.available) or self.available[index]:
                    continue
                size = self.meta.piece_size(index)
                for begin in range(0, size, BLOCK_SIZE):
                    key = (index, begin)
                    if key in self._pending:
                        continue
                    data_length = min(BLOCK_SIZE, size - begin)
                    if begin in self._blocks.get(index, {}):
                        continue
                    self._pending[key] = owner
                    return index, begin, data_length
        return None

    def release_owner(self, owner: str) -> None:
        with self._lock:
            for key, value in list(self._pending.items()):
                if value == owner:
                    del self._pending[key]

    def read_block(self, index: int, begin: int, length: int) -> bytes:
        return read_concatenated(self.layout, index * self.meta.piece_length + begin, length)

    def receive_block(self, owner: str, index: int, begin: int, data: bytes) -> str:
        with self._lock:
            key = (index, begin)
            if self._pending.get(key) == owner:
                del self._pending[key]
            if not 0 <= index < len(self.available) or self.available[index]:
                return "ignored"
            expected = min(BLOCK_SIZE, self.meta.piece_size(index) - begin)
            if begin < 0 or len(data) != expected:
                return "invalid"
            blocks = self._blocks.setdefault(index, {})
            blocks[begin] = bytes(data)
            piece_size = self.meta.piece_size(index)
            ordered = sorted(blocks.items())
            cursor = 0
            assembled = bytearray()
            for block_begin, block in ordered:
                if block_begin != cursor:
                    return "incomplete"
                assembled.extend(block)
                cursor += len(block)
            if cursor != piece_size:
                return "incomplete"
            if hashlib.sha1(assembled).digest() != self.meta.pieces[index]:
                self._blocks.pop(index, None)
                self.release_owner(owner)
                self.logger.event("PIECE_REJECTED", f"index={index} reason=sha1_mismatch")
                return "rejected"
            write_concatenated(self.layout, index * self.meta.piece_length, bytes(assembled))
            self.available[index] = True
            self._blocks.pop(index, None)
            self._persist_state()
            self.logger.event("PIECE_VERIFIED", f"index={index} bytes={piece_size} sha1={self.meta.pieces[index].hex()}")
            return "complete"


class PeerConnection:
    def __init__(
        self,
        session: "TorrentSession",
        sock: socket.socket,
        remote_ip: str,
        incoming: bool,
        prefetched_handshake: bytes | None = None,
    ):
        self.session = session
        self.sock = sock
        self.remote_ip = remote_ip
        self.incoming = incoming
        self.prefetched_handshake = prefetched_handshake
        self.remote_peer_id: bytes | None = None
        self.remote_pieces: set[int] = set()
        self.remote_unchoked = False
        self.owner = f"{id(self)}"
        self._send_lock = threading.Lock()
        self._closed = threading.Event()
        self._thread: threading.Thread | None = None

    def establish(self, expected_peer_id: bytes | None = None) -> None:
        self.sock.settimeout(10)
        if self.incoming:
            remote_handshake = self.prefetched_handshake or recv_exact(self.sock, HANDSHAKE_LENGTH)
            remote_info_hash, remote_peer_id = parse_handshake(remote_handshake)
            if remote_info_hash != self.session.meta.info_hash:
                raise ValueError("incoming info_hash does not match a local torrent")
            self.remote_peer_id = remote_peer_id
            self._send_raw(make_handshake(self.session.meta.info_hash, self.session.node.peer_id))
        else:
            self._send_raw(make_handshake(self.session.meta.info_hash, self.session.node.peer_id))
            remote_handshake = recv_exact(self.sock, HANDSHAKE_LENGTH)
            remote_info_hash, remote_peer_id = parse_handshake(remote_handshake)
            if remote_info_hash != self.session.meta.info_hash:
                raise ValueError("outgoing info_hash does not match remote torrent")
            self.remote_peer_id = remote_peer_id
        if expected_peer_id is not None and self.remote_peer_id != expected_peer_id:
            raise ValueError("remote peer_id differs from tracker response")
        if self.remote_peer_id == self.session.node.peer_id:
            raise ValueError("refusing a self-connection")
        self.sock.settimeout(15)
        self.session.register_connection(self)
        self._thread = threading.Thread(target=self._reader_loop, name=f"wire-{self.session.meta.name}", daemon=True)
        self._thread.start()
        self.send_message(5, bitfield_from_pieces(self.session.store.available))
        self.send_message(1, b"")  # this implementation starts unchoked
        self.send_message(2, b"")  # interested; the remote may have needed pieces
        self.session.logger.event(
            "PEER_CONNECTED",
            f"torrent={self.session.meta.name} remote_peer_id={self.remote_peer_id!r} endpoint={self.remote_ip} incoming={self.incoming}",
        )

    def _send_raw(self, data: bytes) -> None:
        with self._send_lock:
            self.sock.sendall(data)

    def send_message(self, message_id: int, payload: bytes) -> None:
        self._send_raw(struct.pack(">I", len(payload) + 1) + bytes([message_id]) + payload)

    def send_have(self, index: int) -> None:
        if not self.closed:
            try:
                self.send_message(4, struct.pack(">I", index))
            except OSError:
                self.close()

    def _reader_loop(self) -> None:
        try:
            while not self._closed.is_set():
                raw_length = recv_exact(self.sock, 4)
                length = struct.unpack(">I", raw_length)[0]
                if length > MAX_MESSAGE:
                    raise ValueError("peer message exceeds maximum size")
                if length == 0:
                    continue
                message = recv_exact(self.sock, length)
                self._handle_message(message[0], message[1:])
        except (OSError, ConnectionError, TimeoutError, ValueError) as exc:
            if not self._closed.is_set():
                self.session.logger.event("PEER_DISCONNECTED", f"remote={self.remote_ip} reason={exc}")
        finally:
            self.close()

    def _handle_message(self, message_id: int, payload: bytes) -> None:
        if message_id == 0:  # choke
            self.remote_unchoked = False
        elif message_id == 1:  # unchoke
            self.remote_unchoked = True
            self.request_more()
        elif message_id == 2:  # interested
            self.send_message(1, b"")
        elif message_id == 3:  # not interested
            return
        elif message_id == 4 and len(payload) == 4:  # have
            index = struct.unpack(">I", payload)[0]
            self.remote_pieces.add(index)
            self.request_more()
        elif message_id == 5:  # bitfield
            self.remote_pieces = pieces_from_bitfield(payload, len(self.session.meta.pieces))
            self.request_more()
        elif message_id == 6 and len(payload) == 12:  # request
            index, begin, length = struct.unpack(">III", payload)
            if length <= 0 or length > BLOCK_SIZE or not self.session.store.has_piece(index):
                return
            data = self.session.store.read_block(index, begin, length)
            data = self.session.maybe_corrupt_upload(index, begin, data)
            self.send_message(7, struct.pack(">II", index, begin) + data)
            self.session.add_uploaded(len(data))
            self.session.logger.event("UPLOAD", f"torrent={self.session.meta.name} index={index} begin={begin} bytes={len(data)}")
        elif message_id == 7 and len(payload) >= 8:  # piece
            index, begin = struct.unpack(">II", payload[:8])
            data = payload[8:]
            result = self.session.store.receive_block(self.owner, index, begin, data)
            if result == "rejected":
                self.session.logger.event(
                    "PIECE_REJECTED",
                    f"torrent={self.session.meta.name} index={index} source={self.remote_peer_id!r} action=retry_other_peer",
                )
                self.close()
                return
            if result == "complete":
                self.session.add_downloaded(self.session.meta.piece_size(index))
                self.session.logger.event("DOWNLOAD", f"torrent={self.session.meta.name} index={index} bytes={self.session.meta.piece_size(index)}")
                self.session.piece_completed(index)
            self.request_more()
        elif message_id == 8:  # cancel is harmless for this simple implementation
            return

    def request_more(self) -> None:
        if self._closed.is_set() or not self.remote_unchoked:
            return
        availability = self.session.availability_counts()
        for _ in range(MAX_PIPELINE):
            request = self.session.store.claim_next(self.remote_pieces, self.owner, availability)
            if request is None:
                return
            index, begin, length = request
            try:
                self.send_message(6, struct.pack(">III", index, begin, length))
                if begin == 0:
                    missing = sorted(index for index, present in enumerate(self.session.store.available) if not present)
                    selected_availability = {piece: availability.get(piece, 0) for piece in missing}
                    self.session.logger.event(
                        "PIECE_SELECTION",
                        f"torrent={self.session.meta.name} missing={missing} availability={selected_availability} "
                        f"selected={index} reason=rarest-first",
                    )
                self.session.logger.event("REQUEST", f"torrent={self.session.meta.name} index={index} begin={begin} bytes={length} peer={self.remote_ip}")
            except OSError:
                self.session.store.release_owner(self.owner)
                self.close()
                return

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        self.session.store.release_owner(self.owner)
        self.session.unregister_connection(self)
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class TorrentSession:
    def __init__(
        self,
        node: "PeerNode",
        torrent_path: Path,
        data_root: Path,
        logger: EventLogger,
        corrupt_piece: int | None = None,
    ):
        self.node = node
        self.torrent_path = torrent_path
        self.meta = MetaInfo.load(torrent_path)
        self.logger = logger
        self.store = PieceStore(self.meta, data_root, logger)
        self.client = TrackerClient(self.meta, node.peer_id, node.port, logger)
        self.corrupt_piece = corrupt_piece
        self._corrupted_piece_sent = False
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self.connections: dict[bytes, PeerConnection] = {}
        self._completed_event_sent = self.store.complete

    def start(self) -> None:
        self._thread = threading.Thread(target=self._tracker_loop, name=f"torrent-{self.meta.name}", daemon=True)
        self._thread.start()

    def _tracker_loop(self) -> None:
        event = "started"
        interval = 2
        while not self.stop_event.is_set():
            try:
                if self.store.complete and not self._completed_event_sent and event != "started":
                    event = "completed"
                    self._completed_event_sent = True
                interval, peers = self.client.announce(self.store.left, event)
                event = ""
                for peer in peers:
                    self.logger.event(
                        "PING",
                        f"torrent={self.meta.name} peer_id={peer['peer_id']!r} endpoint={peer['ip']}:{peer['port']}",
                    )
                    self.node.connect_to_peer(self, peer["peer_id"], str(peer["ip"]), int(peer["port"]))
            except Exception as exc:
                self.logger.event("TRACKER_ERROR", f"torrent={self.meta.name} error={exc!r}")
                interval = min(max(interval, 1), 5)
            self.stop_event.wait(max(1, min(interval, 30)))
        try:
            self.client.announce(self.store.left, "stopped")
        except Exception as exc:
            self.logger.event("TRACKER_ERROR", f"stopped announce failed error={exc!r}")

    def piece_completed(self, index: int) -> None:
        with self._lock:
            for connection in list(self.connections.values()):
                connection.send_have(index)
            if self.store.complete:
                self.logger.event("TORRENT_COMPLETE", f"torrent={self.meta.name} pieces={len(self.meta.pieces)}")

    def add_uploaded(self, amount: int) -> None:
        self.client.uploaded += amount

    def add_downloaded(self, amount: int) -> None:
        self.client.downloaded += amount

    def availability_counts(self) -> dict[int, int]:
        with self._lock:
            counts: dict[int, int] = {}
            for connection in self.connections.values():
                if connection.closed:
                    continue
                for index in connection.remote_pieces:
                    counts[index] = counts.get(index, 0) + 1
            return counts

    def maybe_corrupt_upload(self, index: int, begin: int, data: bytes) -> bytes:
        if self.corrupt_piece == index and begin == 0 and not self._corrupted_piece_sent and data:
            self._corrupted_piece_sent = True
            corrupted = bytearray(data)
            corrupted[0] ^= 0x01
            self.logger.event("CORRUPT_UPLOAD", f"torrent={self.meta.name} index={index} action=flip_first_byte_once")
            return bytes(corrupted)
        return data

    def register_connection(self, connection: PeerConnection) -> None:
        if connection.remote_peer_id is None:
            raise ValueError("connection has no remote peer id")
        with self._lock:
            previous = self.connections.get(connection.remote_peer_id)
            if previous is not None and not previous.closed:
                # Keep the first live connection and close duplicates created by crossed announces.
                connection.close()
                raise ValueError("duplicate peer connection")
            self.connections[connection.remote_peer_id] = connection

    def unregister_connection(self, connection: PeerConnection) -> None:
        if connection.remote_peer_id is None:
            return
        with self._lock:
            if self.connections.get(connection.remote_peer_id) is connection:
                del self.connections[connection.remote_peer_id]
            remaining = list(self.connections.values())
        if remaining and not self.store.complete:
            self.logger.event(
                "AUTO_RECOVERY",
                f"torrent={self.meta.name} disconnected={connection.remote_peer_id!r} "
                f"remaining_peers={len(remaining)} action=reissue_pending_requests",
            )
            for other in remaining:
                other.request_more()

    def stop(self) -> None:
        self.stop_event.set()
        with self._lock:
            for connection in list(self.connections.values()):
                connection.close()
            self.connections.clear()
        if self._thread is not None:
            self._thread.join(timeout=5)


class PeerNode:
    def __init__(
        self,
        torrent_paths: Iterable[str | Path],
        data_dir: str | Path,
        host: str = "127.0.0.1",
        port: int = 0,
        peer_id: bytes | None = None,
        log_path: str | Path = "peer/logs/peer.log",
        corrupt_piece: int | None = None,
        status_interval: float = 0,
    ):
        self.peer_id = peer_id or (b"-PYBT0001-" + uuid.uuid4().hex[:10].encode("ascii"))
        if len(self.peer_id) != 20:
            raise ValueError("peer_id must be exactly 20 bytes")
        self.logger = EventLogger(log_path, "peer")
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((host, port))
        self._listener.listen(32)
        self._listener.settimeout(0.5)
        self.host, self.port = self._listener.getsockname()
        self._stop = threading.Event()
        self._accept_thread = threading.Thread(target=self._accept_loop, name="peer-accept", daemon=True)
        self.status_interval = status_interval
        self._status_thread: threading.Thread | None = None
        self.corrupt_piece = corrupt_piece
        self.sessions: dict[bytes, TorrentSession] = {}
        self._outgoing_lock = threading.Lock()
        for torrent_path in torrent_paths:
            path = Path(torrent_path)
            meta = MetaInfo.load(path)
            if meta.info_hash in self.sessions:
                raise ValueError(f"duplicate torrent in peer: {path}")
            session_log = Path(log_path).with_name(f"{Path(log_path).stem}_{meta.name.replace('/', '_')}.log")
            self.sessions[meta.info_hash] = TorrentSession(
                self,
                path,
                self.data_dir,
                EventLogger(session_log, "peer-session"),
                corrupt_piece=corrupt_piece,
            )
        if not self.sessions:
            raise ValueError("at least one torrent is required")
        self.logger.event("START", f"peer_id={self.peer_id!r} listening_on={self.host}:{self.port} torrents={len(self.sessions)}")

    def start(self) -> None:
        self._accept_thread.start()
        for session in self.sessions.values():
            session.start()
        if self.status_interval > 0:
            self._status_thread = threading.Thread(target=self._status_loop, name="peer-status", daemon=True)
            self._status_thread.start()
        print(f"PEER_READY peer_id={self.peer_id!r} host={self.host} port={self.port} torrents={len(self.sessions)}", flush=True)

    def _status_loop(self) -> None:
        while not self._stop.wait(self.status_interval):
            print(self.status_text(), flush=True)

    def status_text(self) -> str:
        lines = ["", "BITTORRENT STATUS", "=" * 48]
        for session in sorted(self.sessions.values(), key=lambda item: item.meta.name):
            completed = sum(session.store.available)
            total = len(session.meta.pieces)
            percent = 100 * completed / max(1, total)
            filled = int(percent // 5)
            bar = "#" * filled + "-" * (20 - filled)
            lines.append(
                f"Torrent: {session.meta.name}\n"
                f"Progress       [{bar}] {percent:5.1f}%\n"
                f"Pieces         {completed} / {total}\n"
                f"Peers           {len(session.connections)}\n"
                f"Downloaded     {session.client.downloaded} bytes\n"
                f"Uploaded       {session.client.uploaded} bytes"
            )
            lines.append("Connections")
            lines.append("-" * 48)
            for peer_id, connection in session.connections.items():
                state = "unchoked" if connection.remote_unchoked else "choked"
                lines.append(f"{peer_id!r}  {len(connection.remote_pieces)}/{total}  {state}")
        return "\n".join(lines)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                sock, address = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_incoming, args=(sock, address), daemon=True).start()

    def _handle_incoming(self, sock: socket.socket, address) -> None:
        try:
            sock.settimeout(10)
            handshake = recv_exact(sock, HANDSHAKE_LENGTH)
            info_hash, _ = parse_handshake(handshake)
            session = self.sessions.get(info_hash)
            if session is None:
                sock.close()
                return
            connection = PeerConnection(
                session,
                sock,
                f"{address[0]}:{address[1]}",
                incoming=True,
                prefetched_handshake=handshake,
            )
            connection.establish()
        except Exception as exc:
            self.logger.event("INCOMING_ERROR", f"endpoint={address} error={exc!r}")
            try:
                sock.close()
            except OSError:
                pass

    def connect_to_peer(self, session: TorrentSession, peer_id: bytes, ip: str, port: int) -> None:
        if peer_id == self.peer_id:
            return
        with session._lock:
            existing = session.connections.get(peer_id)
            if existing is not None and not existing.closed:
                return
        def worker() -> None:
            sock = None
            try:
                sock = socket.create_connection((ip, port), timeout=5)
                connection = PeerConnection(session, sock, f"{ip}:{port}", incoming=False)
                connection.establish(expected_peer_id=peer_id)
                self.logger.event("OUTGOING_CONNECTED", f"torrent={session.meta.name} endpoint={ip}:{port} peer_id={peer_id!r}")
            except Exception as exc:
                self.logger.event("CONNECT_ERROR", f"torrent={session.meta.name} endpoint={ip}:{port} error={exc!r}")
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        with self._outgoing_lock:
            threading.Thread(target=worker, name=f"connect-{session.meta.name}", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        for session in self.sessions.values():
            session.stop()
        try:
            self._listener.close()
        except OSError:
            pass
        if self._accept_thread.is_alive():
            self._accept_thread.join(timeout=2)
        if self._status_thread is not None:
            self._status_thread.join(timeout=2)
        self.logger.event("STOP", f"peer_id={self.peer_id!r} listening_on={self.host}:{self.port}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Threaded BitTorrent peer")
    parser.add_argument("--torrent", nargs="+", required=True, help="one or more .torrent files")
    parser.add_argument("--data-dir", default="peer/data")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--peer-id", default=None, help="exactly 20 ASCII/Latin-1 characters")
    parser.add_argument("--log", default="peer/logs/peer.log")
    parser.add_argument("--run-seconds", type=float, default=0, help="0 means run until interrupted")
    parser.add_argument("--corrupt-piece", type=int, default=None, help="corrupt one outgoing upload of this piece, for recovery testing")
    parser.add_argument("--status-interval", type=float, default=0, help="print a live status dashboard every N seconds")
    args = parser.parse_args()
    peer_id = args.peer_id.encode("latin-1") if args.peer_id else None
    node = PeerNode(
        args.torrent,
        args.data_dir,
        args.host,
        args.port,
        peer_id,
        args.log,
        corrupt_piece=args.corrupt_piece,
        status_interval=args.status_interval,
    )
    node.start()
    try:
        if args.run_seconds:
            time.sleep(args.run_seconds)
        else:
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        node.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
