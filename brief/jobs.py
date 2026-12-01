"""One GPU job at a time, shared by inbound HTTP and the poll loop."""

import contextlib
import os
import socket
import subprocess
import threading
import time

from brief import activity, config, engines


class Busy(Exception):
    pass


class Stopped(Exception):
    """The operator stopped the queue. Nothing from this job was saved."""


_LOCK = threading.Lock()
_STOP = threading.Event()
_YIELD = threading.Event()
_INTERRUPT = threading.Event()
_SOCKETS = set()
_SOCKET_LOCK = threading.Lock()
# A document extraction may wait, then run, for two hours.
STIR_WAIT = 2 * 60 * 60


def stop_requested():
    return _STOP.is_set() or (config.CONFIG_DIR / "stopped").exists()


def watch_socket(sock):
    """Remember a model connection so Stop can close it."""
    if sock is None:
        return
    with _SOCKET_LOCK:
        _SOCKETS.add(sock)
    if stop_requested():
        _cut(sock)


def unwatch_socket(sock):
    if sock is None:
        return
    with _SOCKET_LOCK:
        _SOCKETS.discard(sock)


def _cut(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        sock.close()
    except Exception:
        pass


def request_stop():
    """Ask the running model call to end, and close its connection."""
    _STOP.set()
    _cut_sockets()


def clear_stop():
    _STOP.clear()


def yield_requested():
    """A document is waiting. Do not start another article."""
    return _YIELD.is_set()


def interrupted():
    """A document asked to take the GPU now."""
    return _INTERRUPT.is_set()


def clear_interrupt():
    _INTERRUPT.clear()


def hold_for_document(mode):
    """Keep the queue from starting another article. `force` also cuts the model call.

    `slow` does not hold the queue. The caller waits until the process is idle,
    then holds it.
    """
    if mode not in {"stir", "force", "slow"}:
        raise ValueError("mode must be stir, force, or slow")
    if mode == "slow":
        return
    _YIELD.set()
    if mode == "force":
        _INTERRUPT.set()
        _cut_sockets()


def wait_until_idle(settings, timeout):
    """Return once the work state is idle. The queue keeps running until then."""
    from brief import activity

    deadline = time.time() + timeout
    while time.time() < deadline:
        if stop_requested():
            raise Stopped()
        phase = activity.view(settings)
        if phase.get("state") == "idle":
            _YIELD.set()
            if activity.view(settings).get("state") == "idle":
                return
            _YIELD.clear()
        time.sleep(2)
    raise Busy()


def release_document():
    _YIELD.clear()
    _INTERRUPT.clear()


def _cut_sockets():
    with _SOCKET_LOCK:
        socks = list(_SOCKETS)
    for sock in socks:
        _cut(sock)


@contextlib.contextmanager
def priority(mode):
    """Hold the queue for one document.

    `stir` lets the article already running finish and does not start the next one.
    `force` closes that article's model call so this document can take the GPU.
    `slow` leaves the queue alone. Call `wait_until_idle` before entering.
    """
    hold_for_document(mode)
    try:
        yield
    finally:
        release_document()


def checkpoint():
    if stop_requested():
        raise Stopped()


def _inhibit(kind):
    return subprocess.Popen(
        [
            "systemd-inhibit",
            "--what=sleep:idle",
            "--who=brief",
            "--why",
            f"Running a {kind} job",
            "--mode=block",
            "sleep",
            "infinity",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _release_inhibit(process):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()


@contextlib.contextmanager
def session(kind, settings, *, model=None, timeout=300, ensure_fn=None):
    """Hold the job lock. `model` is `main`, `ocr`, or None when no GPU server is required."""
    checkpoint()
    if not _LOCK.acquire(timeout=timeout):
        raise Busy()
    inhibit = _inhibit(kind)
    busy = config.CONFIG_DIR / "busy"
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    busy.write_text(str(os.getpid()), encoding="utf-8")
    (config.CONFIG_DIR / "last-request").write_text(str(time.time()), encoding="utf-8")
    started = False
    try:
        if model:
            (ensure_fn or engines.ensure)(settings, model)
        checkpoint()
        activity.begin_job(kind)
        started = True
        yield
    finally:
        try:
            busy.unlink(missing_ok=True)
            activity.set_poll(empty_polls=0, sleep_armed=False)
            if started:
                activity.end_job()
        finally:
            _release_inhibit(inhibit)
            (config.CONFIG_DIR / "last-request").write_text(str(time.time()), encoding="utf-8")
            _LOCK.release()
