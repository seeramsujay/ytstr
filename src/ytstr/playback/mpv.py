"""One mpv process, controlled over a private socket.

mpv inherits one end of a socketpair rather than listening on a path. There is
no predictable file in /tmp for another user to connect to, nothing to wait for
at startup, and mpv exits by itself if this process dies for any reason.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import subprocess
import threading
from collections.abc import Callable, Sequence
from typing import Any

logger = logging.getLogger(__name__)

_FLAGS = [
    "--idle=yes",
    "--no-terminal",
    "--no-video",
    "--audio-display=no",
    "--ytdl=no",
    # Behaviour the player depends on, whatever the user's mpv.conf says.
    "--keep-open=no",
    "--loop-file=no",
    "--loop-playlist=no",
    "--shuffle=no",
    "--pause=no",
    "--resume-playback=no",
    "--save-position-on-quit=no",
    "--gapless-audio=yes",
    # mpv's defaults let the network cache grow to 200 MB.
    "--demuxer-max-bytes=8MiB",
    "--demuxer-max-back-bytes=4MiB",
]


class MpvError(RuntimeError):
    """mpv could not be started."""


class Mpv:
    """mpv subprocess plus a thread-safe request/response and event client.

    ``on_event`` is called on the reader thread and must not block or send
    commands. A final ``{"event": "disconnected"}`` is delivered if mpv goes away.
    """

    def __init__(self, on_event: Callable[[dict[str, Any]], None], ipc_socket: str | None = None):
        self._on_event = on_event
        self._lock = threading.Lock()
        self._pending: dict[int, _Reply] = {}
        self._next_id = 0
        self._closed = False

        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        cmd = ["mpv", *_FLAGS, f"--input-ipc-client=fd://{theirs.fileno()}"]
        if ipc_socket:  # additional public socket, for the user's own scripts
            cmd.append(f"--input-ipc-server={ipc_socket}")
        try:
            self._proc = subprocess.Popen(
                cmd,
                pass_fds=[theirs.fileno()],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as e:
            ours.close()
            raise MpvError("mpv is not installed or could not be started") from e
        finally:
            theirs.close()

        self._sock = ours
        self._reader = threading.Thread(target=self._read, daemon=True, name="ytstr-mpv")
        self._reader.start()

    @property
    def pid(self) -> int:
        return self._proc.pid

    def _read(self) -> None:
        with contextlib.suppress(OSError), self._sock.makefile("rb") as stream:
            for line in stream:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "event" in msg:
                    self._on_event(msg)
                    continue
                with self._lock:
                    reply = self._pending.pop(msg.get("request_id"), None)
                if reply:
                    reply.set(msg)
        with self._lock:
            waiting, self._pending = list(self._pending.values()), {}
            closed = self._closed
        for reply in waiting:
            reply.set(None)
        if not closed:
            self._on_event({"event": "disconnected"})

    def request(self, command: Sequence[Any], timeout: float = 2.0) -> dict[str, Any] | None:
        """Send a command and wait for mpv's reply. None if there wasn't one."""
        reply = _Reply()
        with self._lock:
            if self._closed:
                return None
            self._next_id += 1
            rid = self._next_id
            self._pending[rid] = reply
            data = json.dumps({"command": list(command), "request_id": rid}).encode() + b"\n"
            try:
                self._sock.sendall(data)
            except OSError:
                del self._pending[rid]
                return None
        if not reply.wait(timeout):
            with self._lock:
                self._pending.pop(rid, None)
            logger.debug("mpv did not answer %s", command)
        return reply.msg

    def command(self, *args: Any) -> bool:
        msg = self.request(args)
        return msg is not None and msg.get("error") == "success"

    def get(self, prop: str, default: Any = None) -> Any:
        msg = self.request(["get_property", prop])
        if msg is None or msg.get("error") != "success" or msg.get("data") is None:
            return default
        return msg["data"]

    def set(self, prop: str, value: Any) -> bool:
        return self.command("set_property", prop, value)

    def observe(self, prop: str, ident: int) -> None:
        self.command("observe_property", ident, prop)

    def load(self, url: str, flags: str) -> int | None:
        """Queue a file; returns the id mpv's events will refer to it by."""
        msg = self.request(["loadfile", url, flags])
        if msg is None or msg.get("error") != "success":
            return None
        return (msg.get("data") or {}).get("playlist_entry_id")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)  # mpv quits when its client hangs up
        try:
            self._proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        if threading.current_thread() is not self._reader:
            self._reader.join(timeout=1.0)
        self._sock.close()


class _Reply:
    def __init__(self) -> None:
        self.msg: dict[str, Any] | None = None
        self._ready = threading.Event()

    def set(self, msg: dict[str, Any] | None) -> None:
        self.msg = msg
        self._ready.set()

    def wait(self, timeout: float) -> bool:
        return self._ready.wait(timeout)


def edl(*segments: tuple[str | os.PathLike[str], float, float | None]) -> str:
    """An mpv URL playing parts of several files back to back.

    Each segment is (path, start, length), where length None means to the end.
    """
    parts = []
    for path, start, length in segments:
        raw = str(path)
        part = f"%{len(raw.encode())}%{raw},{start:.6f}"
        parts.append(part if length is None else f"{part},{length:.6f}")
    return "edl://" + ";".join(parts)
