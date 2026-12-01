#!/usr/bin/env python3
"""Call the home computer from another server.

Copy this file together with brief.env and cert.pem. The home computer can
be asleep: this waits for it to wake, then returns the summary on stdout.

  python3 client.py --url "https://example.com/story"
  python3 client.py --file article.txt --length brief
"""

import argparse
import json
import os
import socket
import ssl
import sys
import time
import urllib.parse
from pathlib import Path

import http.client


def load_dotenv():
    path = Path(__file__).with_name("brief.env")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def magic_packet(mac):
    hex_mac = mac.replace(":", "").replace("-", "").strip()
    if len(hex_mac) != 12:
        raise ValueError("BRIEF_MAC must be an Ethernet address")
    raw = bytes.fromhex(hex_mac)
    return b"\xff" * 6 + raw * 16


def send_wol(host, mac, port=9):
    if not mac:
        return
    packet = magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1)
        sock.sendto(packet, (host, port))


def _connection(host, port, context, connect_timeout, read_timeout):
    raw = socket.create_connection((host, port), timeout=connect_timeout)
    raw.settimeout(read_timeout)
    tls = context.wrap_socket(raw, server_hostname=host)
    conn = http.client.HTTPSConnection(host, port, context=context, timeout=read_timeout)
    conn.sock = tls
    return conn


def _request(method, path, body, timeout_connect, read_timeout=300):
    load_dotenv()
    url = os.environ["BRIEF_URL"]
    token = os.environ["BRIEF_TOKEN"]
    ca = os.environ.get("BRIEF_CA", "").strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise SystemExit("BRIEF_URL must start with https://")
    host = parsed.hostname
    port = parsed.port or 443
    if not host:
        raise SystemExit("BRIEF_URL needs a host")
    if ca and Path(ca).is_file():
        context = ssl.create_default_context(cafile=ca)
        # The home certificate names brief and 127.0.0.1. LAN callers use the Ethernet address.
        context.check_hostname = False
    else:
        context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    conn = _connection(host, port, context, timeout_connect, read_timeout)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "brief-client",
        "Connection": "close",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    else:
        data = None
    conn.request(method, path, body=data, headers=headers)
    response = conn.getresponse()
    payload = response.read()
    conn.close()
    return response.status, payload


def summarize(text=None, url=None, title=None, publisher=None, languages=None):
    """Return the article components. Waits through wake-from-sleep.

    Send a url and this computer fetches the page. Send text and it summarizes
    that content. The reply includes title, url, excerpt, and summaries in
    English and Spanish.
    """
    load_dotenv()
    if not text and not url:
        raise ValueError("Provide article text or a url")
    wake_seconds = int(os.environ.get("BRIEF_WAKE_SECONDS", "90"))
    deadline = time.time() + max(wake_seconds, 300)
    wake_deadline = time.time() + wake_seconds
    parsed = urllib.parse.urlparse(os.environ["BRIEF_URL"])
    mac = os.environ.get("BRIEF_MAC", "")
    wol = os.environ.get("BRIEF_WOL", "1") != "0"
    body = {"languages": languages or ["en", "es"]}
    if title:
        body["title"] = title
    if publisher:
        body["publisher"] = publisher
    if text:
        body["content"] = text
    if url:
        body["url"] = url
    def poke():
        if not (wol and mac):
            return
        try:
            send_wol(parsed.hostname, mac, int(os.environ.get("BRIEF_WOL_PORT", "9")))
        except OSError:
            pass

    poke()
    seen_awake = False
    last_error = "the computer did not respond"
    while time.time() < deadline:
        try:
            status, _payload = _request("GET", "/healthz", None, 5)
        except (OSError, socket.timeout, ssl.SSLError) as exc:
            last_error = str(exc)
            seen_awake = False
            if time.time() > wake_deadline:
                break
            poke()
            time.sleep(3)
            continue
        if status == 401:
            raise SystemExit("The token was rejected. Export a new client bundle from the home computer.")
        if status != 200:
            time.sleep(2)
            continue
        seen_awake = True
        try:
            status, payload = _request("POST", "/v1/articles", body, 8)
        except (OSError, socket.timeout, ssl.SSLError) as exc:
            last_error = str(exc)
            if not seen_awake and time.time() > wake_deadline:
                break
            time.sleep(3)
            continue
        try:
            decoded = json.loads(payload.decode("utf-8"))
        except json.JSONDecodeError:
            decoded = {"error": payload.decode("utf-8", "replace")[:300]}
        if status == 200 and decoded.get("summaries"):
            return decoded
        if status in (429, 502, 503, 504):
            last_error = decoded.get("error") or f"HTTP {status}"
            time.sleep(3)
            continue
        raise SystemExit(decoded.get("error") or f"HTTP {status}")
    raise SystemExit(f"Could not reach the home computer: {last_error}")


def read_document(path, task="text", summarize_after=False, mode="stir"):
    """Send a document or an image. Waits through wake-from-sleep.

    Word, OpenDocument, plain text, and a PDF that already has words stay off
    the GPU. Other Office files are converted first. Pictures, scans, and any
    raster image this computer can open start OCR, which unloads the summary
    model first.
    """
    import base64

    load_dotenv()
    file_path = Path(path)
    encoded = base64.b64encode(file_path.read_bytes()).decode("ascii")
    if mode not in {"stir", "force", "slow"}:
        raise ValueError("mode must be stir, force, or slow")
    body = {
        "filename": file_path.name,
        "file": encoded,
        "task": task,
        "summarize": bool(summarize_after),
        "mode": mode,
    }
    wake_seconds = int(os.environ.get("BRIEF_WAKE_SECONDS", "90"))
    deadline = time.time() + max(wake_seconds, 2 * 60 * 60)
    wake_deadline = time.time() + wake_seconds
    parsed = urllib.parse.urlparse(os.environ["BRIEF_URL"])
    mac = os.environ.get("BRIEF_MAC", "")
    wol = os.environ.get("BRIEF_WOL", "1") != "0"

    def poke():
        if not (wol and mac):
            return
        try:
            send_wol(parsed.hostname, mac, int(os.environ.get("BRIEF_WOL_PORT", "9")))
        except OSError:
            pass

    poke()
    last_error = "the computer did not respond"
    while time.time() < deadline:
        try:
            status, _payload = _request("GET", "/healthz", None, 5)
        except (OSError, socket.timeout, ssl.SSLError) as exc:
            last_error = str(exc)
            if time.time() > wake_deadline:
                break
            poke()
            time.sleep(3)
            continue
        if status == 401:
            raise SystemExit("The token was rejected. Export a new client bundle from the home computer.")
        if status != 200:
            time.sleep(2)
            continue
        try:
            status, payload = _request("POST", "/v1/documents", body, 8, read_timeout=2 * 60 * 60)
        except (OSError, socket.timeout, ssl.SSLError) as exc:
            last_error = str(exc)
            time.sleep(3)
            continue
        try:
            decoded = json.loads(payload.decode("utf-8"))
        except json.JSONDecodeError:
            decoded = {"error": payload.decode("utf-8", "replace")[:300]}
        if status == 200 and "text" in decoded:
            return decoded
        if status in (429, 502, 503, 504):
            last_error = decoded.get("error") or f"HTTP {status}"
            time.sleep(3)
            continue
        raise SystemExit(decoded.get("error") or f"HTTP {status}")
    raise SystemExit(f"Could not reach the home computer: {last_error}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Summarize an article on the home computer")
    parser.add_argument("--text", help="Article text")
    parser.add_argument("--file", help="Read the article from a text file")
    parser.add_argument("--url", help="Public http(s) link to the article")
    parser.add_argument("--title", help="Headline, when you already have it")
    parser.add_argument("--publisher", help="Publisher name, when you already have it")
    parser.add_argument("--document", help="Document or image file to read")
    parser.add_argument("--summarize", action="store_true", help="Summarize the document after reading it")
    parser.add_argument("--mode", choices=("stir", "force", "slow"), default="stir", help="stir waits for the current article; force stops it; slow waits until idle")
    args = parser.parse_args(argv)
    if args.document:
        result = read_document(args.document, summarize_after=args.summarize, mode=args.mode)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    text = args.text
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    result = summarize(text=text, url=args.url, title=args.title, publisher=args.publisher)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
