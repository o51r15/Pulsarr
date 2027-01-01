"""bencode.py — minimal bencode decoder for tracker responses (decode only)."""

from __future__ import annotations


class BencodeError(ValueError):
    pass


def decode(data: bytes, max_depth: int = 16):
    """Decodes one bencoded value from the start of `data`. Trailing bytes are ignored."""
    value, _ = _decode(data, 0, max_depth)
    return value


def _decode(data: bytes, i: int, depth: int):
    if depth < 0 or i >= len(data):
        raise BencodeError("truncated or too deeply nested")
    c = data[i:i + 1]
    if c == b"i":
        end = data.find(b"e", i)
        if end < 0:
            raise BencodeError("unterminated integer")
        try:
            return int(data[i + 1:end]), end + 1
        except ValueError as exc:
            raise BencodeError("bad integer") from exc
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            item, i = _decode(data, i, depth - 1)
            out.append(item)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            key, i = _decode(data, i, depth - 1)
            if not isinstance(key, bytes):
                raise BencodeError("dictionary key is not a string")
            out[key], i = _decode(data, i, depth - 1)
        return out, i + 1
    if c.isdigit():
        colon = data.find(b":", i)
        if colon < 0 or colon - i > 10:
            raise BencodeError("bad string length")
        try:
            length = int(data[i:colon])
        except ValueError as exc:
            raise BencodeError("bad string length") from exc
        end = colon + 1 + length
        if end > len(data):
            raise BencodeError("truncated string")
        return data[colon + 1:end], end
    raise BencodeError("not bencoded")
