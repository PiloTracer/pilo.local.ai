"""Pull article work from Herald Fox partner endpoints and write the result back."""

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from brief import activity, config, engines, jobs
from brief.article import clip_for_partner, document_from_request
from brief.summarize import SummaryError


log = logging.getLogger("brief")

_KEEP = object()

MAX_CONTENT = 500_000
MAX_SUMMARY = 4_000
RETRY_SECONDS = 120
DEFAULT_ARTICLE_DAYS = 3
LIST_PAGE = 100
MAX_LIST_PAGES = 40
FETCH_CAP = 4
WEEK_SECONDS = 7 * 86400
# Herald Fox's shortest Retry-After. One desk, then this pause, then the next.
DESK_PAUSE = 5


class EndpointError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise EndpointError("The endpoint redirected the request")


def _now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _root(root):
    return Path(root) if root is not None else config.CONFIG_DIR


def _safe(value, label):
    text = str(value or "")
    if not text or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in text):
        raise EndpointError(f"Unsafe {label}")
    return text


def check_base_url(url):
    parsed = urllib.parse.urlparse(url.strip())
    host = parsed.hostname or ""
    if parsed.scheme == "https" and host:
        return parsed.geturl().rstrip("/")
    if parsed.scheme == "http" and host in {"127.0.0.1", "localhost"}:
        return parsed.geturl().rstrip("/")
    raise EndpointError("Endpoint URL must be https, or http on localhost")


def default_config():
    return {"poll_seconds": 60, "empty_polls": 3, "batch_limit": 8, "endpoints": []}


def load_config(root=None):
    path = _root(root) / "endpoints.json"
    if not path.exists():
        return default_config()
    mode = path.stat().st_mode
    if mode & 0o077:
        os.chmod(path, 0o600)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise EndpointError("endpoints.json is not valid JSON") from exc
    if not isinstance(data, dict):
        raise EndpointError("endpoints.json must be an object")
    poll_seconds = int(data.get("poll_seconds") or 60)
    empty_polls = int(data.get("empty_polls") or 3)
    batch_limit = int(data.get("batch_limit") or 8)
    endpoints = []
    for item in data.get("endpoints") or []:
        if not isinstance(item, dict):
            raise EndpointError("Each endpoint must be an object")
        endpoints.append(
            {
                "name": _safe(item.get("name"), "endpoint name"),
                "base_url": check_base_url(str(item.get("base_url") or "")),
                "token": str(item.get("token") or ""),
                "industry": (item.get("industry") or "") or None,
                "language": (item.get("language") or "") or None,
                "status": item.get("status") or "published",
            }
        )
        if not endpoints[-1]["token"]:
            raise EndpointError(f"Endpoint {endpoints[-1]['name']} has no token")
    return {
        "poll_seconds": max(15, poll_seconds),
        "empty_polls": max(1, empty_polls),
        "batch_limit": min(20, max(1, batch_limit)),
        "endpoints": endpoints,
    }


def save_config(data, root=None):
    root_path = _root(root)
    root_path.mkdir(parents=True, exist_ok=True)
    os.chmod(root_path, 0o700)
    path = root_path / "endpoints.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def add_endpoint(name, base_url, token, *, industry=None, language=None, status="published", root=None):
    data = load_config(root) if (_root(root) / "endpoints.json").exists() else default_config()
    entry = {
        "name": _safe(name, "endpoint name"),
        "base_url": check_base_url(base_url),
        "token": token.strip(),
        "industry": industry or None,
        "language": language or None,
        "status": status or "published",
    }
    if not entry["token"]:
        raise EndpointError("A token is required")
    if entry["language"] not in {None, "en", "es"}:
        raise EndpointError("language must be en or es")
    data["endpoints"] = [item for item in data["endpoints"] if item["name"] != entry["name"]]
    data["endpoints"].append(entry)
    save_config(data, root)
    return entry["name"]


def remove_endpoint(name, root=None):
    data = load_config(root) if (_root(root) / "endpoints.json").exists() else default_config()
    data["endpoints"] = [item for item in data["endpoints"] if item["name"] != name]
    save_config(data, root)


def _retry_header(headers):
    if headers is None:
        return None
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(1, int(str(raw).strip()))
    except (TypeError, ValueError):
        return None


def partner_request(method, url, token, payload=None, timeout=20):
    opener = urllib.request.build_opener(_NoRedirect)
    headers = {"X-API-Key": token, "Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            body = json.loads(raw.decode("utf-8")) if raw else {}
            retry = _retry_header(response.headers)
            if response.status == 202 and not retry:
                retry = 30
            return {"status": response.status, "data": body, "retry_after": retry, "error": None}
    except EndpointError as exc:
        return {"status": 0, "data": None, "retry_after": None, "error": str(exc)}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {}
        detail = str(parsed.get("detail") or "")[:300] if isinstance(parsed, dict) else ""
        retry = None
        if exc.code == 429:
            try:
                retry = max(1, int(exc.headers.get("Retry-After") or "60"))
            except (TypeError, ValueError):
                retry = 60
        return {
            "status": exc.code,
            "data": parsed if isinstance(parsed, dict) else {},
            "retry_after": retry,
            "error": detail or f"HTTP {exc.code}",
        }
    except Exception as exc:
        return {"status": 0, "data": None, "retry_after": None, "error": str(exc)[:300]}


def _data(result):
    body = result.get("data") or {}
    if isinstance(body, dict) and isinstance(body.get("data"), (dict, list)):
        return body["data"]
    return body


def _list_url(endpoint, processing, limit, cursor=None, source_text=None, industry=None, published_from=None):
    params = {
        "processing": processing,
        "status": endpoint.get("status") or "published",
        "limit": str(limit),
    }
    chosen = industry if industry is not None else endpoint.get("industry")
    if chosen:
        params["industry"] = chosen
    if endpoint.get("language"):
        params["language"] = endpoint["language"]
    if source_text:
        params["source_text"] = source_text
    if published_from:
        params["published_from"] = published_from
    if cursor:
        params["cursor"] = cursor
    return endpoint["base_url"].rstrip("/") + "/v1/partner/articles?" + urllib.parse.urlencode(params)


def _article_url(endpoint, article_id):
    return endpoint["base_url"].rstrip("/") + "/v1/partner/articles/" + _safe(article_id, "article id")


FINAL_SOURCE = {"blocked", "failed", "skipped"}


def needs_fetch(article):
    """True when the list row says Herald Fox has not stored the page text."""
    if "source_text_status" not in article:
        return False
    return article.get("source_text_status") in (None, "", "none", "expired")


def _source_text_url(endpoint, article_id, *, refresh=False, defer=False):
    url = _article_url(endpoint, article_id) + "/source-text"
    params = {}
    if refresh:
        params["refresh"] = "true"
    if defer:
        params["defer"] = "true"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return url


def _cooldown_path(root):
    return _root(root) / "cooldown.json"


def load_cooldown(root):
    path = _cooldown_path(root)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def save_cooldown(root, data):
    path = _cooldown_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _published_epoch(article):
    raw = article.get("published_at") or article.get("fetched_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def article_max_age(settings=None):
    """Seconds after publication during which an article may be parsed or summarized."""
    days = DEFAULT_ARTICLE_DAYS
    if settings is not None:
        days = getattr(settings, "article_max_age_days", DEFAULT_ARTICLE_DAYS)
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = DEFAULT_ARTICLE_DAYS
    return max(1, days) * 86400


def article_too_old(article, now, max_age):
    """True when the article was published longer ago than the configured window."""
    published = _published_epoch(article)
    if published is None:
        return False
    return now - published > max_age


def cooling(cooldown, article_id, now):
    row = cooldown.get(str(article_id)) or {}
    try:
        return float(row.get("until") or 0) > now
    except (TypeError, ValueError):
        return False


def retryable(cooldown, article, now, max_age):
    """Work is admissible only while the article is inside the age window."""
    article_id = article.get("id")
    if not article_id or cooling(cooldown, article_id, now):
        return False
    if article_too_old(article, now, max_age):
        return False
    return True


def strike(cooldown, article_id, now, *, summary=False):
    key = str(article_id)
    row = cooldown.get(key) or {"attempts": 0, "until": 0}
    attempts = int(row.get("attempts") or 0) + 1
    if summary:
        wait = RETRY_SECONDS
    else:
        wait = 3600 if attempts >= 3 else RETRY_SECONDS
    cooldown[key] = {"attempts": attempts, "until": now + wait, "summary": bool(summary)}
    return cooldown[key]


def hold(cooldown, article_id, now, seconds=RETRY_SECONDS):
    """Pause one article without counting a summary failure."""
    key = str(article_id)
    row = dict(cooldown.get(key) or {"attempts": 0, "until": 0})
    try:
        until = float(row.get("until") or 0)
    except (TypeError, ValueError):
        until = 0
    row["until"] = max(until, now + seconds)
    cooldown[key] = row
    return row


def _desk_name(article):
    return str((article or {}).get("industry") or "").strip()


def _pace_seconds(error):
    text = str(error or "").lower()
    marker = "next try in "
    start = text.find(marker)
    if start < 0:
        return None
    digits = []
    for ch in text[start + len(marker) :]:
        if ch.isdigit():
            digits.append(ch)
        else:
            break
    if not digits:
        return None
    return int("".join(digits))


def _temporary_source_error(article):
    """A short pace or a give-up can be asked again. A refusal cannot."""
    if _refused(article):
        return False
    error = str((article or {}).get("source_text_error") or "").lower()
    if not error:
        return False
    wait = _pace_seconds(error)
    if wait is not None and wait >= WEEK_SECONDS:
        return False
    marks = (
        "being paced",
        "rate_limited",
        "slow down",
        "gave up",
        "stayed unavailable",
        "http 5",
        "fetch failed",
        "timed out",
        "timeout",
    )
    return any(mark in error for mark in marks)


def choose_batch(groups, cooldown, now, limit, max_age=None, start_after=None):
    """One article from each desk, then the next desk. Stored text on that desk wins."""
    if max_age is None:
        max_age = article_max_age()
    queues = {}
    order = []

    def _add(desk, item, bucket):
        if desk not in queues:
            queues[desk] = {"summary": [], "fetch": [], "again": [], "pending": []}
            order.append(desk)
        queues[desk][bucket].append(item)

    for group in groups:
        endpoint = group["endpoint"]
        for article in group.get("ready") or []:
            if retryable(cooldown, article, now, max_age):
                _add(_desk_name(article), (endpoint, article, "ready"), "summary")
        for article in group.get("parsed") or []:
            if retryable(cooldown, article, now, max_age):
                _add(_desk_name(article), (endpoint, article, "parsed"), "summary")
        for article in group.get("new") or []:
            if not retryable(cooldown, article, now, max_age):
                continue
            if needs_fetch(article):
                _add(_desk_name(article), (endpoint, article, "fetch"), "fetch")
            else:
                _add(_desk_name(article), (endpoint, article, "new"), "summary")
        for article in group.get("again") or []:
            if retryable(cooldown, article, now, max_age):
                _add(_desk_name(article), (endpoint, article, "again"), "again")
        for article in group.get("pending") or []:
            if retryable(cooldown, article, now, max_age):
                _add(_desk_name(article), (endpoint, article, "pending"), "pending")
    if not order:
        return None, []
    start = 0
    if start_after in order:
        start = (order.index(start_after) + 1) % len(order)
    rotated = order[start:] + order[:start]
    lines = {}
    for desk in order:
        bucket = queues[desk]
        if bucket["summary"]:
            lines[desk] = bucket["summary"]
        elif bucket["fetch"]:
            lines[desk] = bucket["fetch"]
        elif bucket["again"]:
            lines[desk] = bucket["again"]
        else:
            lines[desk] = bucket["pending"]
    picked = []
    for desk in rotated:
        if len(picked) >= limit:
            break
        line = lines[desk]
        if not line:
            continue
        picked.append(line[0])
    if not picked:
        return None, []
    if any(item[2] in {"ready", "parsed", "new"} for item in picked):
        return "summarize", picked
    return "fetch", picked


def _outbox_path(root, endpoint_name, article_id):
    folder = _root(root) / "outbox" / _safe(endpoint_name, "endpoint name")
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{_safe(article_id, 'article id')}.json"


def stage_result(root, endpoint_name, article_id, body):
    path = _outbox_path(root, endpoint_name, article_id)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"endpoint": endpoint_name, "id": article_id, "body": body}) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)
    return path


def _pending_files(root):
    folder = _root(root) / "outbox"
    if not folder.exists():
        return []
    return sorted(path for path in folder.glob("*/*.json") if path.is_file())


def flush_outbox(root, endpoints, transport):
    """Post saved results. A 2xx or a stale 409 removes the file. Returns (left, retry_after)."""
    by_name = {item["name"]: item for item in endpoints}
    left = 0
    for path in _pending_files(root):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            left += 1
            continue
        endpoint = by_name.get(item.get("endpoint"))
        if endpoint is None:
            left += 1
            continue
        result = _send(endpoint, item["id"], item["body"], transport)
        if result.get("retry_after"):
            return left + 1, result["retry_after"]
        if 200 <= int(result.get("status") or 0) < 300:
            path.unlink(missing_ok=True)
            continue
        if result.get("status") == 409:
            retried = _retry_revision(endpoint, item, transport)
            if retried and 200 <= int(retried.get("status") or 0) < 300:
                path.unlink(missing_ok=True)
                continue
            path.unlink(missing_ok=True)
            continue
        left += 1
    return left, None


_TERMINAL_MARKS = (
    "publisher login wall",
    "publisher paywall",
    "publisher refused",
    "proprietary",
    "robots.txt",
    "rate limited (denied)",
)


def _refused(article):
    error = str((article or {}).get("source_text_error") or "").lower()
    return any(mark in error for mark in _TERMINAL_MARKS)


def _summary_payload(body):
    return {
        key: body[key]
        for key in ("title", "excerpt", "summary", "summary_language", "expected_revision")
        if body.get(key) is not None
    }


def _send(endpoint, article_id, body, transport):
    payload = body
    if isinstance(body, dict) and body.get("summary"):
        fresh = _get_detail(endpoint, article_id, transport)
        if isinstance(fresh, dict) and fresh.get("retry_after") and "title" not in fresh:
            return fresh
        if isinstance(fresh, dict):
            if str(fresh.get("status") or "published") != "published":
                raise ValueError("The article is no longer published")
            if str(fresh.get("summary") or "").strip():
                return {"status": 200, "data": {"data": fresh}, "retry_after": None, "error": None}
            payload = _summary_payload(body)
            if fresh.get("revision") is not None:
                payload["expected_revision"] = int(fresh["revision"])
    elif isinstance(body, dict) and body.get("content"):
        return {"status": 200, "data": {}, "retry_after": None, "error": None}
    return transport("PATCH", _article_url(endpoint, article_id), endpoint["token"], payload)


def _retry_revision(endpoint, item, transport):
    detail = transport("GET", _article_url(endpoint, item["id"]), endpoint["token"], None)
    if detail.get("status") != 200:
        return None
    fresh = _data(detail)
    if not isinstance(fresh, dict):
        return None
    if fresh.get("processing") in {"ready", "summarized"} or str(fresh.get("summary") or "").strip():
        return {"status": 200, "data": fresh, "retry_after": None, "error": None}
    if str(fresh.get("status") or "published") != "published":
        return {"status": 200, "data": fresh, "retry_after": None, "error": None}
    body = _summary_payload(item["body"]) if item["body"].get("summary") else dict(item["body"])
    try:
        body["expected_revision"] = int(fresh["revision"])
    except (KeyError, TypeError, ValueError):
        return None
    return _send(endpoint, item["id"], body, transport)


def default_summarize(settings, document, language):
    from brief.article import _one_excerpt, build_article

    built = build_article(settings, document, [language])
    excerpt, excerpt_status = _one_excerpt(
        settings,
        title=document.get("title_og") or document.get("title") or "",
        excerpt=document.get("excerpt_og") or document.get("excerpt") or "",
        language=language,
    )
    return (
        built["summaries"][language],
        built["summary_status"][language],
        built["title"],
        built["title_status"],
        excerpt,
        excerpt_status,
    )


def _read_summary(result):
    """Older tests return the summary alone. A rewrite also returns the new title and excerpt."""
    if isinstance(result, tuple) and len(result) >= 6:
        summary, status, title, title_status, excerpt, excerpt_status = result[:6]
        return summary, status, title, title_status, excerpt, excerpt_status
    if isinstance(result, tuple) and len(result) >= 4:
        summary, status, title, title_status = result[:4]
        return summary, status, title, title_status, None, None
    if isinstance(result, tuple) and len(result) == 3:
        summary, status, title = result
        return summary, status, title, "ok", None, None
    summary, status = result
    return summary, status, None, "ok", None, None


def _document_from_detail(detail, language):
    document = document_from_request(
        {
            "title": detail.get("title") or "",
            "url": detail.get("url") or "",
            "content": detail.get("content") or detail.get("excerpt") or "",
            "publisher": detail.get("publisher") or "",
            "published_at": detail.get("published_at"),
            "language": language,
        }
    )
    if document is None:
        raise ValueError("The article has no stored text")
    og_title = (detail.get("title_og") or detail.get("title") or "").strip()
    if og_title:
        document["title"] = og_title[:300]
        document["title_og"] = og_title[:300]
    if detail.get("excerpt_og") is not None:
        document["excerpt_og"] = detail.get("excerpt_og") or ""
    elif detail.get("excerpt"):
        document["excerpt_og"] = detail.get("excerpt")
    return document


def _generate(settings, article, document, language, summarize_fn):
    """One pass. Only a failed title stops the write. A failed summary or excerpt is left empty."""
    from brief import jobs

    jobs.checkpoint()
    summary, status, title, title_status, excerpt, excerpt_status = _read_summary(
        summarize_fn(settings, document, language)
    )
    excerpt_out = excerpt if excerpt_status == "ok" else None
    if title is None and title_status == "ok":
        if status != "ok":
            raise ValueError(f"summary failed the checker: {status}")
        return summary, None, "ok", excerpt_out, status, excerpt_status
    _require_title(article, title, title_status)
    summary_out = summary if status == "ok" else None
    return summary_out, title, title_status, excerpt_out, status, excerpt_status


def _require_title(article, title, title_status):
    """The headline is the one field a write requires. It is compared with the publisher headline."""
    if title is None and title_status == "ok":
        return
    if title_status != "ok":
        raise ValueError(f"title failed the checker: {title_status}")
    cleaned = (title or "").strip()
    original = (article.get("title_og") or article.get("title") or "").strip()
    if not cleaned or cleaned.casefold() == original.casefold():
        raise ValueError("title failed the checker: unchanged-title")


def _write_body(article, language, title, summary=None, excerpt=None):
    """Title is required. A failed summary or excerpt is omitted.

    Herald Fox rejects an empty string. Omitting the summary is what marks the
    article partial. Omitting the excerpt leaves the stored blurb untouched.
    """
    body = {"expected_revision": int(article["revision"])}
    cleaned = " ".join((title or "").split())
    if cleaned:
        body["title"] = cleaned[:500]
    kept = clip_for_partner(summary, MAX_SUMMARY) if summary else ""
    if kept:
        body["summary"] = kept
        body["summary_language"] = language
    blurb = " ".join((excerpt or "").split())
    if blurb:
        body["excerpt"] = blurb[:4000]
    if not body.get("title") and not body.get("summary") and not body.get("excerpt"):
        raise ValueError("title failed the checker: empty")
    return body


def _summary_body(article, language, summary, content=None, title=None, excerpt=None):
    """Older name. A summary is included only when this pass produced one."""
    del content
    return _write_body(article, language, title, summary, excerpt)


def _partial_body(article, title, excerpt):
    """Title, plus an excerpt when this pass produced one."""
    return _write_body(article, None, title, None, excerpt)


def _saved_detail(body, summary_status, excerpt_status):
    """Say what was stored. A title without a summary is a partial."""
    if body.get("summary"):
        return body["summary"]
    bits = ["Partial. Title saved."]
    if body.get("excerpt"):
        bits.append("Excerpt saved.")
    elif excerpt_status not in (None, "ok", "skipped"):
        bits.append(f"Excerpt left empty: {excerpt_status}.")
    else:
        bits.append("Excerpt left empty.")
    if summary_status not in (None, "ok", "skipped"):
        bits.append(f"Summary left empty: {summary_status}.")
    else:
        bits.append("Summary left empty.")
    return " ".join(bits)


def _record_write(article, source, body, summary_status, excerpt_status, root):
    """A title without a summary stays partial and can be retried."""
    complete = bool(body.get("summary"))
    _record(
        article,
        source if complete else "partial",
        complete,
        _saved_detail(body, summary_status, excerpt_status),
        retry=not complete,
        root=root,
    )


def _note_write(article, source, body, summary_status, excerpt_status, root):
    """A content save is the page text. A title save is partial until a summary is stored."""
    if body.get("content") and not body.get("title"):
        _record(article, source, True, "Saved the article text.", root=root)
        return
    _record_write(article, source, body, summary_status, excerpt_status, root)


def _progress(settings, step, article):
    activity.set_poll(
        step=step,
        article_title=(article.get("title") or "")[:180] or None,
        article_id=str(article.get("id") or "") or None,
        article_channel=(article.get("industry") or "")[:80] or None,
        article_language=(article.get("language") or "")[:8] or None,
        article_publisher=(article.get("publisher") or "")[:120] or None,
        article_published_at=(article.get("published_at") or "")[:40] or None,
    )
    try:
        activity.view(settings)
    except Exception:
        log.exception("could not publish progress")


def _record(article, task, ok, detail, retry=True, root=None):
    from brief.standing import add_result

    add_result(
        ok=ok,
        title=article.get("title"),
        task=task,
        detail=detail,
        article_id=str(article.get("id") or "") or None,
        channel=article.get("industry"),
        language=article.get("language"),
        publisher=article.get("publisher"),
        published_at=article.get("published_at"),
        retry=retry,
        root=root,
    )


def _source_problem(fresh):
    detail = (fresh or {}).get("source_text_error") or (fresh or {}).get("source_text_status") or "no text"
    return f"Herald Fox could not fetch the article: {detail}"


def _good_text(fresh):
    text = str((fresh or {}).get("source_text") or "").strip()
    status = str((fresh or {}).get("source_text_status") or "")
    if len(text) < 40:
        return False
    if "source_text_status" in (fresh or {}) and status not in {"ok", ""}:
        return False
    return True


def _wait(seconds):
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        seconds = 30
    return {"_wait": True, "retry_after": max(5, seconds)}


def _post_source(endpoint, article_id, transport, *, refresh=False, defer=False):
    url = _source_text_url(endpoint, article_id, refresh=refresh, defer=defer)
    if transport is partner_request:
        return partner_request("POST", url, endpoint["token"], None, timeout=90)
    return transport("POST", url, endpoint["token"], None)


def _read_error(result, fallback):
    """Turn a bare Herald Fox 404 into a sentence. Any other error is kept."""
    error = str((result or {}).get("error") or "").strip()
    code = int((result or {}).get("status") or 0)
    if code == 404 or error.casefold() in {"not found", "article not found."}:
        return "Herald Fox has no article with this id"
    return error or fallback


def _get_detail(endpoint, article_id, transport):
    result = transport("GET", _article_url(endpoint, article_id), endpoint["token"], None)
    if result.get("retry_after") and int(result.get("status") or 0) != 200:
        return result
    if int(result.get("status") or 0) != 200:
        raise ValueError(_read_error(result, "Could not read the article"))
    fresh = _data(result)
    if not isinstance(fresh, dict):
        raise ValueError("The article detail was not an object")
    return fresh


def _load_source(endpoint, article, transport, mode="auto"):
    """Text Herald Fox already holds, or one request for text it does not.

    `auto` asks once with defer when the text is missing and the last outcome
    allows another try. A stored result is read. `again` is the operator retry
    of a failed article.
    """
    status = article.get("source_text_status") if "source_text_status" in article else None
    if _good_text(article):
        return article
    if status == "ok" or mode == "stored":
        fresh = _get_detail(endpoint, article["id"], transport)
        if isinstance(fresh, dict) and fresh.get("retry_after") and "title" not in fresh:
            return fresh
        if _good_text(fresh):
            return fresh
        raise ValueError(_source_problem(fresh if isinstance(fresh, dict) else {}))
    if status == "pending" and mode != "again":
        fresh = _get_detail(endpoint, article.get("id"), transport)
        if isinstance(fresh, dict) and fresh.get("retry_after") and "title" not in fresh and "source_text" not in fresh:
            return fresh
        if _good_text(fresh):
            return fresh
        if isinstance(fresh, dict) and str(fresh.get("source_text_status") or "") == "pending":
            return _wait(_seconds_until(fresh.get("source_text_next_attempt_at")) or 30)
        if isinstance(fresh, dict) and fresh.get("source_text_status") in {"blocked", "skipped"}:
            return {"_terminal": fresh["source_text_status"], "article": fresh}
        if isinstance(fresh, dict) and fresh.get("source_text_status") == "failed" and not _temporary_source_error(fresh):
            return {"_terminal": "failed", "article": fresh}
        if isinstance(fresh, dict) and _temporary_source_error(fresh):
            article = fresh
            status = "failed"
            mode = "again"
        else:
            return _wait(30)
    if status in {"blocked", "skipped"} and mode != "again":
        return {"_terminal": status, "article": article}
    if status == "failed" and mode != "again":
        return {"_terminal": status, "article": article}
    if mode == "again":
        fresh = article if _temporary_source_error(article) else _get_detail(endpoint, article.get("id"), transport)
        if isinstance(fresh, dict) and fresh.get("retry_after") and "title" not in fresh and "source_text_error" not in fresh:
            return fresh
        if not isinstance(fresh, dict) or not _temporary_source_error(fresh):
            return {"_terminal": "failed", "article": fresh if isinstance(fresh, dict) else article}
    if status == "expired" and mode != "again":
        fresh = _get_detail(endpoint, article["id"], transport)
        if isinstance(fresh, dict) and fresh.get("retry_after") and "title" not in fresh:
            return fresh
        if not isinstance(fresh, dict) or _refused(fresh):
            return {"_terminal": "failed", "article": fresh if isinstance(fresh, dict) else article}
        if _good_text(fresh):
            return fresh
    result = _post_source(
        endpoint,
        article["id"],
        transport,
        refresh=mode == "again",
        defer=mode == "auto",
    )
    status_code = int(result.get("status") or 0)
    if status_code == 404:
        return _page_missing(endpoint, article, transport, result)
    if result.get("retry_after") and status_code not in (200, 202):
        return result
    if status_code == 202:
        return _wait_for(result)
    if status_code != 200:
        fresh = _data(result)
        if isinstance(fresh, dict) and fresh.get("source_text_status"):
            return _classify_source(fresh, result.get("retry_after"))
        raise ValueError(result.get("error") or f"Herald Fox returned HTTP {status_code}")
    fresh = _data(result)
    if not isinstance(fresh, dict):
        raise ValueError("Herald Fox did not return the article")
    return _classify_source(fresh, result.get("retry_after"))


def _page_missing(endpoint, article, transport, result):
    """The page route returned 404. Wait when the article itself is still there.

    A partial write would take the article off the summary list, so this only waits.
    """
    try:
        fresh = _get_detail(endpoint, article.get("id"), transport)
    except ValueError:
        raise ValueError(_read_error(result, "Herald Fox has no article with this id")) from None
    if isinstance(fresh, dict) and fresh.get("retry_after") and "title" not in fresh:
        return fresh
    if _good_text(fresh):
        return fresh
    log.info(
        "page text not on Herald Fox for %s (%s); saving the title",
        article.get("id"),
        result.get("error") or "HTTP 404",
    )
    return {"_rewrite": True}


def _seconds_until(stamp):
    if not stamp:
        return None
    text = str(stamp).strip().replace("Z", "+00:00")
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, int(when.timestamp() - time.time()))


def _wait_for(result):
    """Wait until the later of Retry-After and the server's next attempt."""
    waits = []
    header = (result or {}).get("retry_after")
    if header:
        waits.append(int(header))
    fresh = _data(result) if isinstance((result or {}).get("data"), dict) else None
    if isinstance(fresh, dict):
        later = _seconds_until(fresh.get("source_text_next_attempt_at"))
        if later:
            waits.append(later)
    return _wait(max(waits) if waits else 30)


def _classify_source(fresh, retry_after=None):
    """Turn one source-text payload into text, a wait, or a final refusal."""
    status = str(fresh.get("source_text_status") or "")
    if status == "pending":
        return _wait(retry_after or _seconds_until(fresh.get("source_text_next_attempt_at")) or 30)
    if status in {"blocked", "skipped", "failed"}:
        return {"_terminal": status, "article": fresh}
    if _good_text(fresh):
        return fresh
    raise ValueError(_source_problem(fresh))


def _document_from_source(article, fresh):
    text = str(fresh.get("source_text") or "")
    return {
        "title": (article.get("title_og") or article.get("title") or fresh.get("title_og") or fresh.get("title") or "")[:300],
        "title_og": (article.get("title_og") or fresh.get("title_og") or article.get("title") or "")[:300],
        "excerpt_og": article.get("excerpt_og") if article.get("excerpt_og") is not None else (fresh.get("excerpt_og") or article.get("excerpt") or ""),
        "url": article.get("url") or fresh.get("url") or "",
        "publisher": article.get("publisher") or fresh.get("publisher") or "",
        "published_at": article.get("published_at") or fresh.get("published_at"),
        "language": str(article.get("language") or fresh.get("language") or "").lower(),
        "text": text,
        "excerpt": text[:280],
    }


def _take_article(loaded, article):
    """Use the detail Herald Fox returned, and keep the queue's article id."""
    if not isinstance(loaded, dict):
        raise ValueError("Herald Fox did not return the article")
    if loaded.get("_wait") or loaded.get("_terminal") or loaded.get("_later") or loaded.get("_rewrite"):
        return loaded
    if loaded.get("retry_after") and "title" not in loaded and "source_text" not in loaded:
        return loaded
    merged = dict(article)
    merged.update({key: value for key, value in loaded.items() if value is not None})
    merged["id"] = article.get("id") or loaded.get("id")
    return merged


def _handle_one(settings, endpoint, article, source, root, transport, summarize_fn, ensure=None, partial_fn=None):
    from brief import jobs

    jobs.checkpoint()
    title = None
    title_status = "ok"
    language = str(article.get("language") or "").lower()
    if language not in {"en", "es"}:
        raise ValueError("The article language is not en or es")
    excerpt = None
    summary_status = "skipped"
    excerpt_status = "skipped"
    if source == "partial":
        from brief.article import partial_brief

        _progress(settings, "reading", article)
        title_og = (article.get("title_og") or article.get("title") or "").strip()
        excerpt_og = article.get("excerpt_og")
        if excerpt_og is None:
            excerpt_og = article.get("excerpt") or ""
        writer = partial_fn or partial_brief
        title, title_status, excerpt, excerpt_status = writer(
            settings, title_og=title_og, excerpt_og=str(excerpt_og or ""), language=language
        )
        original = dict(article)
        original["title"] = title_og or article.get("title") or ""
        _require_title(original, title, title_status)
        if excerpt_status != "ok":
            excerpt = None
        body = _partial_body(article, title, excerpt)
        summary_status = "skipped"
        article = dict(article)
        article["title"] = body["title"]
    elif source == "parsed":
        _progress(settings, "reading", article)
        detail = transport("GET", _article_url(endpoint, article["id"]), endpoint["token"], None)
        if detail.get("retry_after"):
            return detail
        if detail.get("status") != 200:
            raise ValueError(_read_error(detail, "Could not read the article"))
        fresh = _data(detail)
        if not isinstance(fresh, dict):
            raise ValueError("The article detail was not an object")
        jobs.checkpoint()
        _progress(settings, "summarizing", fresh if fresh.get("title") else article)
        fresh.setdefault("revision", article.get("revision"))
        language = str(fresh.get("language") or language).lower()
        document = _document_from_detail(fresh, language)
        summary, title, title_status, excerpt, summary_status, excerpt_status = _generate(
            settings, fresh, document, language, summarize_fn
        )
        article = fresh
        body = _write_body(fresh, language, title, summary, excerpt)
    elif source == "summarized":
        _progress(settings, "reading", article)
        if article.get("source_text_status") == "ok" or _good_text(article):
            fresh = article if _good_text(article) else _get_detail(endpoint, article["id"], transport)
        elif "source_text_status" in article:
            raise ValueError(_source_problem(article))
        else:
            fresh = _load_source(endpoint, article, transport, "now")
        fresh = _take_article(fresh, article)
        if fresh.get("_rewrite"):
            return _handle_one(
                settings, endpoint, article, "partial", root, transport, summarize_fn, ensure, partial_fn
            )
        if fresh.get("_later"):
            return {"_later": True, "retry_after": fresh.get("retry_after") or 120, "status": 204, "error": None, "data": {}}
        if fresh.get("_wait"):
            return {"status": 202, "retry_after": fresh["retry_after"], "error": None, "data": {}}
        if fresh.get("retry_after") and "source_text" not in fresh:
            return fresh
        text = str(fresh.get("source_text") or "")[:MAX_CONTENT]
        if len(text) < 40:
            raise ValueError(_source_problem(fresh))
        revision = fresh.get("revision", article.get("revision"))
        body = {"content": text, "expected_revision": int(revision)}
        article = fresh
    else:
        _progress(settings, "reading", article)
        if source == "ready":
            mode = "stored"
        elif source == "new":
            mode = "now"
        elif source == "again":
            mode = "again"
        elif source == "pending":
            mode = "pending"
        else:
            mode = article.get("_fetch") or "auto"
        fresh = _take_article(_load_source(endpoint, article, transport, mode), article)
        if fresh.get("_terminal"):
            return fresh
        if fresh.get("_rewrite"):
            return _handle_one(
                settings, endpoint, article, "partial", root, transport, summarize_fn, ensure, partial_fn
            )
        if fresh.get("_later"):
            return {"_later": True, "retry_after": fresh.get("retry_after") or 120, "status": 204, "error": None, "data": {}}
        if fresh.get("_wait"):
            return {"status": 202, "retry_after": fresh["retry_after"], "error": None, "data": {}}
        if fresh.get("retry_after") and "source_text" not in fresh and "title" not in fresh:
            return fresh
        document = _document_from_source(article, fresh)
        document["language"] = language
        if len(str(document.get("text") or "").split()) < 12 and len(str(document.get("text") or "")) < 80:
            raise ValueError("The article text is too thin to summarize")
        article = dict(article)
        if fresh.get("revision") is not None:
            article["revision"] = fresh.get("revision")
        jobs.checkpoint()
        if source in {"fetch", "again", "pending"} and ensure is not None:
            ensure(settings, "main")
        _progress(settings, "summarizing", article)
        summary, title, title_status, excerpt, summary_status, excerpt_status = _generate(
            settings, article, document, language, summarize_fn
        )
        body = _write_body(article, language, title, summary, excerpt)
    jobs.checkpoint()
    if title_status == "ok" and (title or "").strip():
        article = dict(article)
        article["title"] = str(title).strip()[:500]
    _progress(settings, "writing", article)
    stage_result(root, endpoint["name"], article["id"], body)
    result = _send(endpoint, article["id"], body, transport)
    if 200 <= int(result.get("status") or 0) < 300 or result.get("status") == 409:
        if result.get("status") == 409:
            retried = _retry_revision(endpoint, {"id": article["id"], "body": body}, transport)
            if retried and 200 <= int(retried.get("status") or 0) < 300:
                _outbox_path(root, endpoint["name"], article["id"]).unlink(missing_ok=True)
                _note_write(article, source, body, summary_status, excerpt_status, root)
                return retried
        else:
            _outbox_path(root, endpoint["name"], article["id"]).unlink(missing_ok=True)
            _note_write(article, source, body, summary_status, excerpt_status, root)
    return result


def _page(result):
    body = result.get("data") or {}
    if isinstance(body, dict) and isinstance(body.get("data"), list):
        meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
        return body["data"], meta.get("next_cursor") or None
    if isinstance(body, list):
        return body, None
    return [], None


def _walk(
    endpoint,
    processing,
    transport,
    cooldown,
    now,
    want,
    max_age,
    source_text=None,
    industry=None,
    published_from=None,
):
    """Read oldest-first pages until enough articles are still worth doing."""
    found = []
    cursor = None
    for _page_number in range(MAX_LIST_PAGES):
        result = transport(
            "GET",
            _list_url(
                endpoint,
                processing,
                LIST_PAGE,
                cursor,
                source_text=source_text,
                industry=industry,
                published_from=published_from,
            ),
            endpoint["token"],
            None,
        )
        if result.get("retry_after") or result.get("status") != 200:
            return found, result
        rows, cursor = _page(result)
        for article in rows:
            if isinstance(article, dict) and retryable(cooldown, article, now, max_age):
                found.append(article)
                if len(found) >= want:
                    return found, None
        if not cursor or not rows:
            return found, None
    return found, None


def _collect(endpoints, transport, limit, cooldown, now, max_age=None):
    if max_age is None:
        max_age = article_max_age()
    groups = []
    for endpoint in endpoints:
        group = {"endpoint": endpoint, "parsed": [], "ready": [], "new": [], "summarized": [], "error": None}
        remaining = limit
        plan = (
            ("parsed", "parsed", None),
            ("ready", "new", "ok"),
            ("new", "new", "none"),
        )
        for source, processing, source_text in plan:
            if source == "new" and (group["parsed"] or group["ready"]):
                break
            if remaining <= 0:
                break
            rows, problem = _walk(
                endpoint,
                processing,
                transport,
                cooldown,
                now,
                remaining if source != "new" else min(remaining, 4),
                max_age,
                source_text=source_text,
            )
            if problem and (problem.get("retry_after") or problem.get("status") != 200):
                if problem.get("retry_after"):
                    return groups, problem
                group["error"] = problem.get("error") or f"HTTP {problem.get('status')}"
                break
            group[source] = rows
            remaining -= len(rows)
        groups.append(group)
    return groups, None


def _published_from(now, max_age):
    return datetime.fromtimestamp(now - max_age, timezone.utc).isoformat()


def discover_desks(base_url, transport, token):
    """Enabled desks, in the order Herald Fox lists them. Empty when the list is missing."""
    result = transport("GET", str(base_url).rstrip("/") + "/v1/desks", token, None)
    if int(result.get("status") or 0) != 200:
        return []
    rows = _data(result)
    if not isinstance(rows, list):
        return []
    slugs = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        slug = str(row.get("slug") or "").strip()
        if slug and slug not in slugs:
            slugs.append(slug)
    return slugs


def _turn_path(root):
    return _root(root) / "desk-turn.json"


def load_desk_turn(root):
    path = _turn_path(root)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    last = data.get("last")
    return str(last) if last else None


def save_desk_turn(root, industry):
    path = _turn_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"last": industry or ""}) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _adopt(group, key, rows, problem):
    if problem and problem.get("retry_after"):
        return problem
    if problem and problem.get("status") != 200:
        group["error"] = problem.get("error") or f"HTTP {problem.get('status')}"
        return None
    group[key].extend(rows)
    return None


def _collect_desks(endpoints, desks, transport, limit, cooldown, now, max_age=None):
    """One stored-text article per desk. A desk with no page text is left alone."""
    if max_age is None:
        max_age = article_max_age()
    published_from = _published_from(now, max_age)
    groups = []
    for endpoint in endpoints:
        slugs = [endpoint["industry"]] if endpoint.get("industry") else list(desks)
        group = {
            "endpoint": endpoint,
            "parsed": [],
            "ready": [],
            "new": [],
            "again": [],
            "pending": [],
            "summarized": [],
            "error": None,
        }
        for slug in slugs:
            if group.get("error"):
                break
            parsed, problem = _walk(
                endpoint, "parsed", transport, cooldown, now, limit, max_age,
                industry=slug, published_from=published_from,
            )
            stopped = _adopt(group, "parsed", parsed, problem)
            if stopped:
                return groups, stopped
            if group.get("error"):
                break
            ready, problem = _walk(
                endpoint, "new", transport, cooldown, now, limit, max_age,
                source_text="ok", industry=slug, published_from=published_from,
            )
            stopped = _adopt(group, "ready", ready, problem)
            if stopped:
                return groups, stopped
            if group.get("error"):
                break
        groups.append(group)
    return groups, None


def _ready_on_desk(endpoint, slug, transport, cooldown, now, max_age):
    """The oldest stored-text article on one desk, or nothing."""
    published_from = _published_from(now, max_age)
    plan = (("parsed", None, "parsed"), ("new", "ok", "ready"))
    for processing, source_text, source in plan:
        rows, problem = _walk(
            endpoint,
            processing,
            transport,
            cooldown,
            now,
            1,
            max_age,
            source_text=source_text,
            industry=slug,
            published_from=published_from,
        )
        if problem and (problem.get("retry_after") or problem.get("status") != 200):
            return None, problem
        if rows:
            return (endpoint, rows[0], source), None
    for source_text in ("pending", "none", "failed", "blocked", "skipped"):
        rows, problem = _walk(
            endpoint,
            "new",
            transport,
            cooldown,
            now,
            1,
            max_age,
            source_text=source_text,
            industry=slug,
            published_from=published_from,
        )
        if problem and (problem.get("retry_after") or problem.get("status") != 200):
            return None, problem
        if rows:
            return (endpoint, rows[0], "partial"), None
    return None, None


def _next_desk_article(endpoint, desks, transport, cooldown, now, max_age, start_after, pause):
    """One article from the next desk that has stored text. Empty desks are skipped."""
    order = list(desks)
    if start_after in order:
        index = (order.index(start_after) + 1) % len(order)
        order = order[index:] + order[:index]
    for index, slug in enumerate(order):
        if index:
            pause(DESK_PAUSE)
        log.info("desk fetch: %s", slug)
        item, problem = _ready_on_desk(endpoint, slug, transport, cooldown, now, max_age)
        if problem and problem.get("retry_after"):
            return None, problem
        if problem and problem.get("status") != 200:
            log.warning("desk %s: %s", slug, problem.get("error") or problem.get("status"))
            continue
        if item is None:
            log.info("desk %s: no pending article", slug)
            continue
        return item, None
    return None, None


def _misleading(detail):
    text = (detail or "").strip()
    if text.startswith("Herald Fox is still reading"):
        return True
    return text in {
        "Herald Fox could not fetch the article",
        "Herald Fox could not fetch the article: no text",
    }


def reconcile_results(root, endpoints, transport):
    """Replace a bare fetch failure with the server's real state. A wait is removed."""
    from brief.standing import RESULT_KEEP, drop_result, recent_results

    if not endpoints:
        return
    endpoint = endpoints[0]
    for item in recent_results(root, limit=RESULT_KEEP):
        if item.get("ok") or not item.get("id") or not _misleading(item.get("detail") or ""):
            continue
        try:
            fresh = _get_detail(endpoint, item["id"], transport)
        except ValueError:
            continue
        if not isinstance(fresh, dict) or (fresh.get("retry_after") and "title" not in fresh):
            return
        status = fresh.get("source_text_status")
        if status == "pending":
            drop_result(item["id"], root=root)
            continue
        if status in (None, "", "ok", "expired"):
            drop_result(item["id"], root=root)
            continue
        if status in {"blocked", "skipped", "failed"}:
            from brief.standing import replace_result

            replace_result(
                item["id"],
                detail=_source_problem(fresh),
                retry=status == "failed",
                root=root,
            )


def _remember(persist, settings, **fields):
    activity.set_poll(**fields)
    persist(settings)


def poll_once(
    settings,
    phase,
    *,
    root=None,
    persist=None,
    transport=None,
    summarize_fn=None,
    partial_fn=None,
    ensure=None,
    stop_models=None,
    now=None,
):
    """One idle pass. Returns how many seconds to wait before the next pass."""
    root = _root(root)
    persist = persist or activity.view
    transport = transport or partner_request
    summarize_fn = summarize_fn or default_summarize
    ensure = ensure or engines.ensure
    stop_models = stop_models or engines.stop_all
    now = time.time() if now is None else now
    if phase.get("state") != "idle":
        return 2
    if jobs.yield_requested():
        return 2
    if queue_stopped(root):
        _remember(persist, settings, stopped=True, sleep_armed=False, empty_polls=0, step=None)
        try:
            stop_models()
        except Exception:
            log.exception("could not stop model servers while stopped")
        return 5
    forced = take_force(root)
    if forced:
        return _forced_pass(
            settings,
            forced,
            root=root,
            persist=persist,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=ensure,
        )
    if queue_paused(root):
        _remember(persist, settings, paused=True, sleep_armed=False, empty_polls=0)
        try:
            stop_models()
        except Exception:
            log.exception("could not stop model servers while paused")
        return 5
    try:
        cfg = load_config(root)
    except EndpointError as exc:
        _remember(persist, settings, last_error=str(exc), last_poll=_now_iso())
        log.warning("%s", exc)
        return 60
    _remember(
        persist,
        settings,
        empty_target=cfg["empty_polls"],
        last_poll=_now_iso(),
        last_error=None,
    )
    left, retry = flush_outbox(root, cfg["endpoints"], transport)
    _remember(persist, settings, outbox=left)
    if retry:
        _remember(persist, settings, empty_polls=0, sleep_armed=False, last_error="endpoint asked to slow down")
        return retry
    if left:
        _remember(persist, settings, empty_polls=0, sleep_armed=False, last_error="a result is still waiting to be sent")
        return cfg["poll_seconds"]
    try:
        reconcile_results(root, cfg["endpoints"], transport)
    except Exception:
        log.exception("could not correct a fetch result")
    cooldown = load_cooldown(root)
    max_age = article_max_age(settings)
    desks = []
    if cfg["endpoints"]:
        first = cfg["endpoints"][0]
        try:
            desks = discover_desks(first["base_url"], transport, first["token"])
        except Exception:
            log.exception("could not list desks")
            desks = []
    pause_after = 5
    if desks:
        item, limited = _next_desk_article(
            cfg["endpoints"][0],
            desks,
            transport,
            cooldown,
            now,
            max_age,
            load_desk_turn(root),
            time.sleep,
        )
        groups = []
        errors = []
        task = "summarize" if item else None
        items = [item] if item else []
        pause_after = DESK_PAUSE
    else:
        groups, limited = _collect(cfg["endpoints"], transport, cfg["batch_limit"], cooldown, now, max_age)
        if limited and limited.get("retry_after"):
            _remember(persist, settings, empty_polls=0, sleep_armed=False, last_error="endpoint asked to slow down")
            return limited["retry_after"]
        errors = [group["error"] for group in groups if group.get("error")]
        if errors:
            _remember(persist, settings, last_error=errors[0])
        task, items = choose_batch(groups, cooldown, now, cfg["batch_limit"], max_age)
    if limited and limited.get("retry_after"):
        _remember(persist, settings, empty_polls=0, sleep_armed=False, last_error="endpoint asked to slow down")
        return limited["retry_after"]
    if not items:
        count = int(activity.poll_state()["empty_polls"]) + 1
        armed = count >= cfg["empty_polls"]
        _remember(persist, settings, empty_polls=count, sleep_armed=armed, outbox=0)
        if armed and count == cfg["empty_polls"]:
            stop_models()
            if not cfg["endpoints"]:
                log.info("no endpoints configured; empty poll %s/%s", count, cfg["empty_polls"])
            else:
                log.info("no runnable work; empty poll %s/%s", count, cfg["empty_polls"])
        return cfg["poll_seconds"]
    _remember(persist, settings, empty_polls=0, sleep_armed=False, last_error=errors[0] if errors else None)
    save_desk_turn(root, items[-1][1].get("industry") or "")
    log.info(
        "desk turn: %s",
        ", ".join(f"{article.get('industry') or '?'} ({source})" for _endpoint, article, source in items),
    )
    try:
        result = process_batch(
            settings,
            task,
            items,
            root=root,
            transport=transport,
            summarize_fn=summarize_fn,
            partial_fn=partial_fn,
            ensure=ensure,
        )
    except jobs.Busy:
        return 2
    except jobs.Stopped:
        _remember(persist, settings, stopped=True, sleep_armed=False, step=None)
        return 5
    except SummaryError as exc:
        from brief.standing import add_result

        message = str(exc)[:400]
        add_result(ok=False, title="Summary model", task="summarize", detail=message)
        cooldown = load_cooldown(root)
        for _endpoint, article, _source in items:
            hold(cooldown, article.get("id"), now)
        save_cooldown(root, cooldown)
        _remember(persist, settings, last_error=message, step=None)
        return cfg["poll_seconds"]
    if result.get("retry_after"):
        _remember(persist, settings, last_error="endpoint asked to slow down")
        return result["retry_after"]
    return pause_after


def _release_article(root, article_id):
    """An interrupted article stays eligible. A cooldown must not hide it."""
    if not article_id:
        return
    key = str(article_id)
    remember_interrupted(root, key)
    cooldown = load_cooldown(root)
    cooldown.pop(key, None)
    save_cooldown(root, cooldown)


def process_batch(settings, task, items, *, root, transport, summarize_fn, ensure, partial_fn=None):
    from brief.jobs import Stopped

    model = "main" if task == "summarize" else None
    cooldown = load_cooldown(root)
    now = time.time()
    try:
        with jobs.session(task, settings, model=model, timeout=0, ensure_fn=ensure):
            for endpoint, article, source in items:
                if jobs.yield_requested():
                    break
                try:
                    result = _handle_one(
                        settings, endpoint, article, source, root, transport, summarize_fn, ensure, partial_fn
                    )
                except Stopped:
                    key = str(article.get("id") or "")
                    cooldown.pop(key, None)
                    if key:
                        remember_interrupted(root, key)
                    detail = (
                        "A document took the GPU before the summary was saved. It will run again."
                        if jobs.interrupted()
                        else "Stopped before the summary was saved. It will run again."
                    )
                    _record(article, source, False, detail, root=root)
                    return {"status": 200, "retry_after": None, "error": None, "stopped": True}
                except ValueError as exc:
                    message = str(exc)
                    log.info("skip %s: %s", article.get("id"), message)
                    _record(article, source, False, message, root=root)
                    strike(
                        cooldown,
                        article.get("id"),
                        now,
                        summary=message.startswith(("summary failed the checker", "title failed the checker")),
                    )
                    continue
                if result.get("_later"):
                    hold(cooldown, article.get("id"), now, seconds=int(result.get("retry_after") or 120))
                    log.info("page text not ready for %s; trying again shortly", article.get("id"))
                    continue
                if result.get("_terminal"):
                    state = result["_terminal"]
                    detail = _source_problem(result.get("article") or article)
                    _record(article, source, False, detail, retry=state == "failed", root=root)
                    hold(cooldown, article.get("id"), now, seconds=6 * 3600)
                    continue
                if int(result.get("status") or 0) == 202:
                    hold(cooldown, article.get("id"), now, seconds=int(result.get("retry_after") or 30))
                    try:
                        _handle_one(
                            settings,
                            endpoint,
                            article,
                            "partial",
                            root,
                            transport,
                            summarize_fn,
                            ensure,
                            partial_fn,
                        )
                    except ValueError as exc:
                        message = str(exc)
                        log.info("skip %s: %s", article.get("id"), message)
                        _record(article, "partial", False, message, root=root)
                        strike(
                            cooldown,
                            article.get("id"),
                            now,
                            summary=message.startswith(("summary failed the checker", "title failed the checker")),
                        )
                    continue
                if result.get("retry_after"):
                    return result
                status = int(result.get("status") or 0)
                if status and not 200 <= status < 300 and status != 409:
                    message = result.get("error") or f"HTTP {status}"
                    log.info("write failed for %s: %s", article.get("id"), message)
                    _record(article, source, False, message, root=root)
                    strike(cooldown, article.get("id"), now)
            return {"status": 200, "retry_after": None, "error": None}
    except Stopped:
        return {"status": 200, "retry_after": None, "error": None, "stopped": True}
    finally:
        for article_id in load_interrupted(root):
            cooldown.pop(str(article_id), None)
        save_cooldown(root, cooldown)


def _resume_stamp(root):
    path = _root(root) / "resumed-at"
    if not path.exists():
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def on_resume(settings, root=None, persist=None):
    root = _root(root)
    persist = persist or activity.view
    _cooldown_path(root).unlink(missing_ok=True)
    _remember(persist, settings, empty_polls=0, sleep_armed=False, last_error=None)


def _retry_stamp(root):
    path = _root(root) / "retry-at"
    if not path.exists():
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _stopped_path(root):
    return _root(root) / "stopped"


def queue_stopped(root=None):
    return _stopped_path(root).exists()


def _interrupted_path(root):
    return _root(root) / "interrupted.json"


def load_interrupted(root=None):
    path = _interrupted_path(root)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if item]


def save_interrupted(root, ids):
    path = _interrupted_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ids) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def remember_interrupted(root, article_id):
    key = str(article_id or "")
    if not key:
        return
    ids = load_interrupted(root)
    if key not in ids:
        ids.append(key)
    save_interrupted(root, ids)


def _state_file(root):
    path = _root(root) / "state.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def recover_interrupted(root=None):
    """A kill during a summary must not leave that article cooling."""
    root = _root(root)
    state = _state_file(root)
    ids = load_interrupted(root)
    if state.get("state") in {"working", "preparing"} and state.get("article_id"):
        ids.append(str(state["article_id"]))
    if state.get("forcing"):
        ids.append(str(state["forcing"]))
    cooldown = load_cooldown(root)
    for article_id in ids:
        cooldown.pop(str(article_id), None)
    save_cooldown(root, cooldown)
    save_interrupted(root, [])
    (root / "busy").unlink(missing_ok=True)
    return ids


def set_queue_stopped(stopped, root=None, stop_models=None):
    """Stop the queue now, unload the model, and keep the current article eligible."""
    from brief import engines, jobs

    root_path = _root(root)
    root_path.mkdir(parents=True, exist_ok=True)
    path = _stopped_path(root_path)
    if stopped:
        path.write_text("stopped\n", encoding="utf-8")
        jobs.request_stop()
        current = activity.poll_state()
        for article_id in (current.get("article_id"), current.get("forcing")):
            if article_id:
                remember_interrupted(root_path, article_id)
                cooldown = load_cooldown(root_path)
                cooldown.pop(str(article_id), None)
                save_cooldown(root_path, cooldown)
        activity.set_poll(stopped=True, sleep_armed=False, empty_polls=0, step=None)
        try:
            (stop_models or engines.stop_all)()
        except Exception:
            log.exception("could not unload the model")
        log.info("queue stopped")
        return True
    path.unlink(missing_ok=True)
    jobs.clear_stop()
    recover_interrupted(root_path)
    activity.set_poll(stopped=False, empty_polls=0, sleep_armed=False, last_error=None)
    log.info("queue resumed")
    return False


def _pause_path(root):
    return _root(root) / "paused"


def queue_paused(root=None):
    return _pause_path(root).exists()


def set_queue_paused(paused, root=None):
    """Hold the queue. A job already running is left to finish."""
    path = _pause_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if paused:
        path.write_text("paused\n", encoding="utf-8")
    else:
        path.unlink(missing_ok=True)
    activity.set_poll(paused=bool(paused), sleep_armed=False)
    log.info("queue %s", "paused" if paused else "resumed")
    return bool(paused)


def _force_path(root):
    return _root(root) / "force.json"


def load_force(root=None):
    path = _force_path(root)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if item]


def save_force(root, ids):
    path = _force_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ids) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def take_force(root):
    ids = load_force(root)
    if not ids:
        return None
    chosen = ids.pop(0)
    save_force(root, ids)
    return chosen


def _force_stamp(root):
    path = _root(root) / "force-at"
    if not path.exists():
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def ask_force(article_id, root=None):
    """Run this article once, ahead of the queue, even if it is cooling or too old."""
    key = _safe(article_id, "article id")
    root_path = _root(root)
    ids = load_force(root_path)
    if key not in ids:
        ids.append(key)
    save_force(root_path, ids)
    cooldown = load_cooldown(root_path)
    cooldown.pop(key, None)
    save_cooldown(root_path, cooldown)
    root_path.mkdir(parents=True, exist_ok=True)
    (root_path / "force-at").write_text(str(time.time()), encoding="utf-8")
    _publish_force(root_path)
    log.info("force retry queued for %s", key)
    return key


def ask_retry(root=None):
    """Ask the running poll loop to clear the cooldown and check the queue now."""
    root_path = _root(root)
    root_path.mkdir(parents=True, exist_ok=True)
    path = root_path / "retry-at"
    path.write_text(str(time.time()), encoding="utf-8")
    return path


def prepare_retry(settings, root=None, persist=None, reset=None):
    """Drop skipped articles and allow systemd to start the model units again."""
    root = _root(root)
    persist = persist or activity.view
    reset = reset or engines.reset_failed
    reset()
    _cooldown_path(root).unlink(missing_ok=True)
    _remember(persist, settings, empty_polls=0, sleep_armed=False, last_error=None)
    log.info("retry: cooldown cleared, model units allowed to start")


def _publish_force(root, forcing=_KEEP):
    fields = {"forced": load_force(root)}
    if forcing is not _KEEP:
        fields["forcing"] = forcing
    activity.set_poll(**fields)


def _forced_pass(settings, article_id, *, root, persist, transport, summarize_fn, ensure):
    """One explicit retry. The age window and the cooldown do not apply."""
    _publish_force(root, article_id)
    try:
        return _forced_work(
            settings,
            article_id,
            root=root,
            persist=persist,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=ensure,
        )
    finally:
        _publish_force(root, None)


def _forced_work(settings, article_id, *, root, persist, transport, summarize_fn, ensure):
    try:
        cfg = load_config(root)
    except EndpointError as exc:
        _record({"id": article_id, "title": article_id}, "force", False, str(exc))
        return 5
    if not cfg["endpoints"]:
        _record({"id": article_id, "title": article_id}, "force", False, "No endpoint is configured")
        return 5
    endpoint = cfg["endpoints"][0]
    detail = transport("GET", _article_url(endpoint, article_id), endpoint["token"], None)
    if detail.get("retry_after"):
        ids = load_force(root)
        ids.insert(0, article_id)
        save_force(root, ids)
        return detail["retry_after"]
    if int(detail.get("status") or 0) != 200:
        _record(
            {"id": article_id, "title": article_id},
            "force",
            False,
            _read_error(detail, "Could not read the article"),
        )
        return 5
    fresh = _data(detail)
    if not isinstance(fresh, dict):
        _record({"id": article_id, "title": article_id}, "force", False, "Could not read the article")
        return 5
    processing = str(fresh.get("processing") or "")
    if processing == "ready":
        _record(fresh, "force", True, fresh.get("summary") or "This article is already complete.")
        return 5
    if processing == "new":
        status = fresh.get("source_text_status") if "source_text_status" in fresh else None
        fresh = dict(fresh)
        if status == "ok":
            task, source = "summarize", "ready"
        elif status == "pending":
            return 5
        elif status in {"blocked", "skipped"}:
            _record(fresh, "force", False, _source_problem(fresh), retry=False)
            return 5
        elif status == "failed":
            fresh["_fetch"] = "again"
            task, source = "summarize", "fetch"
        elif "source_text_status" in fresh:
            fresh["_fetch"] = "now"
            task, source = "summarize", "fetch"
        else:
            task, source = "summarize", "new"
    elif processing == "parsed":
        task, source = "summarize", "parsed"
    elif processing == "summarized":
        _record(fresh, "force", True, fresh.get("summary") or "This article already has a summary.")
        return 5
    elif processing == "partial":
        fresh = dict(fresh)
        if fresh.get("source_text_status") == "ok" or _good_text(fresh):
            task, source = "summarize", "ready"
        else:
            task, source = "summarize", "partial"
    else:
        _record(fresh, "force", False, f"This article is {processing or 'not waiting for work'}.")
        return 5
    _remember(persist, settings, empty_polls=0, sleep_armed=False, paused=queue_paused(root))
    try:
        result = process_batch(
            settings,
            task,
            [(endpoint, fresh, source)],
            root=root,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=ensure,
        )
    except jobs.Busy:
        ids = load_force(root)
        ids.insert(0, article_id)
        save_force(root, ids)
        return 2
    if result.get("retry_after"):
        return result["retry_after"]
    return 5


def poll_loop(settings, stop):
    """Poll while this process is up. Load a model only after a job asks for one."""
    root = config.CONFIG_DIR
    log.info("stopping model servers before polling")
    try:
        engines.stop_all()
    except Exception:
        log.exception("could not stop model servers")
    if queue_stopped(root):
        jobs.request_stop()
    else:
        jobs.clear_stop()
        try:
            recover_interrupted(root)
        except Exception:
            log.exception("could not recover an interrupted article")
    activity.set_poll(
        sleep_armed=False,
        empty_polls=0,
        last_error=None,
        outbox=0,
        paused=queue_paused(root),
        stopped=queue_stopped(root),
        forced=load_force(root),
        forcing=None,
    )
    try:
        activity.view(settings)
    except Exception:
        log.exception("could not publish the idle state")
    seen = _resume_stamp(root)
    retry_seen = _retry_stamp(root)
    force_seen = _force_stamp(root)
    next_poll = 0
    last_persist = 0
    while not stop.is_set():
        stamp = _resume_stamp(root)
        if stamp != seen:
            seen = stamp
            log.info("resumed; checking endpoints")
            try:
                on_resume(settings, root)
            except Exception:
                log.exception("resume reset failed")
            next_poll = 0
        retry_stamp = _retry_stamp(root)
        if retry_stamp != retry_seen:
            retry_seen = retry_stamp
            log.info("retry requested")
            try:
                prepare_retry(settings, root)
            except Exception:
                log.exception("retry failed")
            next_poll = 0
        force_stamp = _force_stamp(root)
        if force_stamp != force_seen:
            force_seen = force_stamp
            log.info("force retry requested")
            next_poll = 0
        now = time.time()
        if now >= next_poll:
            try:
                phase = activity.view(settings)
                last_persist = now
                if phase.get("state") != "idle":
                    next_poll = now + 2
                else:
                    delay = poll_once(settings, phase)
                    next_poll = time.time() + delay
            except Exception:
                log.exception("poll failed")
                next_poll = time.time() + 60
        elif now - last_persist > 15:
            try:
                activity.view(settings)
                last_persist = now
            except Exception:
                log.exception("could not publish the idle state")
        stop.wait(2)
