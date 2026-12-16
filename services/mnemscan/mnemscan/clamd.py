"""A small clamd client: PING, VERSION and INSTREAM over TCP, nothing else.

INSTREAM is clamd's own wire format: `zINSTREAM\\0`, then the bytes as chunks of `<4-byte big-endian
length><data>`, then a zero-length chunk. clamd answers with one or more NUL-terminated lines and closes:

    stream: OK
    stream: Win.Test.EICAR_HDB-1 FOUND              (ONE match: clamd's INSTREAM
                                                     reports the first and closes; the parser takes several)
    INSTREAM size limit exceeded. ERROR

No file name is ever sent: clamd sees bytes only, and logs nothing about whose they are.
"""
from __future__ import annotations

import socket
import struct
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

CHUNK = 1024 * 1024


class ClamdError(RuntimeError):
    """clamd could not be reached, or answered with an error rather than a verdict."""


@dataclass(frozen=True)
class EngineInfo:
    version: str
    db_version: str
    db_time: datetime          # UTC

    def as_record(self, heuristics: Iterable[str] = ()) -> dict:
        out = {"name": "clamav", "version": self.version, "db_version": self.db_version,
               "db_time": self.db_time.strftime("%Y-%m-%dT%H:%M:%SZ")}
        h = list(heuristics)
        if h:
            out["heuristics"] = h
        return out


def parse_version(line: str) -> EngineInfo:
    """`ClamAV 1.4.1/27470/Wed Nov 26 04:00:00 2026` → EngineInfo. clamd prints the database's build time
    in ctime form (a single-digit day is padded with a space), in the container's zone — UTC."""
    try:
        head, db_version, when = line.strip().strip("\0").split("/", 2)
        version = head.split(" ", 1)[1].strip()
        db_time = datetime.strptime(" ".join(when.split()), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    except (ValueError, IndexError):
        raise ClamdError(f"clamd's VERSION is not one this scanner reads: {line[:120]!r}") from None
    if not version or not db_version.isdigit():
        raise ClamdError(f"clamd's VERSION is not one this scanner reads: {line[:120]!r}")
    return EngineInfo(version=version, db_version=db_version, db_time=db_time)


class Clamd:
    def __init__(self, host: str = "127.0.0.1", port: int = 3310, *, timeout: float = 600.0):
        self.host, self.port, self.timeout = host, int(port), float(timeout)

    def _connect(self) -> socket.socket:
        try:
            return socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as e:
            raise ClamdError(f"clamd is not reachable ({type(e).__name__})") from None

    @staticmethod
    def _read_all(sock: socket.socket) -> str:
        parts = []
        while True:
            got = sock.recv(65536)
            if not got:
                break
            parts.append(got)
        return b"".join(parts).decode("utf-8", "replace")

    def _command(self, cmd: str) -> str:
        with self._connect() as s:
            try:
                s.sendall(f"z{cmd}\0".encode("ascii"))
                return self._read_all(s).strip("\0").strip()
            except OSError as e:
                raise ClamdError(f"clamd dropped the connection ({type(e).__name__})") from None

    def ping(self) -> bool:
        try:
            return self._command("PING") == "PONG"
        except ClamdError:
            return False

    def reload(self) -> None:
        """Re-read the signature files in the database dir (boot refreshes them from the mirror first)."""
        reply = self._command("RELOAD")
        if reply != "RELOADING":
            raise ClamdError(f"clamd: {reply[:200]}")

    def version(self) -> EngineInfo:
        return parse_version(self._command("VERSION"))

    def instream(self, chunks: Iterable[bytes]) -> list:
        """Scan the bytes `chunks` yields; return the names clamd matched (empty = nothing found). Raises
        ClamdError for anything that is not a verdict (size limit, a dropped socket, an unreadable reply)."""
        with self._connect() as s:
            try:
                s.sendall(b"zINSTREAM\0")
                for chunk in chunks:
                    for i in range(0, len(chunk), CHUNK):
                        piece = chunk[i:i + CHUNK]
                        s.sendall(struct.pack(">I", len(piece)) + piece)
                s.sendall(struct.pack(">I", 0))
                reply = self._read_all(s)
            except OSError as e:
                raise ClamdError(f"clamd dropped the stream ({type(e).__name__})") from None
        return parse_instream(reply)


def parse_instream(reply: str) -> list:
    lines = [ln.strip() for ln in reply.split("\0") if ln.strip()]
    if not lines:
        raise ClamdError("clamd answered nothing")
    found = []
    for ln in lines:
        if ln == "stream: OK":
            continue
        if ln.startswith("stream: ") and ln.endswith(" FOUND"):
            found.append(ln[len("stream: "):-len(" FOUND")].strip())
            continue
        raise ClamdError(f"clamd: {ln[:200]}")
    return found


def kind_of(name: str) -> str:
    """A clamd match → a finding kind. Every `Heuristics.*` is a heuristic, `Heuristics.Limits.Exceeded.*`
    included: clamd stopped reading inside the file, which the sender controls (a zip of 10,001 entries), so
    the file is held as suspicious, never admitted as "partial"."""
    return "heuristic" if name.startswith("Heuristics.") else "signature"
