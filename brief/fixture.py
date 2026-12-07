"""Local stand-in for the Herald Fox partner article API. Binds to localhost only."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def processing_of(row):
    has_content = bool(row.get("content"))
    has_summary = bool(row.get("summary"))
    if has_content and has_summary:
        return "ready"
    if has_content:
        return "parsed"
    if has_summary:
        return "summarized"
    return "new"


def new_article(**fields):
    row = {
        "id": fields["id"],
        "industry": fields.get("industry") or "legal",
        "language": fields.get("language") or "en",
        "title": fields.get("title") or "Harbor ferry adds a sailing",
        "url": fields.get("url") or "https://publisher.example/ferry",
        "publisher": fields.get("publisher") or "North Line",
        "published_at": fields.get("published_at"),
        "fetched_at": None,
        "updated_at": "2026-11-30T16:00:00+00:00",
        "status": fields.get("status") or "published",
        "summary_source": None,
        "source_id": None,
        "revision": int(fields.get("revision") or 1),
        "excerpt": fields.get("excerpt") or "",
        "summary": fields.get("summary"),
        "summary_language": fields.get("summary_language"),
        "content": fields.get("content"),
        "source_text": fields.get("source_text"),
        "source_text_status": fields.get("source_text_status"),
        "source_text_error": fields.get("source_text_error"),
    }
    row["processing"] = processing_of(row)
    return row


class PartnerStore:
    def __init__(self, key="test-key"):
        self.key = key
        self.articles = {}
        self.fail_patches = 0
        self.patches = []
        self.posts = []

    def add(self, **fields):
        row = new_article(**fields)
        self.articles[row["id"]] = row
        return row


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send(self, code, payload, extra=None):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        if self.headers.get("X-API-Key") != self.server.store.key:
            self._send(401, {"type": "unauthorized", "title": "Unauthorized", "status": 401, "detail": "An API key is required"})
            return False
        return True

    def _article_id(self, path):
        parts = [part for part in path.split("/") if part]
        if len(parts) >= 4 and parts[:3] == ["v1", "partner", "articles"]:
            return parts[3]
        return None

    def do_GET(self):
        if not self._authorized():
            return
        parsed = urlparse(self.path)
        article_id = self._article_id(parsed.path)
        if article_id:
            row = self.server.store.articles.get(article_id)
            if row is None:
                self._send(404, {"detail": "Article not found."})
                return
            self._send(200, {"data": dict(row)})
            return
        query = parse_qs(parsed.query)
        rows = list(self.server.store.articles.values())
        for key in ("processing", "status", "language", "industry"):
            wanted = (query.get(key) or [None])[0]
            if wanted:
                rows = [row for row in rows if row.get(key) == wanted]
        source_text = (query.get("source_text") or [None])[0]
        if source_text:
            def _state(row):
                return row.get("source_text_status") or "none"

            if source_text == "none":
                rows = [row for row in rows if _state(row) in {"none", "expired"}]
            else:
                rows = [row for row in rows if _state(row) == source_text]
        limit = int((query.get("limit") or ["50"])[0])
        public = []
        for row in rows[:limit]:
            item = dict(row)
            item.pop("content", None)
            item.pop("excerpt", None)
            item.pop("summary", None)
            item.pop("source_text", None)
            public.append(item)
        self._send(200, {"data": public, "meta": {"count": len(public), "next_cursor": None}})

    def do_POST(self):
        if not self._authorized():
            return
        parsed = urlparse(self.path)
        if not parsed.path.rstrip("/").endswith("/source-text"):
            self._send(404, {"detail": "Not found."})
            return
        article_id = self._article_id(parsed.path)
        row = self.server.store.articles.get(article_id or "")
        if row is None:
            self._send(404, {"detail": "Article not found."})
            return
        self.server.store.posts.append(article_id)
        query = parse_qs(parsed.query)
        if row.get("source_text_status") == "pending" and "refresh" not in query:
            self._send(202, {"data": dict(row)}, extra={"Retry-After": "30"})
            return
        text = row.get("source_text") or (
            "The harbor ferry carried 1200 people across the bay this morning and back again."
        )
        row["source_text"] = text
        row["source_text_status"] = "ok"
        row["source_text_error"] = None
        self._send(200, {"data": dict(row)})

    def do_PATCH(self):
        if not self._authorized():
            return
        article_id = self._article_id(urlparse(self.path).path)
        row = self.server.store.articles.get(article_id or "")
        if row is None:
            self._send(404, {"detail": "Article not found."})
            return
        length = int(self.headers.get("Content-Length") or "0")
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:
            self._send(422, {"detail": "Body must be JSON"})
            return
        if self.server.store.fail_patches > 0:
            self.server.store.fail_patches -= 1
            self._send(503, {"detail": "unavailable"})
            return
        expected = payload.get("expected_revision")
        if expected is not None and int(expected) != int(row["revision"]):
            self._send(409, {"detail": "conflict"})
            return
        for field in ("title", "excerpt", "content", "summary"):
            if payload.get(field):
                row[field] = payload[field]
        if payload.get("summary_language"):
            row["summary_language"] = payload["summary_language"]
        if payload.get("summary"):
            row["summary_source"] = "partner"
        row["revision"] = int(row["revision"]) + 1
        row["processing"] = processing_of(row)
        self.server.store.patches.append({"id": article_id, "body": payload})
        self._send(200, {"data": dict(row)})


def serve_partner(store):
    """Return (server, url). Call shutdown() when finished."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.store = store
    thread = threading.Thread(target=httpd.serve_forever, name="brief-fixture", daemon=True)
    thread.start()
    host, port = httpd.server_address
    return httpd, f"http://{host}:{port}"
