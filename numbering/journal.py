"""Append-only journal with checksums and torn-tail detection.

Each record is one line::

    <seq>|<crc32 hex>|<json payload>\\n

`append` writes and, when `fsync=True`, flushes to stable storage before
returning.  `replay` walks records in order and stops at the first damaged or
truncated line, returning the valid prefix and the number of ignored trailing
bytes.  Recovery therefore always lands on a record boundary; a half-written
last record is never mistaken for a committed one.

`Journal` owns no in-memory copy of the history.  Re-opening the same path
and calling `load()` reconstructs the service exactly.
"""

import json
import os
import zlib


class Journal:
    def __init__(self, path, fsync=True):
        self.path = os.path.abspath(path)
        self.fsync = fsync
        self.seq = 0
        self._fh = None
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._ensure_file()

    def _ensure_file(self):
        if not os.path.exists(self.path):
            open(self.path, "ab").close()

    # -- write -------------------------------------------------------------
    def append(self, payload):
        if self._fh is None or self._fh.closed:
            self._fh = open(self.path, "ab", buffering=0)
        seq = self.seq + 1
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        line = f"{seq}|{zlib.crc32(body.encode()) & 0xFFFFFFFF:08x}|{body}\n"
        self._fh.write(line.encode())
        if self.fsync:
            os.fsync(self._fh.fileno())
        self.seq = seq
        return seq

    def close(self):
        if self._fh is not None and not self._fh.closed:
            self._fh.close()

    # -- recovery ----------------------------------------------------------
    def replay(self):
        """Return ``(records, torn_bytes)``: valid prefix and ignored tail."""
        self._ensure_file()
        with open(self.path, "rb") as fh:
            raw = fh.read()
        records, expected, pos = [], 1, 0
        while pos < len(raw):
            start = pos
            end = raw.find(b"\n", start)
            if end < 0:
                return records, len(raw) - start
            line = raw[start:end]
            try:
                seq_s, crc_s, body = line.decode().split("|", 2)
                seq, crc = int(seq_s), int(crc_s, 16)
            except (UnicodeDecodeError, ValueError):
                return records, len(raw) - start
            payload = body.encode()
            if seq != expected or (zlib.crc32(payload) & 0xFFFFFFFF) != crc:
                return records, len(raw) - start
            try:
                records.append(json.loads(body))
            except json.JSONDecodeError:
                return records, len(raw) - start
            expected += 1
            pos = end + 1
        return records, 0

    def load(self):
        """Read all valid records and adopt the next sequence number."""
        records, torn = self.replay()
        self.seq = len(records)
        return records, torn

    def truncate_torn(self):
        """Drop a damaged tail so new appends follow the last good record."""
        records, torn = self.replay()
        if torn:
            self.close()
            valid_len = os.path.getsize(self.path) - torn
            with open(self.path, "r+b") as fh:
                fh.truncate(valid_len)
                fh.flush()
                if self.fsync:
                    os.fsync(fh.fileno())
        self.seq = len(records)
        return torn
