"""Bounded JSON-lines framing and field helpers for CLI adapter output."""

import json
import math

FRAME_LIMIT = 1024 * 1024
DIAGNOSTIC_LIMIT = 2048
MAX_SAFE_INTEGER = 2**53 - 1


def json_frame(data):
    try:
        event = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return event if type(event) is dict else None


def bounded_text(value, limit):
    if type(value) is not str:
        return ""
    return value[:limit].encode("utf-8", "replace").decode("utf-8")


def nonnegative_int(value, *, scale=1):
    if (type(value) not in (int, float) or not 0 <= value <= MAX_SAFE_INTEGER / scale
            or (type(value) is float and not math.isfinite(value))):
        return None
    return int(round(value * scale)) if scale != 1 else int(value)


def token_total(usage, *fields):
    if type(usage) is not dict:
        return 0
    total = 0
    for key in fields:
        value = usage.get(key)
        if type(value) is int and 0 <= value <= MAX_SAFE_INTEGER:
            total += value
    return min(MAX_SAFE_INTEGER, total)


class JsonLines:
    def __init__(self, on_line, limit=FRAME_LIMIT):
        self._on_line = on_line
        self._limit = limit
        self._pending = bytearray()
        self._discard = False

    def feed(self, data):
        start = 0
        while start < len(data):
            end = data.find(b"\n", start)
            stop = len(data) if end < 0 else end
            if not self._discard:
                if len(self._pending) + stop - start <= self._limit:
                    self._pending.extend(data[start:stop])
                else:
                    self._pending.clear()
                    self._discard = True
            if end < 0:
                break
            self.finish()
            start = end + 1

    def finish(self):
        if self._pending:
            self._on_line(bytes(self._pending))
            self._pending.clear()
        self._discard = False
