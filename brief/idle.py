"""Suspend this computer when nobody is using it, and recover after wake."""

import json
import logging
import subprocess
import time
from pathlib import Path

from brief import config


log = logging.getLogger("brief")


def _boot_offset():
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()


def _mutter_idle_seconds():
    try:
        out = subprocess.check_output(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                "org.gnome.Mutter.IdleMonitor",
                "--object-path",
                "/org/gnome/Mutter/IdleMonitor/Core",
                "--method",
                "org.gnome.Mutter.IdleMonitor.GetIdletime",
            ],
            text=True,
            timeout=2,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return None
    digits = "".join(ch if ch.isdigit() else " " for ch in out).split()
    if not digits:
        return None
    return int(digits[0]) / 1000


def _session_blocks():
    try:
        listing = subprocess.check_output(
            ["loginctl", "list-sessions", "--no-legend"],
            text=True,
            timeout=3,
        )
    except Exception:
        return None
    sessions = []
    for line in listing.splitlines():
        parts = line.split()
        if not parts:
            continue
        sid = parts[0]
        try:
            info = subprocess.check_output(
                ["loginctl", "show-session", sid, "-p", "Active", "-p", "IdleHint", "-p", "Type"],
                text=True,
                timeout=3,
            )
        except Exception:
            continue
        fields = dict(item.split("=", 1) for item in info.splitlines() if "=" in item)
        sessions.append(fields)
    if not sessions:
        return None
    for fields in sessions:
        if fields.get("Type") in {"x11", "wayland", "mir"} and fields.get("Active") == "yes":
            if fields.get("IdleHint") != "yes":
                return "the desktop session is active"
    return None


def _gpu_block():
    # The desktop sits around 20-30% while a browser is open. Only a real
    # workload, such as a game or a running model, climbs past this.
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=8,
        )
    except Exception:
        return "the GPU driver is not answering"
    for line in out.splitlines():
        try:
            util = int(line.strip() or "0")
        except ValueError:
            continue
        if util >= 50:
            return "the GPU is busy"
    return None


def staying_awake():
    path = config.CONFIG_DIR / "stay-awake"
    if not path.exists():
        return False
    age = time.time() - path.stat().st_mtime
    if age > 6 * 3600:
        return False
    return True


def blockers(settings, phase):
    reasons = []
    if staying_awake():
        reasons.append("stay-awake is set")
    try:
        uptime = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except Exception:
        uptime = 0
    if uptime < 600:
        reasons.append("the computer booted less than 10 minutes ago")
    resumed = config.CONFIG_DIR / "resumed-at"
    if resumed.exists():
        try:
            if time.time() - float(resumed.read_text(encoding="utf-8")) < 180:
                reasons.append("woke less than 3 minutes ago")
        except ValueError:
            pass
    state = phase.get("state")
    if state == "working":
        reasons.append("a request is running")
    elif state == "preparing":
        reasons.append(phase.get("reason") or "the model is getting ready")
    elif state == "completed":
        reasons.append(f"work finished, idle in {phase.get('idle_in_seconds', 0)}s")
    elif state not in {None, "idle"}:
        reasons.append("work status is unknown")
    mutter = _mutter_idle_seconds()
    if mutter is not None:
        if mutter < settings.idle_minutes * 60:
            reasons.append(f"keyboard or mouse used {int(mutter)}s ago")
    else:
        session = _session_blocks()
        if session:
            reasons.append(session)
    gpu = _gpu_block()
    if gpu:
        reasons.append(gpu)
    return reasons


def read_state():
    """Work status published by the API process. Returns (body, age_seconds)."""
    path = config.CONFIG_DIR / "state.json"
    if not path.exists():
        return None, None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        age = time.time() - path.stat().st_mtime
    except (OSError, json.JSONDecodeError, TypeError):
        return None, None
    return body if isinstance(body, dict) else None, age


def annotate(settings, phase, *, age=None):
    """Add desk gates to a work-status document. Does not write the status file."""
    if not isinstance(phase, dict):
        phase = {"state": "unknown", "label": "Work status is missing.", "sleep_armed": False}
    reasons = blockers(settings, phase)
    if (config.CONFIG_DIR / "busy").exists() and phase.get("state") == "idle":
        reasons.append("a request is running")
    if age is None or age > 120:
        reasons.append("work status is stale")
    body = dict(phase)
    body["interrupt_ok"] = phase.get("state") == "idle"
    body["blockers"] = reasons
    body["sleep_ok"] = (
        not reasons and bool(phase.get("sleep_armed")) and phase.get("state") == "idle"
    )
    return body


def _after_resume(settings):
    (config.CONFIG_DIR / "resumed-at").write_text(str(time.time()), encoding="utf-8")
    time.sleep(3)
    from brief import upnp

    ok, message = upnp.ensure_mapping(settings.port, settings.lan_ip)
    log.info("port map after wake: %s", message if ok else message)


def suspend_once(settings):
    before = _boot_offset()
    # Cursor and other desktop apps hold a sleep lock for the whole session.
    # The checks above are the policy: away from the keyboard, GPU idle, no summary.
    log.info("suspending")
    result = subprocess.run(["systemctl", "suspend", "-i"], check=False, timeout=30)
    after = _boot_offset()
    if result.returncode != 0 or after - before < 8:
        log.warning("suspend did not happen (exit %s)", result.returncode)
        time.sleep(45)
        return False
    log.info("resumed after sleep")
    _after_resume(settings)
    return True


def report(settings):
    """Work status from disk, plus whether this process may suspend."""
    phase, age = read_state()
    return annotate(settings, phase, age=age)


def check(settings):
    body = report(settings)
    print(f"State: {body.get('state')} — {body.get('label')}")
    if body["sleep_ok"]:
        print("Idle. The next check would suspend the computer.")
    elif body["blockers"]:
        print("Awake because " + "; ".join(body["blockers"]) + ".")
    else:
        print("Awake. Sleep is not armed.")
    return body["blockers"]


def loop():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    settings = config.load()
    last = None
    while True:
        try:
            body = report(settings)
            signature = (body.get("state"), tuple(body["blockers"]), bool(body.get("sleep_armed")))
            if signature != last:
                if body["sleep_ok"]:
                    log.info("idle, suspending")
                elif body["blockers"]:
                    log.info("awake (%s): %s", body.get("state"), "; ".join(body["blockers"]))
                else:
                    log.info("awake (%s): sleep is not armed", body.get("state"))
                last = signature
            if body["sleep_ok"]:
                from brief import engines

                engines.stop_all()
                body = report(settings)
            if body["sleep_ok"]:
                suspend_once(settings)
                last = None
        except Exception:
            log.exception("idle loop")
        time.sleep(15)
