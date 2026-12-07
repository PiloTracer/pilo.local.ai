"""What the local page can say about the queue, without inventing a step."""

import json
import os
from datetime import datetime, timezone

from brief import config


def _now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


RESULT_KEEP = 100


def _path(root=None):
    base = config.CONFIG_DIR if root is None else root
    return base / "results.json"


def _result_key(item):
    article_id = item.get("id")
    if article_id:
        return ("id", article_id)
    return ("title", item.get("title") or "")


def recent_results(root=None, limit=RESULT_KEEP):
    path = _path(root)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    seen = set()
    unique = []
    for item in data:
        if not isinstance(item, dict):
            continue
        key = _result_key(item)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    unique.sort(key=lambda item: item.get("at") or "", reverse=True)
    return unique[:limit]


def _clip(value, limit):
    return str(value or "").strip()[:limit]


def add_result(
    *,
    ok,
    title,
    task,
    detail,
    article_id=None,
    channel=None,
    language=None,
    publisher=None,
    published_at=None,
    retry=True,
    root=None,
):
    """Keep the newest results. One article has one row, and a later try replaces it."""
    entry = {
        "at": _now(),
        "ok": bool(ok),
        "title": (title or "Untitled")[:180],
        "task": task or "",
        "detail": (detail or "")[:500],
        "id": article_id,
        "channel": _clip(channel, 80),
        "language": _clip(language, 8).lower(),
        "publisher": _clip(publisher, 120),
        "published_at": _clip(published_at, 40),
        "retry": bool(retry),
    }
    key = _result_key(entry)
    items = [item for item in recent_results(root, limit=RESULT_KEEP) if _result_key(item) != key]
    items.insert(0, entry)
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items[:RESULT_KEEP], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return entry


def replace_result(article_id, *, detail, retry, root=None):
    """Correct one row where it already sits, so a refusal does not jump ahead of a summary."""
    items = recent_results(root, limit=RESULT_KEEP)
    found = False
    for item in items:
        if item.get("id") == article_id:
            item["detail"] = (detail or "")[:500]
            item["retry"] = bool(retry)
            item["ok"] = False
            found = True
    if not found:
        return
    path = _path(root)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def drop_result(article_id, root=None):
    """Remove one article from the page. A wait is not a failed attempt."""
    key = ("id", str(article_id or ""))
    items = [item for item in recent_results(root, limit=RESULT_KEEP) if _result_key(item) != key]
    path = _path(root)
    if not path.exists():
        return
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def headline(body):
    """One sentence for the current step. A known model failure beats 'starting'."""
    if body.get("stopped"):
        return "Stopped. The summary model is unloaded, and an interrupted article will run again."
    if body.get("paused") and body.get("state") != "working":
        return "Paused. The queue will not take another article."
    failed = _known_failure(body)
    if failed and (body.get("models") or {}).get("main") != "ready" and body.get("state") in {"idle", "preparing"}:
        return failed
    state = body.get("state")
    title = body.get("article_title")
    step = body.get("step")
    seconds = int(body.get("phase_seconds") or 0)
    if state == "preparing":
        text = "Starting the summary model." if body.get("job") in {None, "summarize", "article", "chat"} else "Starting the OCR model."
        reason = body.get("reason") or ""
        if "ocr" in reason:
            text = "Starting the OCR model."
        elif "main" in reason or "summary" in reason:
            text = "Starting the summary model."
        return _with_time(text, seconds)
    if state == "working":
        if step == "downloading" and title:
            text = f'Downloading "{title}".'
        elif step == "reading" and title:
            text = f'Reading "{title}".'
        elif step == "summarizing" and title:
            text = f'Summarizing "{title}".'
        elif step == "writing" and title:
            text = f'Sending the result for "{title}".'
        elif title:
            text = f'Working on "{title}".'
        else:
            text = "Working on a queued article. The model is not running a summary yet."
        return _with_time(text, seconds)
    if state == "completed":
        if title:
            return f'Finished "{title}". Waiting before the next article.'
        return "Finished the last article. Waiting before the next check."
    if state == "idle" and body.get("last_error"):
        return body["last_error"]
    if state == "idle":
        return "Idle. Waiting for the next check."
    return body.get("label") or "Status is unknown."


def model_line(body):
    models = dict(body.get("models") or {})
    if _known_failure(body) and models.get("main") != "ready":
        models["main"] = "failed"
    summary = _model_word(models.get("main"))
    ocr = _model_word(models.get("ocr"))
    return f"Summary model: {summary}. OCR model: {ocr}."


def _known_failure(body):
    results = body.get("results") or []
    if not results or results[0].get("ok"):
        return None
    detail = results[0].get("detail") or ""
    lowered = detail.lower()
    if not detail or lowered.startswith("herald fox could not fetch") or lowered.startswith("herald fox is still reading"):
        return None
    if any(needle in lowered for needle in ("memory", "model server", "cuda", "not responding", "gpu")):
        return detail
    return None


def _model_word(value):
    if value is True:
        return "ready"
    if value is False or value is None:
        return "stopped"
    return str(value)


def _with_time(text, seconds):
    if seconds > 0:
        return f"{text} {seconds}s so far."
    return text
