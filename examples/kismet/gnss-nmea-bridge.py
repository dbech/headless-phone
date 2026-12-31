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
import pathlib
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
from typing import Any, Callable

_THIS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import kismet_config as _kismet_config

DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 10110
MAX_CLIENTS = 8

_wait_interruptible = _kismet_config.wait_interruptible


def is_valid_nmea_sentence(line: str) -> bool:
    """Validate strict ASCII NMEA 0183 `$...*HH` checksum."""
    return _kismet_config.verify_nmea_checksum(line) is not None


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
        try:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((self.host, self.port))
            srv.listen(self.max_clients)
            srv.setblocking(False)
        except BaseException:
            srv.close()
            raise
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
        payload = (line.strip() + "\r\n").encode("ascii")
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
    wake = _kismet_config.SignalSafeWake()

    def is_stopped() -> bool:
        return sig_stop[0] or (stop_event is not None and stop_event.is_set())

    def _on_signal(_signum: int, _frame: object) -> None:
        # Strictly lock-free signal handler: never call threading.Event.set() or
        # acquire any lock from signal context.
        sig_stop[0] = True
        wake.set()

    prev_int: Any = None
    prev_term: Any = None
    broadcaster = NmeaTcpBroadcaster(host=host, port=port)
    spawn = popen_factory or subprocess.Popen
    try:
        if install_signals:
            prev_int = signal.signal(signal.SIGINT, _on_signal)
            prev_term = signal.signal(signal.SIGTERM, _on_signal)

        broadcaster.start()
        print(f"[kismet-gnss] serving NMEA 0183 on tcp://{host}:{broadcaster.bound_port}", flush=True)

        while not is_stopped():
            proc = spawn(
                [ctl, "nmea", "--duration", "0", "--raw"],
                stdout=subprocess.PIPE,
                stderr=sys.stderr,
            )
            try:
                if proc.stdout is not None and not is_stopped():
                    pump_fd_stream(proc.stdout.fileno(), broadcaster, is_stopped, wake_fd=wake.read_fd)
            finally:
                _terminate_child(proc)

            if not is_stopped():
                print(
                    f"[kismet-gnss] gnss-ctl exited (rc={proc.returncode}); restarting in {restart_delay_s:.1f}s",
                    file=sys.stderr,
                    flush=True,
                )
                _wait_interruptible(restart_delay_s, wake.read_fd, is_stopped)
    finally:
        broadcaster.close()
        if prev_int is not None:
            signal.signal(signal.SIGINT, prev_int)
        if prev_term is not None:
            signal.signal(signal.SIGTERM, prev_term)
        wake.close()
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
