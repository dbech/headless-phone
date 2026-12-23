#!/usr/bin/env python3
"""Loopback TCP NMEA 0183 bridge for headless-phone GNSS (`gnss-ctl`) -> Kismet `gps=tcp`.

Spawns `gnss-ctl nmea --duration 0 --raw` and fans valid NMEA 0183 sentences
out over a local TCP server (default `127.0.0.1:10110`) so Kismet can geo-tag
passive RF observations via `gps=tcp:host=127.0.0.1,port=10110`.

Works uniformly across Pixel 6 Pro (`raven`, Broadcom BCM47765) and Qualcomm
mainline devices (`pdx223` / SM8450, QMI LOC over QRTR) wherever `gnss-ctl`
and supported GNSS hardware are present.

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable

DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 10110
MAX_CLIENTS = 8


def is_valid_nmea_sentence(line: str) -> bool:
    """Validate standard NMEA 0183 `$...*HH` checksum."""
    s = line.strip()
    if not s.startswith("$") or "*" not in s:
        return False
    body, csum = s[1:].rsplit("*", 1)
    if len(csum) != 2 or not body:
        return False
    try:
        expected = int(csum, 16)
    except ValueError:
        return False
    calc = 0
    for ch in body.encode("ascii", errors="ignore"):
        calc ^= ch
    return calc == expected


def format_nmea_wire(line: str) -> bytes:
    """Normalize a verified NMEA sentence to CRLF-terminated ASCII bytes."""
    return (line.strip() + "\r\n").encode("ascii", errors="ignore")


class NmeaTcpBroadcaster:
    """Thread-safe loopback TCP server that broadcasts NMEA sentences to Kismet."""

    def __init__(self, host: str = DEFAULT_BIND, port: int = DEFAULT_PORT, max_clients: int = MAX_CLIENTS) -> None:
        self.host = host
        self.port = port
        self.max_clients = max_clients
        self._sock: socket.socket | None = None
        self._clients: list[socket.socket] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._accept_thread: threading.Thread | None = None

    @property
    def bound_port(self) -> int:
        if self._sock is None:
            return self.port
        return int(self._sock.getsockname()[1])

    def start(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.host, self.port))
        srv.listen(self.max_clients)
        srv.setblocking(False)
        self._sock = srv
        self._stop.clear()
        self._accept_thread = threading.Thread(target=self._accept_loop, name="nmea-accept", daemon=True)
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                rlist, _, _ = select.select([self._sock], [], [], 0.25)
            except OSError:
                break
            if not rlist:
                continue
            try:
                conn, _addr = self._sock.accept()
            except OSError:
                continue
            conn.setblocking(False)
            with self._lock:
                if len(self._clients) >= self.max_clients:
                    oldest = self._clients.pop(0)
                    try:
                        oldest.close()
                    except OSError:
                        pass
                self._clients.append(conn)

    def broadcast_line(self, line: str) -> int:
        """Broadcast a valid NMEA sentence to all connected clients. Returns client count."""
        if not is_valid_nmea_sentence(line):
            return 0
        payload = format_nmea_wire(line)
        sent_to = 0
        dead: list[socket.socket] = []
        with self._lock:
            for conn in self._clients:
                try:
                    conn.sendall(payload)
                    sent_to += 1
                except OSError:
                    dead.append(conn)
            for conn in dead:
                if conn in self._clients:
                    self._clients.remove(conn)
                try:
                    conn.close()
                except OSError:
                    pass
        return sent_to

    def close(self) -> None:
        self._stop.set()
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=1.5)
        with self._lock:
            for conn in self._clients:
                try:
                    conn.close()
                except OSError:
                    pass
            self._clients.clear()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def pump_lines(lines: Iterable[str], broadcaster: NmeaTcpBroadcaster, stop_event: threading.Event) -> int:
    """Forward valid NMEA lines from an iterator until EOF or stop_event."""
    forwarded = 0
    for raw in lines:
        if stop_event.is_set():
            break
        if is_valid_nmea_sentence(raw):
            broadcaster.broadcast_line(raw)
            forwarded += 1
    return forwarded


def pump_fd_stream(
    fd: int,
    broadcaster: NmeaTcpBroadcaster,
    is_stopped: Callable[[], bool],
    *,
    wake_fd: int | None = None,
) -> int:
    """Non-blocking line reader over a pipe fd that wakes promptly on is_stopped or wake_fd."""
    forwarded = 0
    buf = bytearray()
    watch = [fd] if wake_fd is None else [fd, wake_fd]
    while not is_stopped():
        try:
            rlist, _, _ = select.select(watch, [], [], 0.25)
        except (OSError, ValueError):
            break
        if wake_fd is not None and wake_fd in rlist:
            break
        if fd not in rlist:
            continue
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        buf.extend(chunk)
        while b"\n" in buf:
            raw_line, _, rest = buf.partition(b"\n")
            buf = bytearray(rest)
            line = raw_line.decode("ascii", errors="ignore")
            if is_valid_nmea_sentence(line):
                broadcaster.broadcast_line(line)
                forwarded += 1
        if len(buf) > 16384:
            buf.clear()
    return forwarded


def _wait_interruptible(seconds: float, wake_fd: int, is_stopped: Callable[[], bool]) -> None:
    """Sleep up to `seconds` while waking immediately on wake_fd or is_stopped()."""
    deadline = time.monotonic() + max(0.0, seconds)
    while not is_stopped():
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            rlist, _, _ = select.select([wake_fd], [], [], min(0.25, rem))
        except (OSError, ValueError):
            break
        if rlist:
            break


def _terminate_child(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass


def run_bridge(
    *,
    host: str = DEFAULT_BIND,
    port: int = DEFAULT_PORT,
    gnss_ctl_bin: str | None = None,
    restart_delay_s: float = 3.0,
    stop_event: threading.Event | None = None,
    install_signals: bool = True,
    popen_factory: Callable[..., subprocess.Popen[bytes]] | None = None,
) -> int:
    ctl = gnss_ctl_bin or shutil.which("gnss-ctl") or "/usr/local/bin/gnss-ctl"
    if popen_factory is None and not os.path.exists(ctl):
        print(f"[kismet-gnss] ERROR: gnss-ctl not found at {ctl}", file=sys.stderr)
        return 2

    sig_stop = [False]
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def is_stopped() -> bool:
        return sig_stop[0] or (stop_event is not None and stop_event.is_set())

    def _on_signal(_signum: int, _frame: object) -> None:
        # Strictly lock-free signal handler: never call threading.Event.set() or
        # acquire any lock from signal context.
        sig_stop[0] = True
        try:
            os.write(wake_w, b"\x01")
        except OSError:
            pass

    prev_int = None
    prev_term = None
    if install_signals:
        prev_int = signal.signal(signal.SIGINT, _on_signal)
        prev_term = signal.signal(signal.SIGTERM, _on_signal)

    broadcaster = NmeaTcpBroadcaster(host=host, port=port)
    broadcaster.start()
    print(f"[kismet-gnss] serving NMEA 0183 on tcp://{host}:{broadcaster.bound_port}", flush=True)

    spawn = popen_factory or subprocess.Popen
    try:
        while not is_stopped():
            proc = spawn(
                [ctl, "nmea", "--duration", "0", "--raw"],
                stdout=subprocess.PIPE,
                stderr=sys.stderr,
            )
            try:
                if proc.stdout is not None and not is_stopped():
                    pump_fd_stream(proc.stdout.fileno(), broadcaster, is_stopped, wake_fd=wake_r)
            finally:
                _terminate_child(proc)

            if not is_stopped():
                print(
                    f"[kismet-gnss] gnss-ctl exited (rc={proc.returncode}); restarting in {restart_delay_s:.1f}s",
                    file=sys.stderr,
                    flush=True,
                )
                _wait_interruptible(restart_delay_s, wake_r, is_stopped)
    finally:
        broadcaster.close()
        if install_signals and prev_int is not None and prev_term is not None:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
        for fd in (wake_r, wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gnss-nmea-bridge.py",
        description="Serve headless-phone gnss-ctl NMEA 0183 sentences to Kismet over loopback TCP",
    )
    p.add_argument("--bind", default=DEFAULT_BIND, help="Loopback bind IP (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="TCP port (default: 10110)")
    p.add_argument("--gnss-ctl", default=None, help="Explicit path to gnss-ctl binary")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_bridge(host=args.bind, port=args.port, gnss_ctl_bin=args.gnss_ctl)


if __name__ == "__main__":
    raise SystemExit(main())
