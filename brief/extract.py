"""Turn a pasted article or a public web page into plain text."""

import html
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser


_SKIP = {
    "script",
    "style",
    "noscript",
    "svg",
    "canvas",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "button",
    "iframe",
    "template",
}
_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_BREAK = {
    "p",
    "div",
    "h1",
    "h2",
    "h3",
    "h4",
    "li",
    "br",
    "tr",
    "section",
    "article",
    "blockquote",
    "main",
}
_PARAGRAPH = {"p", "li", "blockquote", "h2", "h3", "h4"}
_CHROME = re.compile(
    r"(?:^|[\s_-])(?:"
    r"nav|menu|footer|header|sidebar|cookie|consent|share|social|related|"
    r"newsletter|breadcrumb|comment|popup|modal|subscribe|login|masthead|"
    r"pagination|toolbar|advert|advertisement|banner|promo|site-header|site-footer"
    r")(?:$|[\s_-])",
    re.IGNORECASE,
)
_BODY = re.compile(
    r"article-body|articlebody|post-content|entry-content|story-body|"
    r"theme-post-content|article__body|article-content|post-body|"
    r"td-post-content|body-content|article-text|story-content|post__content",
    re.IGNORECASE,
)
_LINE_DROP = re.compile(
    r"^(?:skip to (?:the )?content|ir al contenido|subscribe|suscr[ií]bete|"
    r"sign in|log in|iniciar sesi[oó]n|share(?: this)?|compartir|"
    r"related (?:articles|stories)|noticias relacionadas|"
    r"advertisement|cookie settings|accept cookies)$",
    re.IGNORECASE,
)
_APPEARED = re.compile(
    r"\bthe post\b.{0,240}\bappeared first on\b.{0,80}\.?"
    r"|\beste art[ií]culo\b.{0,240}\bapareci[oó] primero en\b.{0,80}\.?",
    re.IGNORECASE,
)
_JSON_LD = re.compile(
    r"<script\b[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)


class _El:
    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = attrs
        self.children = []
        self.parent = None
        self.order = 0

    def blob(self):
        return " ".join(self.attrs.get(key, "") for key in ("class", "id", "role", "itemprop"))


def _chrome(node):
    if node.tag in _SKIP:
        return True
    if node.attrs.get("role", "").lower() in {"navigation", "banner", "contentinfo", "complementary"}:
        return True
    blob = node.blob()
    return bool(_CHROME.search(blob)) and not _BODY.search(blob)


def _candidate(node):
    if node.tag in {"article", "main"}:
        return True
    if node.attrs.get("itemprop", "").lower() == "articlebody":
        return True
    return bool(_BODY.search(node.blob()))


class _DocParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _El("#root", {})
        self.stack = [self.root]
        self._order = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr = {key.lower(): value or "" for key, value in attrs if key}
        node = _El(tag, attr)
        node.parent = self.stack[-1]
        self._order += 1
        node.order = self._order
        self.stack[-1].children.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in _VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if data:
            self.stack[-1].children.append(data)


def _contains(outer, inner):
    node = inner.parent
    while node is not None:
        if node is outer:
            return True
        node = node.parent
    return False


def _walk_elements(node, visit):
    if node.tag in _SKIP:
        return
    visit(node)
    for child in node.children:
        if isinstance(child, _El):
            _walk_elements(child, visit)


def _paragraph_text(node):
    parts = []

    def walk(current):
        if current.tag in _SKIP or (current is not node and _chrome(current)):
            return
        if current.tag in _PARAGRAPH:
            chunk = []

            def take(item):
                if isinstance(item, str):
                    chunk.append(item)
                    return
                if item.tag in _SKIP or _chrome(item):
                    return
                for grandchild in item.children:
                    take(grandchild)

            for child in current.children:
                take(child)
            text = "".join(chunk).strip()
            if text:
                parts.append(text)
            return
        for child in current.children:
            if isinstance(child, _El):
                walk(child)

    walk(node)
    return "\n".join(parts)


def _render(node):
    parts = []

    def walk(current):
        if isinstance(current, str):
            parts.append(current)
            return
        if current is not node and (current.tag in _SKIP or _chrome(current)):
            return
        if current.tag in _BREAK:
            parts.append("\n")
        for child in current.children:
            walk(child)
        if current.tag in _BREAK:
            parts.append("\n")

    walk(node)
    return clean_text("".join(parts))


def _drop_boilerplate(text):
    text = _APPEARED.sub("", text)
    kept = []
    for paragraph in re.split(r"\n\s*\n", text):
        line = re.sub(r"\s+", " ", paragraph).strip()
        if line and not _LINE_DROP.match(line):
            kept.append(line)
    return clean_text("\n\n".join(kept))


def _json_ld_body(raw_html):
    found = []

    def collect(value):
        if isinstance(value, dict):
            body = value.get("articleBody")
            if isinstance(body, str):
                found.append(body)
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    for block in _JSON_LD.findall(raw_html):
        try:
            collect(json.loads(block))
        except json.JSONDecodeError:
            continue
    return max(found, key=len, default="")


def _dom_article(raw_html):
    parser = _DocParser()
    parser.feed(raw_html)
    parser.close()
    candidates = []

    def visit(node):
        if node.tag == "#root" or _chrome(node) or not _candidate(node):
            return
        text = _paragraph_text(node)
        if len(text) >= 400:
            candidates.append((len(text), node.order, node))

    _walk_elements(parser.root, visit)
    if not candidates:
        return _drop_boilerplate(_render(parser.root)), False
    best = max(length for length, _order, _node in candidates)
    rich = [item for item in candidates if item[0] >= best * 0.7]
    inners = [
        item
        for item in rich
        if not any(_contains(item[2], other[2]) for other in rich if other[2] is not item[2])
    ]
    _length, _order, node = max(inners, key=lambda item: (item[0], -item[1]))
    return _drop_boilerplate(_render(node)), True


def html_to_text(raw_html):
    """Article text, with the site menu and the share bar left out."""
    if "<" not in raw_html:
        return clean_text(raw_html)
    embedded = clean_text(_json_ld_body(raw_html))
    rendered, found = _dom_article(raw_html)
    if len(embedded) >= 400 and (len(embedded) >= len(rendered) * 0.8 or not found):
        return _drop_boilerplate(embedded)
    return rendered


def clean_text(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def chunk_text(text, max_chars=8000):
    """Split a long article on paragraph boundaries."""
    text = clean_text(text)
    if len(text) <= max_chars:
        return [text]
    paragraphs = re.split(r"\n\s*\n", text)
    groups = []
    buf = []
    size = 0
    for paragraph in paragraphs:
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) > max_chars:
            if buf:
                groups.append("\n\n".join(buf))
                buf, size = [], 0
            for start in range(0, len(paragraph), max_chars):
                groups.append(paragraph[start : start + max_chars])
            continue
        if size + len(paragraph) + 2 > max_chars and buf:
            groups.append("\n\n".join(buf))
            buf = [paragraph]
            size = len(paragraph)
        else:
            buf.append(paragraph)
            size += len(paragraph) + 2
    if buf:
        groups.append("\n\n".join(buf))
    return groups or [text[:max_chars]]


def is_blocked_ip(value):
    addr = ipaddress.ip_address(value)
    return any(
        (
            addr.is_private,
            addr.is_loopback,
            addr.is_link_local,
            addr.is_multicast,
            addr.is_reserved,
            addr.is_unspecified,
        )
    )


def assert_public_http_url(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only http and https links are allowed")
    if parsed.username or parsed.password:
        raise ValueError("Links with a username or password are not allowed")
    host = parsed.hostname
    if not host:
        raise ValueError("That link has no host")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ValueError("Could not look up that link") from exc
    seen = False
    for info in infos:
        seen = True
        ip = info[4][0]
        if is_blocked_ip(ip):
            raise ValueError("That link points at a private network address")
    if not seen:
        raise ValueError("Could not look up that link")
    return url


class _PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        assert_public_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _attr(tag, name):
    match = re.search(rf'{name}\s*=\s*["\']([^"\']*)["\']', tag, re.I)
    return html.unescape(match.group(1)).strip() if match else ""


def _metas(raw_html):
    found = {}
    for tag in re.findall(r"<meta\b[^>]*>", raw_html, re.I):
        key = _attr(tag, "property") or _attr(tag, "name") or _attr(tag, "itemprop")
        value = _attr(tag, "content")
        if key and value and key.lower() not in found:
            found[key.lower()] = value
    return found


def parse_document(raw_html, url=""):
    """Pull the fields Pilo News stores for a story."""
    metas = _metas(raw_html)
    title_tag = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.I | re.S)
    title = metas.get("og:title") or metas.get("twitter:title") or ""
    if not title and title_tag:
        title = html.unescape(re.sub(r"\s+", " ", title_tag.group(1))).strip()
    canonical = re.search(
        r'<link\b[^>]*rel=["\']canonical["\'][^>]*>',
        raw_html,
        re.I,
    )
    canonical_url = _attr(canonical.group(0), "href") if canonical else ""
    if not canonical_url:
        canonical_url = metas.get("og:url") or url
    lang = ""
    html_tag = re.search(r"<html\b[^>]*>", raw_html, re.I)
    if html_tag:
        lang = _attr(html_tag.group(0), "lang").split("-")[0].lower()
    looks_html = "<html" in raw_html[:2000].lower() or "<p" in raw_html[:4000].lower()
    text = html_to_text(raw_html) if looks_html else clean_text(raw_html)
    if not title:
        title = text.split("\n", 1)[0][:180].strip()
    excerpt = re.sub(r"\s+", " ", text).strip()[:280]
    return {
        "title": title[:300],
        "url": canonical_url or url,
        "publisher": metas.get("og:site_name") or metas.get("author") or "",
        "published_at": metas.get("article:published_time") or metas.get("date") or None,
        "language": lang if lang in {"en", "es"} else "",
        "text": text,
        "excerpt": excerpt,
    }


def fetch_document(url):
    assert_public_http_url(url)
    opener = urllib.request.build_opener(_PublicRedirects)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "BriefSummarizer/1.0",
            "Accept": "text/html, text/plain;q=0.9",
        },
    )
    try:
        with opener.open(request, timeout=20) as response:
            final_url = response.geturl()
            content_type = response.headers.get("Content-Type", "")
            raw = response.read(2_000_000)
    except urllib.error.HTTPError as exc:
        raise ValueError(f"The page returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"Could not download the page: {exc.reason}") from exc
    if "pdf" in content_type.lower() or raw[:4] == b"%PDF":
        raise ValueError("PDF files are not supported. Paste the article text instead.")
    charset = "utf-8"
    match = re.search(r"charset=([\w.-]+)", content_type, re.I)
    if match:
        charset = match.group(1)
    document = parse_document(raw.decode(charset, "replace"), final_url or url)
    if len(document["text"]) < 400:
        raise ValueError(
            "Could not find enough article text at that link. Paste the article instead."
        )
    return document


def fetch_article(url):
    assert_public_http_url(url)
    opener = urllib.request.build_opener(_PublicRedirects)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "BriefSummarizer/1.0",
            "Accept": "text/html, text/plain;q=0.9",
        },
    )
    try:
        with opener.open(request, timeout=20) as response:
            content_type = response.headers.get("Content-Type", "")
            raw = response.read(2_000_000)
    except urllib.error.HTTPError as exc:
        raise ValueError(f"The page returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"Could not download the page: {exc.reason}") from exc
    if "pdf" in content_type.lower() or raw[:4] == b"%PDF":
        raise ValueError("PDF files are not supported. Paste the article text instead.")
    charset = "utf-8"
    match = re.search(r"charset=([\w.-]+)", content_type, re.I)
    if match:
        charset = match.group(1)
    html = raw.decode(charset, "replace")
    if "html" in content_type.lower() or "<html" in html[:2000].lower() or "<p" in html[:4000].lower():
        text = html_to_text(html)
    else:
        text = clean_text(html)
    if len(text) < 400:
        raise ValueError(
            "Could not find enough article text at that link. Paste the article instead."
        )
    return text
