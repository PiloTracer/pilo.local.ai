"""Local page on this computer, and the HTTPS API your servers call."""

import hmac
import html
import json
import logging
import ssl
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from brief import activity, auth, config, jobs
from brief.idle import annotate
from brief.article import build_article, document_from_request, languages_from
from brief.extract import clean_text, fetch_article, fetch_document
from brief.summarize import SummaryError, complete, read_page, summarize


log = logging.getLogger("brief")
_INDEX = config.ROOT / "static" / "index.html"
_LOGIN = config.ROOT / "static" / "login.html"


def bearer_ok(header, token):
    prefix = "Bearer "
    if not header or not header.startswith(prefix):
        return False
    got = header[len(prefix) :].strip()
    if len(got) != len(token):
        return False
    return hmac.compare_digest(got, token)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "brief"

    def handle_one_request(self):
        self.connection.settimeout(600)
        super().handle_one_request()

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _local(self):
        return getattr(self.server, "local_only", False)

    def _session_token(self):
        header = self.headers.get("Cookie", "")
        for part in header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == auth.COOKIE:
                return value
        return ""

    def _signed_in(self):
        return self._local() and auth.session_ok(self._session_token())

    def _html(self, code, body, cookie=None, clear_cookie=False):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", auth.cookie_header(cookie))
        if clear_cookie:
            self.send_header("Set-Cookie", auth.cookie_header(clear=True))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location, cookie=None, clear_cookie=False):
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", auth.cookie_header(cookie))
        if clear_cookie:
            self.send_header("Set-Cookie", auth.cookie_header(clear=True))
        self.end_headers()

    def _form(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if length <= 0 or length > 8192:
            return {}
        try:
            raw = self.rfile.read(length).decode("utf-8")
        except UnicodeDecodeError:
            return {}
        parsed = urllib.parse.parse_qs(raw, keep_blank_values=True, max_num_fields=12)
        return {key: values[0] for key, values in parsed.items() if values}

    def _gate_page(self, note=""):
        name = html.escape(auth.username_of(), quote=True)
        page = _INDEX.read_text(encoding="utf-8").replace("__USERNAME__", name)
        if note:
            page = page.replace(
                '<p id="credential-note" class="facts"></p>',
                f'<p id="credential-note" class="note">{html.escape(note)}</p>',
            )
        return page

    def _login_page(self, mode, message=""):
        if mode == "create":
            title = "Create a login"
            intro = "Choose a username and password for this computer. The browser can save them. You can change them after you sign in."
            form = """
    <form method="post" action="/account" autocomplete="on">
      <label for="username">Username</label>
      <input id="username" name="username" type="text" autocomplete="username" autocapitalize="none" spellcheck="false" required>
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="new-password" required>
      <label for="password-again">Password again</label>
      <input id="password-again" name="password_again" type="password" autocomplete="new-password" required>
      <button type="submit">Create login</button>
    </form>"""
        else:
            title = "Sign in"
            intro = "Sign in to the queue on this computer."
            form = """
    <form method="post" action="/login" autocomplete="on">
      <label for="username">Username</label>
      <input id="username" name="username" type="text" autocomplete="username" autocapitalize="none" spellcheck="false" required>
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required>
      <button type="submit">Sign in</button>
    </form>"""
        note = f'<p class="note">{html.escape(message)}</p>' if message else ""
        page = _LOGIN.read_text(encoding="utf-8")
        return (
            page.replace("__TITLE__", html.escape(title))
            .replace("__INTRO__", html.escape(intro))
            .replace("__MESSAGE__", note)
            .replace("__FORM__", form)
        )

    def _authorized(self):
        if getattr(self.server, "local_only", False):
            return True
        settings = self.server.settings
        return bearer_ok(self.headers.get("Authorization", ""), settings.token)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/healthz", "/v1/state"):
            if not self._authorized():
                self._json(401, {"error": "Unauthorized"})
                return
            phase = activity.view(self.server.settings)
            body = annotate(self.server.settings, phase, age=0)
            from brief.standing import headline, model_line, recent_results

            body["results"] = recent_results()
            body["headline"] = headline(body)
            body["model_line"] = model_line(body)
            if path == "/healthz":
                body = {"ok": True, "state": body["state"], "sleep_ok": body["sleep_ok"]}
            self._json(200, body)
            return
        if path == "/" and self._local():
            if not auth.has_login():
                self._html(200, self._login_page("create"))
                return
            if not self._signed_in():
                self._html(200, self._login_page("sign-in"))
                return
            self._html(200, self._gate_page())
            return
        self._json(404, {"error": "Not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path in ("/login", "/account", "/logout"):
            self._login_post(path)
            return
        if path == "/v1/retry":
            if not self._local():
                self._json(404, {"error": "Not found"})
                return
            if not self._signed_in():
                self._json(401, {"error": "Sign in"})
                return
            from brief.queue import ask_retry

            ask_retry()
            self._json(200, {"ok": True})
            return
        if path == "/v1/pause":
            if not self._local():
                self._json(404, {"error": "Not found"})
                return
            if not self._signed_in():
                self._json(401, {"error": "Sign in"})
                return
            from brief.queue import queue_paused, set_queue_paused

            paused = not queue_paused()
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length > 0:
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._json(400, {"error": "Body must be JSON"})
                    return
                if isinstance(payload, dict) and "paused" in payload:
                    paused = bool(payload.get("paused"))
            self._json(200, {"ok": True, "paused": set_queue_paused(paused)})
            return
        if path == "/v1/stop":
            if not self._local():
                self._json(404, {"error": "Not found"})
                return
            if not self._signed_in():
                self._json(401, {"error": "Sign in"})
                return
            from brief.queue import queue_stopped, set_queue_stopped

            stopped = not queue_stopped()
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length > 0:
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._json(400, {"error": "Body must be JSON"})
                    return
                if isinstance(payload, dict) and "stopped" in payload:
                    stopped = bool(payload.get("stopped"))
            self._json(200, {"ok": True, "stopped": set_queue_stopped(stopped)})
            return
        if path == "/v1/force":
            if not self._local():
                self._json(404, {"error": "Not found"})
                return
            if not self._signed_in():
                self._json(401, {"error": "Sign in"})
                return
            from brief.queue import EndpointError, ask_force

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0:
                self._json(400, {"error": "Send the article id"})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json(400, {"error": "Body must be JSON"})
                return
            article_id = payload.get("id") if isinstance(payload, dict) else None
            try:
                queued = ask_force(article_id)
            except EndpointError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, {"ok": True, "id": queued})
            return
        if path not in (
            "/v1/summarize",
            "/v1/articles",
            "/v1/ocr",
            "/v1/documents",
            "/v1/chat/completions",
            "/chat/completions",
        ):
            self._json(404, {"error": "Not found"})
            return
        if not bearer_ok(self.headers.get("Authorization", ""), self.server.settings.token):
            self._json(401, {"error": "Unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if path == "/v1/documents":
            self.connection.settimeout(2 * 60 * 60)
            limit = None
        elif path == "/v1/ocr":
            limit = 12_000_000
        else:
            limit = 1_500_000
        if length <= 0 or (limit is not None and length > limit):
            self._json(400, {"error": "Request body is missing or too large"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"error": "Body must be JSON"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "Body must be a JSON object"})
            return
        if path in ("/v1/chat/completions", "/chat/completions"):
            self._chat(payload)
            return
        if path == "/v1/articles":
            self._article(payload)
            return
        if path == "/v1/ocr":
            self._ocr(payload)
            return
        if path == "/v1/documents":
            self._document(payload)
            return
        self._summarize(payload)

    def _login_post(self, path):
        if not self._local():
            self._json(404, {"error": "Not found"})
            return
        if path == "/logout":
            auth.clear_session()
            self._redirect("/", clear_cookie=True)
            return
        form = self._form()
        if path == "/login":
            token = auth.open_session(form.get("username", ""), form.get("password", ""))
            if token:
                self._redirect("/", cookie=token)
                return
            self._html(401, self._login_page("sign-in", "Username or password is wrong"))
            return
        if not auth.has_login():
            password, error = auth.prepare_new_password(form.get("password", ""), form.get("password_again", ""))
            if error or not password:
                self._html(400, self._login_page("create", error or "Password must be 8 to 200 characters"))
                return
            token, error = auth.create(form.get("username", ""), password)
            if not token:
                self._html(400, self._login_page("create", error))
                return
            self._redirect("/", cookie=token)
            return
        if not self._signed_in():
            self._html(401, self._login_page("sign-in", "Sign in before changing the login"))
            return
        password, error = auth.prepare_new_password(form.get("password", ""), form.get("password_again", ""))
        if error:
            self._html(400, self._gate_page(error))
            return
        token, error = auth.update(form.get("current_password", ""), form.get("username", ""), password)
        if not token:
            self._html(400, self._gate_page(error or "Could not save the login"))
            return
        self._redirect("/?saved=1", cookie=token)

    def _ocr(self, payload):
        import base64

        settings = self.server.settings
        raw = payload.get("image") or ""
        task = payload.get("task") or "text"
        if not isinstance(raw, str) or not isinstance(task, str):
            self._json(400, {"error": "image must be base64 and task must be text, table, or figure"})
            return
        if raw.startswith("data:") and "," in raw:
            raw = raw.split(",", 1)[1]
        raw = "".join(raw.split())
        try:
            decoded = base64.b64decode(raw, validate=True)
        except Exception:
            self._json(400, {"error": "image is not valid base64"})
            return
        if not decoded or len(decoded) > 8_000_000:
            self._json(400, {"error": "image is empty or larger than 8 MB"})
            return
        started = time.time()
        try:
            with jobs.session("ocr", settings, model="ocr"):
                text = read_page(settings, raw, task)
        except jobs.Busy:
            self._json(429, {"error": "Another summary is running. Try again shortly."})
            return
        except jobs.Stopped:
            self._json(409, {"error": "Stopped. The summary was not saved."})
            return
        except SummaryError as exc:
            message = str(exc)
            code = 503 if "not responding" in message else 500
            self._json(code, {"error": message[:500]})
            return
        except Exception:
            log.exception("ocr failed")
            self._json(500, {"error": "OCR failed. See the brief-api log on the home computer."})
            return
        self._json(
            200,
            {
                "text": text,
                "task": task,
                "model": settings.ocr_model,
                "elapsed_ms": int((time.time() - started) * 1000),
            },
        )

    def _document(self, payload):
        import base64

        from brief.documents import assemble, prepare

        settings = self.server.settings
        mode = str(payload.get("mode") or "").strip().lower()
        encoded = payload.get("file") or payload.get("content") or ""
        filename = payload.get("filename") or payload.get("name") or ""
        task = payload.get("task") or "text"
        if mode not in {"stir", "force", "slow"}:
            self._json(400, {"error": "mode must be stir, force, or slow"})
            return
        if not isinstance(encoded, str) or not isinstance(filename, str) or not isinstance(task, str):
            self._json(400, {"error": "file must be base64 and filename must be a string"})
            return
        if task not in {"text", "table", "figure"}:
            self._json(400, {"error": "task must be text, table, or figure"})
            return
        if encoded.startswith("data:") and "," in encoded:
            encoded = encoded.split(",", 1)[1]
        encoded = "".join(encoded.split())
        try:
            raw = base64.b64decode(encoded, validate=True)
        except Exception:
            self._json(400, {"error": "file is not valid base64"})
            return
        started = time.time()
        try:
            from brief import engines

            if mode == "slow":
                jobs.wait_until_idle(settings, jobs.STIR_WAIT)
            with jobs.priority(mode):
                with jobs.session("document", settings, model=None, timeout=jobs.STIR_WAIT):
                    jobs.clear_interrupt()
                    try:
                        prepared = prepare(raw, filename)
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                        return
                    if prepared.needs_ocr:

                        def reader(mime, blob):
                            import base64 as b64

                            data_url = f"data:{mime};base64," + b64.b64encode(blob).decode("ascii")
                            return read_page(settings, data_url, task, timeout=2 * 60 * 60)

                        engines.ensure(settings, "ocr")
                        text, ocr_labels = assemble(prepared, reader)
                        model = settings.ocr_model
                    else:
                        text, ocr_labels = assemble(prepared, lambda _mime, _blob: "")
                        model = None
                    if payload.get("summarize"):
                        from brief.article import build_article

                        document = {
                            "title": (payload.get("title") or filename or "Document")[:300],
                            "text": text,
                            "language": str(payload.get("language") or "").lower()[:2],
                        }
                        engines.ensure(settings, "main")
                        languages = [document["language"]] if document["language"] in {"en", "es"} else ["en", "es"]
                        article = build_article(settings, document, languages)
                    else:
                        article = None
        except jobs.Busy:
            self._json(429, {"error": "Another summary is running. Try again shortly."})
            return
        except jobs.Stopped:
            self._json(409, {"error": "Stopped. The document was not finished."})
            return
        except (SummaryError, ValueError) as exc:
            message = str(exc)
            if isinstance(exc, ValueError) or "too short" in message:
                code = 400
            elif "not responding" in message:
                code = 503
            else:
                code = 500
            self._json(code, {"error": message[:500]})
            return
        except Exception:
            log.exception("document failed")
            self._json(500, {"error": "The document could not be read. See the brief-api log on the home computer."})
            return
        body = {
            "text": text,
            "kind": prepared.kind,
            "pages": prepared.page_count,
            "ocr": ocr_labels,
            "truncated": prepared.truncated,
            "model": model,
            "elapsed_ms": int((time.time() - started) * 1000),
        }
        if article:
            body["summaries"] = article["summaries"]
            body["summary_status"] = article["summary_status"]
            body["summary_model"] = settings.model
        self._json(200, body)

    def _summarize(self, payload):
        settings = self.server.settings
        length = payload.get("length") or "standard"
        style = payload.get("format") or "bullets"
        text = payload.get("text") or ""
        url = payload.get("url") or ""
        if not isinstance(text, str) or not isinstance(url, str):
            self._json(400, {"error": "text and url must be strings"})
            return
        if length not in ("brief", "standard", "detailed") or style not in ("bullets", "paragraph"):
            self._json(400, {"error": "length must be brief, standard, or detailed; format must be bullets or paragraph"})
            return
        started = time.time()
        try:
            if not text.strip():
                if not url.strip():
                    self._json(400, {"error": "Paste an article or provide a url"})
                    return
                text = fetch_article(url.strip())
            text = clean_text(text)
            if len(text) < 40:
                self._json(400, {"error": "The article is too short to summarize"})
                return
            with jobs.session("summarize", settings, model="main"):
                summary, chunks = summarize(settings, text, length, style)
        except jobs.Busy:
            self._json(429, {"error": "Another summary is running. Try again shortly."})
            return
        except jobs.Stopped:
            self._json(409, {"error": "Stopped. The summary was not saved."})
            return
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except SummaryError as exc:
            message = str(exc)
            code = 503 if "not responding" in message else 500
            self._json(code, {"error": message[:500]})
            return
        except Exception:
            log.exception("summarize failed")
            self._json(500, {"error": "The summary failed. See the brief-api log on the home computer."})
            return
        self._json(
            200,
            {
                "summary": summary,
                "model": settings.model,
                "chunks": chunks,
                "elapsed_ms": int((time.time() - started) * 1000),
            },
        )

    def _article(self, payload):
        settings = self.server.settings
        started = time.time()
        try:
            languages = languages_from(payload)
            document = document_from_request(payload)
            if document is None:
                document = fetch_document(str(payload.get("url") or "").strip())
            with jobs.session("article", settings, model="main"):
                article = build_article(settings, document, languages)
        except jobs.Busy:
            self._json(429, {"error": "Another summary is running. Try again shortly."})
            return
        except jobs.Stopped:
            self._json(409, {"error": "Stopped. The summary was not saved."})
            return
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except SummaryError as exc:
            message = str(exc)
            code = 503 if "not responding" in message else 400 if "Provide" in message or "languages" in message or "too short" in message else 500
            self._json(code, {"error": message[:500]})
            return
        except Exception:
            log.exception("article failed")
            self._json(500, {"error": "The summary failed. See the brief-api log on the home computer."})
            return
        article["model"] = settings.model
        article["elapsed_ms"] = int((time.time() - started) * 1000)
        self._json(200, article)

    def _chat(self, payload):
        """OpenAI-compatible chat, which is what Pilo News calls today."""
        settings = self.server.settings
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            self._json(400, {"error": "messages is required"})
            return
        if payload.get("stream"):
            self._json(400, {"error": "stream is not supported"})
            return
        clean = []
        for item in messages:
            if not isinstance(item, dict):
                self._json(400, {"error": "each message must be an object"})
                return
            role = item.get("role")
            content = item.get("content")
            if role not in ("system", "user", "assistant") or not isinstance(content, str):
                self._json(400, {"error": "each message needs a role and string content"})
                return
            clean.append({"role": role, "content": content})
        try:
            temperature = float(payload.get("temperature") if payload.get("temperature") is not None else 0.4)
        except (TypeError, ValueError):
            temperature = 0.4
        try:
            max_tokens = int(payload.get("max_tokens") or 400)
        except (TypeError, ValueError):
            max_tokens = 400
        max_tokens = max(16, min(max_tokens, 1600))
        try:
            with jobs.session("chat", settings, model="main"):
                result = complete(
                    settings,
                    clean,
                    temperature=temperature,
                    num_predict=max_tokens,
                    num_ctx=4096,
                )
        except jobs.Busy:
            self._json(429, {"error": "Another summary is running. Try again shortly."})
            return
        except jobs.Stopped:
            self._json(409, {"error": "Stopped. The summary was not saved."})
            return
        except SummaryError as exc:
            message = str(exc)
            code = 503 if "not responding" in message else 500
            self._json(code, {"error": message[:500]})
            return
        except Exception:
            log.exception("chat failed")
            self._json(500, {"error": "The model call failed."})
            return
        prompt_tokens = result["prompt_tokens"]
        completion_tokens = result["completion_tokens"]
        self._json(
            200,
            {
                "id": "chatcmpl-local",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": settings.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": result["content"]},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            },
        )


def _serve(httpd):
    httpd.serve_forever(poll_interval=0.5)


def _remap(settings):
    from brief import upnp

    last = None
    while True:
        try:
            ok, message = upnp.ensure_mapping(settings.port, settings.lan_ip)
            line = f"{'ok' if ok else 'not mapped'}: {message}"
            if line != last:
                log.info("router %s", line)
                last = line
        except Exception:
            log.exception("port mapping failed")
        time.sleep(1800)


def serve():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    settings = config.ensure()
    (config.CONFIG_DIR / "last-request").write_text(str(time.time()), encoding="utf-8")
    local = ThreadingHTTPServer(("127.0.0.1", settings.local_port), Handler)
    local.local_only = True
    local.settings = settings
    public = ThreadingHTTPServer(("0.0.0.0", settings.port), Handler)
    public.local_only = False
    public.settings = settings
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(config.cert_path(), config.key_path())
    public.socket = context.wrap_socket(public.socket, server_side=True)
    threads = [
        threading.Thread(target=_serve, args=(local,), name="brief-local", daemon=True),
        threading.Thread(target=_serve, args=(public,), name="brief-public", daemon=True),
        threading.Thread(target=_remap, args=(settings,), name="brief-map", daemon=True),
    ]
    extra = None
    try:
        extra = ThreadingHTTPServer(("::1", settings.local_port), Handler)
        extra.local_only = True
        extra.settings = settings
        threads.append(threading.Thread(target=_serve, args=(extra,), name="brief-local6", daemon=True))
    except OSError:
        extra = None
    from brief.queue import poll_loop

    stop = threading.Event()
    threads.append(threading.Thread(target=poll_loop, args=(settings, stop), name="brief-poll", daemon=True))
    for thread in threads:
        thread.start()
    log.info("local page http://127.0.0.1:%s", settings.local_port)
    log.info("public https://%s:%s", settings.lan_ip, settings.port)

    def _stop(signum, _frame):
        stop.set()

    import signal

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    stop.wait()
    local.shutdown()
    public.shutdown()
    if extra:
        extra.shutdown()
