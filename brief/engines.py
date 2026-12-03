"""Start and stop the one model server that fits on this GPU."""

import logging
import subprocess
import time
from datetime import datetime

from brief import activity
from brief.summarize import SummaryError


log = logging.getLogger("brief")

OLLAMA = "ollama.service"
UNITS = {
    "main": "strata-main.service",
    "ocr": "vllm-ocr.service",
}
# The old summary server. Stop it so it cannot keep the card while Strata starts.
LEGACY = ("vllm-main.service",)
START_BUDGET = 600
_current = None


def _systemctl(*args, timeout=90):
    return subprocess.run(
        ["systemctl", "--user", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def unit_state(unit):
    result = _systemctl("is-active", unit, timeout=5)
    return (result.stdout or "unknown").strip() or "unknown"


def is_active(unit):
    return unit_state(unit) in {"active", "activating"}


def failure_text(unit, since=None):
    """The last useful error from a model unit, short enough to show on the page."""
    if since:
        command = ["journalctl", "--user", "-u", unit, "--since", since, "--no-pager", "-o", "cat"]
    else:
        command = ["journalctl", "--user", "-u", unit, "-n", "80", "--no-pager", "-o", "cat"]
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )
    except Exception:
        return "The model server stopped while starting."
    fallback = None
    for line in reversed((result.stdout or "").splitlines()):
        if "ValueError:" in line:
            text = line.split("ValueError:", 1)[1].strip()
            if text:
                return text[:400]
        if fallback is None and "RuntimeError:" in line:
            text = line.split("RuntimeError:", 1)[1].strip()
            if text:
                fallback = text[:400]
    return fallback or "The model server stopped while starting."


def ready(settings, kind):
    import urllib.request

    base = settings.vllm_url if kind == "main" else settings.ocr_url
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/models", timeout=3) as response:
            return response.status == 200
    except Exception:
        return False


def _stop(unit):
    if is_active(unit):
        log.info("stopping %s", unit)
        _systemctl("stop", unit, timeout=120)


def reset_failed():
    """Allow a failed model unit to start again. systemd otherwise refuses after two quick exits."""
    _systemctl("reset-failed", UNITS["main"], UNITS["ocr"], timeout=15)


def stop_all():
    """Free the GPU. Safe to call when the units are already stopped."""
    global _current
    _stop(UNITS["main"])
    _stop(UNITS["ocr"])
    for unit in LEGACY:
        _stop(unit)
    _stop(OLLAMA)
    _current = None


def _halt_if_stopped():
    from brief.jobs import Stopped, interrupted, stop_requested

    if stop_requested() or interrupted():
        raise Stopped()


def ensure(settings, kind):
    """Leave `kind` (`main` or `ocr`) answering /models. Stop everything else first."""
    global _current
    if kind not in UNITS:
        raise SummaryError(f"Unknown model kind {kind}")
    other = "ocr" if kind == "main" else "main"
    activity.begin_prepare(f"starting the {kind} model")
    try:
        _halt_if_stopped()
        _stop(OLLAMA)
        _stop(UNITS[other])
        for unit in LEGACY:
            _stop(unit)
        if ready(settings, kind):
            _current = kind
            return kind
        _halt_if_stopped()
        if unit_state(UNITS[kind]) == "failed":
            reset_failed()
        _stop(UNITS[kind])
        _halt_if_stopped()
        log.info("starting %s", UNITS[kind])
        started = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        _systemctl("start", UNITS[kind], timeout=60)
        deadline = time.time() + START_BUDGET
        while time.time() < deadline:
            _halt_if_stopped()
            if ready(settings, kind):
                _current = kind
                log.info("%s is ready", UNITS[kind])
                return kind
            state = unit_state(UNITS[kind])
            if state in {"failed", "inactive"}:
                raise SummaryError(failure_text(UNITS[kind], started))
            # The parent process can stay active after the engine has already exited.
            noticed = failure_text(UNITS[kind], started)
            if noticed != "The model server stopped while starting.":
                raise SummaryError(noticed)
            time.sleep(2)
        raise SummaryError(failure_text(UNITS[kind], started))
    finally:
        activity.end_prepare()


def restart_current(settings):
    """Reload the model that was started for the job in progress."""
    kind = _current or "main"
    unit = UNITS[kind]
    log.warning("restarting %s after a GPU error", unit)
    _stop(unit)
    _systemctl("start", unit, timeout=60)
    deadline = time.time() + 120
    while time.time() < deadline:
        if ready(settings, kind):
            return True
        time.sleep(2)
    return False


def current():
    return _current
