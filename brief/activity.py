"""Work lifecycle another program can read before it suspends this computer.

States, in order of priority:

- working: a summary, OCR, or chat call is in progress
- preparing: a model server is loading or a warmup is running
- completed: the last job finished and the short settle window is still open
- idle: nothing is in flight and the settle window has passed

Only `idle` can become sleep_ok. The settle window keeps the machine awake
long enough for the response to leave and for a follow-up call to start.
"""

import json
import os
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timezone

from brief import config


# Long enough for the HTTP response to finish and a second call to arrive.
# Short enough that a sleeper does not wait out the desktop idle timer.
SETTLE_SECONDS = 45

_LOCK = threading.Lock()
_jobs = 0
_job_name = None
_preparing = 0
_prepare_reason = None
_completed_at = None
_state = "preparing"
_since = time.time()
_engines = {"at": 0.0, "preparing": True, "reason": "the model server is starting", "models": {"main": False, "ocr": False}}
_poll = {
    "sleep_armed": False,
    "empty_polls": 0,
    "empty_target": 3,
    "last_poll": None,
    "last_error": None,
    "outbox": 0,
    "paused": False,
    "stopped": False,
    "forced": [],
    "forcing": None,
    "step": None,
    "article_title": None,
    "article_id": None,
    "article_channel": None,
    "article_language": None,
    "article_publisher": None,
    "article_published_at": None,
}


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).astimezone().isoformat(timespec="seconds")


def _http_ok(url):
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            return response.status == 200
    except Exception:
        return False


def _engine_probe(settings):
    """True while a vLLM unit is starting or loaded but not answering yet."""
    now = time.time()
    cached = dict(_engines)
    if now - cached["at"] < 5:
        return cached
    units = (
        ("strata-main.service", "main", settings.vllm_url.rstrip("/") + "/models"),
        ("vllm-ocr.service", "ocr", settings.ocr_url.rstrip("/") + "/models"),
    )
    result = subprocess.run(
        ["systemctl", "--user", "is-active", *[item[0] for item in units]],
        check=False,
        capture_output=True,
        text=True,
        timeout=3,
    )
    states = [line.strip() for line in result.stdout.splitlines()]
    if len(states) != len(units):
        states = ["unknown"] * len(units)
    models = {}
    preparing = False
    reason = None
    for (_unit, name, url), unit_state in zip(units, states):
        up = unit_state in {"active", "activating", "deactivating"}
        ready = _http_ok(url) if up else False
        if ready:
            models[name] = "ready"
        elif unit_state in {"active", "activating"}:
            models[name] = "starting"
        elif unit_state == "failed":
            models[name] = "failed"
        else:
            models[name] = "stopped"
        if unit_state == "activating" or (up and not ready):
            preparing = True
            reason = "the model server is loading"
    snapshot = {"at": now, "preparing": preparing, "reason": reason, "models": models}
    _engines.clear()
    _engines.update(snapshot)
    return snapshot


def _compute(now, engines):
    if _jobs:
        return "working", _job_name
    if _preparing:
        return "preparing", _prepare_reason or "getting ready"
    if engines["preparing"]:
        return "preparing", engines["reason"] or "the model server is loading"
    if _completed_at is not None and now - _completed_at < SETTLE_SECONDS:
        return "completed", "the last job just finished"
    return "idle", None


def _publish_locked(now, engines):
    global _state, _since
    state, reason = _compute(now, engines)
    if state != _state:
        _state = state
        _since = now
    idle_in = 0
    if state == "completed" and _completed_at is not None:
        idle_in = max(0, int(SETTLE_SECONDS - (now - _completed_at)))
    labels = {
        "working": "Working on a request.",
        "preparing": "Getting ready to work.",
        "completed": "Finished the last request. Waiting before idle.",
        "idle": "Idle. Safe to suspend once the desk is also idle.",
    }
    return {
        "state": state,
        "label": labels[state],
        "reason": reason,
        "job": _job_name if state == "working" else None,
        "since": _iso(_since),
        "since_epoch": round(_since, 3),
        "phase_seconds": int(now - _since),
        "idle_in_seconds": idle_in,
        "settle_seconds": SETTLE_SECONDS,
        "models": engines["models"],
    }


def _snapshot_locked(now, engines):
    body = _publish_locked(now, engines)
    body.update(_poll)
    write_status(body)
    return body


def view(settings):
    """Current lifecycle. Recomputes the settle window and model startup."""
    engines = _engine_probe(settings)
    with _LOCK:
        return _snapshot_locked(time.time(), engines)


def set_poll(**fields):
    with _LOCK:
        _poll.update(fields)


def poll_state():
    with _LOCK:
        return dict(_poll)


def begin_job(name):
    global _jobs, _job_name
    with _LOCK:
        _jobs += 1
        _job_name = name
        _snapshot_locked(time.time(), _engines)


def end_job():
    global _jobs, _job_name, _completed_at
    with _LOCK:
        _jobs = max(0, _jobs - 1)
        if _jobs == 0:
            _job_name = None
            _completed_at = time.time()
        _snapshot_locked(time.time(), _engines)


def begin_prepare(reason):
    global _preparing, _prepare_reason
    with _LOCK:
        _preparing += 1
        _prepare_reason = reason
        _snapshot_locked(time.time(), _engines)


def end_prepare():
    global _preparing, _prepare_reason
    with _LOCK:
        _preparing = max(0, _preparing - 1)
        if _preparing == 0:
            _prepare_reason = None
        _snapshot_locked(time.time(), _engines)


def write_status(body):
    """Atomically replace the file a local sleeper can read."""
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path = config.CONFIG_DIR / "state.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
