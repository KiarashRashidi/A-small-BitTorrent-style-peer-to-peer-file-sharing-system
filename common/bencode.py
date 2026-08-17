"""Minimal, strict bencode encoder/decoder used by the project.

The implementation deliberately accepts and returns ``bytes`` for protocol
strings.  This matters for BitTorrent because ``info_hash`` and ``pieces``
are binary values and must not be decoded as text.
"""

from __future__ import annotations

from typing import Any


class BencodeError(ValueError):
    """Raised when a byte sequence is not valid bencode."""


def encode(value: Any) -> bytes:
    """Encode an int, bytes/string, list/tuple, or dictionary."""
    if isinstance(value, bool):
        raise TypeError("bool is not a bencode integer")
    if isinstance(value, int):
        return b"i" + str(value).encode("ascii") + b"e"
    if isinstance(value, str):
        value = value.encode("utf-8")
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return str(len(raw)).encode("ascii") + b":" + raw
    if isinstance(value, (list, tuple)):
        return b"l" + b"".join(encode(item) for item in value) + b"e"
    if isinstance(value, dict):
        normalized = []
        for key, item in value.items():
            if isinstance(key, str):
                key = key.encode("utf-8")
            if not isinstance(key, (bytes, bytearray, memoryview)):
                raise TypeError("bencode dictionary keys must be bytes or str")
            normalized.append((bytes(key), item))
        normalized.sort(key=lambda pair: pair[0])
        body = b"".join(encode(key) + encode(item) for key, item in normalized)
        return b"d" + body + b"e"
    raise TypeError(f"unsupported bencode type: {type(value).__name__}")


class _Decoder:
    def __init__(self, data: bytes):
        self.data = data
        self.index = 0

    def parse(self) -> Any:
        if self.index >= len(self.data):
            raise BencodeError("unexpected end of input")
        marker = self.data[self.index:self.index + 1]
        if marker == b"i":
            return self._integer()
        if marker == b"l":
            return self._list()
        if marker == b"d":
            return self._dictionary()
        if marker.isdigit():
            return self._bytes()
        raise BencodeError(f"invalid marker at offset {self.index}: {marker!r}")

    def _integer(self) -> int:
        self.index += 1
        end = self.data.find(b"e", self.index)
        if end < 0:
            raise BencodeError("unterminated integer")
        token = self.data[self.index:end]
        if not token or (token.startswith(b"-0") or (token.startswith(b"0") and token != b"0")):
            raise BencodeError("invalid integer")
        try:
            value = int(token)
        except ValueError as exc:
            raise BencodeError("invalid integer") from exc
        self.index = end + 1
        return value

    def _bytes(self) -> bytes:
        colon = self.data.find(b":", self.index)
        if colon < 0:
            raise BencodeError("byte string has no length separator")
        length_token = self.data[self.index:colon]
        if len(length_token) > 1 and length_token.startswith(b"0"):
            raise BencodeError("non-canonical byte string length")
        try:
            length = int(length_token)
        except ValueError as exc:
            raise BencodeError("invalid byte string length") from exc
        self.index = colon + 1
        end = self.index + length
        if end > len(self.data):
            raise BencodeError("byte string exceeds input")
        value = self.data[self.index:end]
        self.index = end
        return value

    def _list(self) -> list[Any]:
        self.index += 1
        result = []
        while True:
            if self.index >= len(self.data):
                raise BencodeError("unterminated list")
            if self.data[self.index:self.index + 1] == b"e":
                self.index += 1
                return result
            result.append(self.parse())

    def _dictionary(self) -> dict[bytes, Any]:
        self.index += 1
        result: dict[bytes, Any] = {}
        previous = None
        while True:
            if self.index >= len(self.data):
                raise BencodeError("unterminated dictionary")
            if self.data[self.index:self.index + 1] == b"e":
                self.index += 1
                return result
            key = self.parse()
            if not isinstance(key, bytes):
                raise BencodeError("dictionary key is not a byte string")
            if previous is not None and key <= previous:
                raise BencodeError("dictionary keys are not strictly sorted")
            previous = key
            result[key] = self.parse()


def decode(data: bytes | bytearray | memoryview) -> Any:
    """Decode one complete bencoded value."""
    raw = bytes(data)
    decoder = _Decoder(raw)
    value = decoder.parse()
    if decoder.index != len(raw):
        raise BencodeError(f"trailing data at offset {decoder.index}")
    return value


def text(value: bytes | str) -> str:
    """Decode a protocol byte string for display."""
    if isinstance(value, str):
        return value
    return value.decode("utf-8", errors="replace")
