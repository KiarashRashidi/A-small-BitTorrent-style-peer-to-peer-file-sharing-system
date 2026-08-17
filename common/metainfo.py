"""Metainfo creation, parsing, piece hashing, and safe file layout helpers."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .bencode import decode, encode, text


PIECE_HASH_BYTES = 20
DEFAULT_PIECE_LENGTH = 32 * 1024


def _key(mapping: dict[bytes, object], key: str):
    try:
        return mapping[key.encode("ascii")]
    except KeyError as exc:
        raise ValueError(f"metainfo missing key {key!r}") from exc


def _safe_name(name: str) -> str:
    name = name.replace("\\", "/")
    candidate = Path(name)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"unsafe torrent path: {name!r}")
    return str(candidate)


def _iter_file_chunks(paths: list[Path], chunk_size: int = 1024 * 1024) -> Iterable[bytes]:
    for path in paths:
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                yield chunk


def piece_hashes(paths: list[Path], piece_length: int) -> list[bytes]:
    """Hash a concatenated file stream, allowing pieces to cross file boundaries."""
    result: list[bytes] = []
    pending = bytearray()
    for chunk in _iter_file_chunks(paths):
        pending.extend(chunk)
        while len(pending) >= piece_length:
            result.append(hashlib.sha1(pending[:piece_length]).digest())
            del pending[:piece_length]
    if pending or not result:
        result.append(hashlib.sha1(pending).digest())
    return result


def build_torrent(
    source: str | Path | list[str | Path],
    output: str | Path,
    announce: str,
    piece_length: int = DEFAULT_PIECE_LENGTH,
    name: str | None = None,
) -> Path:
    """Create a canonical bencoded single- or multi-file metainfo file."""
    if piece_length <= 0:
        raise ValueError("piece_length must be positive")
    sources = [Path(item) for item in source] if isinstance(source, list) else [Path(source)]
    if not sources:
        raise ValueError("at least one source file is required")
    for path in sources:
        if not path.is_file():
            raise FileNotFoundError(path)
    if name is None:
        name = sources[0].name if len(sources) == 1 else "torrent-data"
    paths = []
    if len(sources) == 1:
        info: dict[str, object] = {
            "length": sources[0].stat().st_size,
            "name": name,
        }
        paths = sources
    else:
        info = {
            "files": [
                {"length": path.stat().st_size, "path": [path.name]}
                for path in sources
            ],
            "name": name,
        }
        paths = sources
    hashes = piece_hashes(paths, piece_length)
    info["piece length"] = piece_length
    info["pieces"] = b"".join(hashes)
    metainfo = {"announce": announce, "info": info}
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(encode(metainfo))
    return output_path


@dataclass(frozen=True)
class TorrentFile:
    path: str
    length: int
    offset: int


class MetaInfo:
    def __init__(self, raw: bytes, source_path: str | Path | None = None):
        value = decode(raw)
        if not isinstance(value, dict):
            raise ValueError("metainfo root must be a dictionary")
        info = _key(value, "info")
        if not isinstance(info, dict):
            raise ValueError("metainfo info must be a dictionary")
        announce = _key(value, "announce")
        if isinstance(announce, list):
            announce = announce[0]
        if not isinstance(announce, bytes):
            raise ValueError("announce must be a byte string or list")
        piece_length = _key(info, "piece length")
        pieces = _key(info, "pieces")
        if not isinstance(piece_length, int) or piece_length <= 0:
            raise ValueError("piece length must be a positive integer")
        if not isinstance(pieces, bytes) or len(pieces) % PIECE_HASH_BYTES:
            raise ValueError("pieces must be a multiple of 20 bytes")
        name = _key(info, "name")
        if not isinstance(name, bytes):
            raise ValueError("name must be a byte string")
        files: list[TorrentFile] = []
        if b"files" in info:
            entries = info[b"files"]
            if not isinstance(entries, list) or not entries:
                raise ValueError("files must be a non-empty list")
            offset = 0
            for item in entries:
                if not isinstance(item, dict):
                    raise ValueError("file entry must be a dictionary")
                length = item.get(b"length")
                path_parts = item.get(b"path")
                if not isinstance(length, int) or length < 0 or not isinstance(path_parts, list) or not path_parts:
                    raise ValueError("invalid multi-file entry")
                parts = []
                for part in path_parts:
                    if not isinstance(part, bytes):
                        raise ValueError("path components must be byte strings")
                    parts.append(_safe_name(text(part)))
                relative = str(Path(text(name), *parts))
                files.append(TorrentFile(relative, length, offset))
                offset += length
            total_length = offset
        else:
            length = _key(info, "length")
            if not isinstance(length, int) or length < 0:
                raise ValueError("length must be a non-negative integer")
            files.append(TorrentFile(_safe_name(text(name)), length, 0))
            total_length = length
        expected_count = max(1, (total_length + piece_length - 1) // piece_length)
        if len(pieces) // PIECE_HASH_BYTES != expected_count:
            raise ValueError(
                f"piece count mismatch: metadata has {len(pieces) // PIECE_HASH_BYTES}, expected {expected_count}"
            )
        self.raw = raw
        self.source_path = Path(source_path) if source_path else None
        self.announce = text(announce)
        self.info = info
        self.info_hash = hashlib.sha1(encode(info)).digest()
        self.name = text(name)
        self.piece_length = piece_length
        self.pieces = [pieces[i:i + PIECE_HASH_BYTES] for i in range(0, len(pieces), PIECE_HASH_BYTES)]
        self.files = files
        self.total_length = total_length

    @classmethod
    def load(cls, path: str | Path) -> "MetaInfo":
        path = Path(path)
        return cls(path.read_bytes(), path)

    def piece_size(self, index: int) -> int:
        if index < 0 or index >= len(self.pieces):
            raise IndexError(index)
        start = index * self.piece_length
        return min(self.piece_length, self.total_length - start)

    def layout(self, root: str | Path) -> list[tuple[Path, int, int]]:
        root = Path(root)
        return [(root / item.path, item.length, item.offset) for item in self.files]

    def summary(self) -> dict[str, object]:
        return {
            "announce": self.announce,
            "name": self.name,
            "info_hash": self.info_hash.hex(),
            "piece_length": self.piece_length,
            "piece_count": len(self.pieces),
            "total_length": self.total_length,
            "files": [item.path for item in self.files],
        }


def read_concatenated(layout: list[tuple[Path, int, int]], offset: int, length: int) -> bytes:
    result = bytearray()
    remaining = length
    cursor = offset
    for path, file_length, file_offset in layout:
        file_end = file_offset + file_length
        if cursor >= file_end or cursor + remaining <= file_offset:
            continue
        local_start = max(cursor, file_offset) - file_offset
        take = min(remaining, file_length - local_start)
        with path.open("rb") as stream:
            stream.seek(local_start)
            result.extend(stream.read(take))
        cursor += take
        remaining -= take
        if remaining == 0:
            break
    if len(result) != length:
        raise IOError(f"could not read {length} bytes at concatenated offset {offset}")
    return bytes(result)


def write_concatenated(layout: list[tuple[Path, int, int]], offset: int, data: bytes) -> None:
    remaining = memoryview(data)
    cursor = offset
    for path, file_length, file_offset in layout:
        file_end = file_offset + file_length
        if cursor >= file_end or cursor + len(remaining) <= file_offset:
            continue
        local_start = max(cursor, file_offset) - file_offset
        take = min(len(remaining), file_length - local_start)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("r+b") as stream:
            stream.seek(local_start)
            stream.write(remaining[:take])
        cursor += take
        remaining = remaining[take:]
        if not remaining:
            return
    if remaining:
        raise IOError(f"could not write {len(remaining)} bytes at concatenated offset {offset}")


def ensure_layout(layout: list[tuple[Path, int, int]]) -> None:
    for path, length, _ in layout:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("wb") as stream:
                stream.truncate(length)
        elif path.stat().st_size < length:
            with path.open("ab") as stream:
                stream.truncate(length)


def verify_pieces(meta: MetaInfo, root: str | Path) -> list[bool]:
    layout = meta.layout(root)
    ensure_layout(layout)
    result = []
    for index, expected in enumerate(meta.pieces):
        try:
            data = read_concatenated(layout, index * meta.piece_length, meta.piece_size(index))
        except (OSError, IOError):
            result.append(False)
            continue
        result.append(hashlib.sha1(data).digest() == expected)
    return result

