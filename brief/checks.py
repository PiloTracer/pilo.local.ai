"""Orchestrator checks. They stub the GPU and talk only to a localhost fixture."""

import os
import tempfile
from pathlib import Path

from brief import activity, config, idle
from brief.fixture import PartnerStore, serve_partner
from brief.queue import (
    EndpointError,
    add_endpoint,
    choose_batch,
    load_config,
    on_resume,
    poll_once,
)


SUMMARY = (
    "The harbor ferry added one evening sailing after ridership rose. "
    "The notice gives the new departure time and the dock it uses."
)


class _Settings:
    model = "qwen3.5-9b"
    ocr_model = "glm-ocr"
    vllm_url = "http://127.0.0.1:8002/v1"
    ocr_url = "http://127.0.0.1:8001/v1"
    idle_minutes = 15
    port = 9
    lan_ip = "127.0.0.1"


def _reset_poll():
    activity.set_poll(
        sleep_armed=False,
        empty_polls=0,
        empty_target=3,
        last_poll=None,
        last_error=None,
        outbox=0,
        paused=False,
        forced=[],
        forcing=None,
    )


def _summarize(_settings, document, language):
    text = document.get("text") or ""
    if "1200" not in text and "stored paragraph" not in text:
        raise AssertionError("summary ran without the article text")
    assert language in {"en", "es"}
    return SUMMARY, "ok"


def _run_rewritten_title(root):
    from brief.queue import poll_once

    store = PartnerStore()
    store.add(
        id="art-title",
        content="The harbor ferry carried 1200 people on the stored paragraph about the new sailing.",
        language="en",
        title="Harbor ferry adds a sailing",
    )
    httpd, base = serve_partner(store)
    try:
        add_endpoint("herald", base, store.key, root=root)

        def transport(method, url, token, payload):
            from brief.queue import partner_request

            return partner_request(method, url, token, payload, timeout=5)

        def summarize_fn(_settings, document, language):
            return SUMMARY, "ok", "Morning crossing carries 1200 people", "ok"

        poll_once(
            _Settings(),
            {"state": "idle"},
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=lambda *_args: None,
            stop_models=lambda: None,
        )
        saved = store.articles["art-title"]
        assert saved["title"] == "Morning crossing carries 1200 people", saved["title"]
        assert saved["summary"] == SUMMARY
        assert store.patches[-1]["body"]["title"] == saved["title"]
    finally:
        httpd.shutdown()

    store = PartnerStore()
    store.add(
        id="art-same",
        content="The harbor ferry carried 1200 people on the stored paragraph about the new sailing.",
        language="en",
        title="Harbor ferry adds a sailing",
    )
    httpd, base = serve_partner(store)
    try:
        add_endpoint("herald", base, store.key, root=root)

        def transport(method, url, token, payload):
            from brief.queue import partner_request

            return partner_request(method, url, token, payload, timeout=5)

        def summarize_fn(_settings, document, language):
            return SUMMARY, "ok", "Harbor ferry adds a sailing", "unchanged-title"

        poll_once(
            _Settings(),
            {"state": "idle"},
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=lambda *_args: None,
            stop_models=lambda: None,
        )
        saved = store.articles["art-same"]
        assert saved["title"] == "Harbor ferry adds a sailing"
        assert not saved.get("summary")
    finally:
        httpd.shutdown()


def _run_local_retries(root):
    """The queue runs the article once. A failed title does not run the summary again."""
    from brief.queue import poll_once

    text = "The harbor ferry carried 1200 people on the stored paragraph about the new sailing."
    store = PartnerStore()
    store.add(id="art-once", content=text, language="en", title="Harbor ferry adds a sailing")
    httpd, base = serve_partner(store)
    calls = []
    try:
        add_endpoint("herald", base, store.key, root=root)

        def transport(method, url, token, payload):
            from brief.queue import partner_request

            return partner_request(method, url, token, payload, timeout=5)

        def summarize_fn(_settings, document, language):
            calls.append(document.get("text") or "")
            return SUMMARY, "ok", "Harbor ferry adds a sailing", "unchanged-title"

        _reset_poll()
        poll_once(
            _Settings(),
            {"state": "idle"},
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=lambda *_args: None,
            stop_models=lambda: None,
        )
        assert calls == [text], calls
        assert store.posts == []
        assert not store.articles["art-once"].get("summary")
    finally:
        httpd.shutdown()


def _run_source_fetch(root):
    store = PartnerStore()
    store.add(
        id="art-new",
        language="en",
        url="https://publisher.example/new",
        title="Harbor ferry adds a sailing",
    )
    httpd, base = serve_partner(store)
    try:
        add_endpoint("herald", base, store.key, root=root)
        seen = []

        def transport(method, url, token, payload):
            from brief.queue import partner_request

            return partner_request(method, url, token, payload, timeout=5)

        def summarize_fn(_settings, document, language):
            seen.append(document.get("text") or "")
            return _summarize(_settings, document, language)

        delay = poll_once(
            _Settings(),
            {"state": "idle"},
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=lambda _settings, _kind: None,
            stop_models=lambda: None,
        )
        assert delay == 5, delay
        assert seen and "1200" in seen[0]
        assert "publisher.example" not in seen[0]
        saved = store.articles["art-new"]
        assert saved["summary"] == SUMMARY
        assert saved["source_text_status"] == "ok"
        assert saved["processing"] == "summarized"
    finally:
        httpd.shutdown()


def _run_force(root):
    from datetime import datetime, timedelta, timezone

    from brief.queue import ask_force, poll_once

    store = PartnerStore()
    published = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    store.add(
        id="art-old",
        language="en",
        url="https://publisher.example/old",
        title="An old ferry story",
        published_at=published,
    )
    httpd, base = serve_partner(store)
    try:
        add_endpoint("herald", base, store.key, root=root)
        seen = []

        def transport(method, url, token, payload):
            from brief.queue import partner_request

            return partner_request(method, url, token, payload, timeout=5)

        def summarize_fn(_settings, document, language):
            seen.append(document.get("text") or "")
            return _summarize(_settings, document, language)

        kwargs = dict(
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=lambda _settings, _kind: None,
            stop_models=lambda: None,
        )
        poll_once(_Settings(), {"state": "idle"}, **kwargs)
        assert seen == []
        assert store.articles["art-old"].get("summary") in (None, "")
        ask_force("art-old", root=root)
        assert activity.poll_state()["forced"] == ["art-old"]
        delay = poll_once(_Settings(), {"state": "idle"}, **kwargs)
        assert activity.poll_state()["forcing"] is None
        assert activity.poll_state()["forced"] == []
        assert delay == 5, delay
        assert seen and "1200" in seen[0]
        assert store.articles["art-old"]["summary"] == SUMMARY
    finally:
        httpd.shutdown()


def _run_pause(root):
    from brief.queue import poll_once, queue_paused, set_queue_paused

    called = []
    set_queue_paused(True, root=root)
    assert queue_paused(root)
    delay = poll_once(
        _Settings(),
        {"state": "idle"},
        root=root,
        persist=lambda _settings: None,
        transport=lambda *_args: called.append("fetch"),
        ensure=lambda *_args: None,
        stop_models=lambda: called.append("stop"),
    )
    assert delay == 5, delay
    assert called == ["stop"]
    assert activity.poll_state()["paused"] is True
    set_queue_paused(False, root=root)
    assert not queue_paused(root)
    assert activity.poll_state()["paused"] is False


def _run_partner(root):
    store = PartnerStore()
    store.add(
        id="art-parsed",
        content="The harbor ferry carried 1200 people on the stored paragraph about the new sailing.",
        language="en",
    )
    store.add(
        id="art-scan",
        summary="A summary is already stored for this scan.",
        summary_language="en",
        language="en",
        url="https://publisher.example/scan",
    )
    httpd, base = serve_partner(store)
    try:
        add_endpoint("herald", base, store.key, root=root)
        add_endpoint("down", "https://down.example", "sn_live_down", root=root)
        started = []

        def transport(method, url, token, payload):
            from brief.queue import partner_request

            if "down.example" in url:
                return {"status": 0, "data": None, "retry_after": None, "error": "timed out"}
            return partner_request(method, url, token, payload, timeout=5)

        def ensure(_settings, kind):
            started.append(kind)

        settings = _Settings()
        phase = {"state": "idle"}
        delay = poll_once(
            settings,
            phase,
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            summarize_fn=_summarize,
            ensure=ensure,
            stop_models=lambda: None,
        )
        assert delay == 5, delay
        assert started == ["main"]
        parsed = store.articles["art-parsed"]
        assert parsed["summary"] == SUMMARY
        assert parsed["processing"] == "ready"
        assert parsed["summary_source"] == "partner"
        assert store.articles["art-scan"]["processing"] == "summarized"
        assert activity.poll_state()["empty_polls"] == 0
        assert activity.poll_state()["sleep_armed"] is False
    finally:
        httpd.shutdown()


def _run_outbox(root):
    store = PartnerStore()
    store.fail_patches = 1
    store.add(
        id="art-hold",
        content="The stored paragraph says the ferry carried 1200 people on Friday.",
    )
    httpd, base = serve_partner(store)
    calls = []
    try:
        add_endpoint("herald", base, store.key, root=root)

        def transport(method, url, token, payload):
            from brief.queue import partner_request

            return partner_request(method, url, token, payload, timeout=5)

        def summarize_fn(settings, document, language):
            calls.append(document.get("text"))
            return _summarize(settings, document, language)

        kwargs = dict(
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=lambda *_args: None,
            stop_models=lambda: None,
        )
        poll_once(_Settings(), {"state": "idle"}, **kwargs)
        assert len(calls) == 1
        assert store.articles["art-hold"]["summary"] is None
        assert list(Path(root).glob("outbox/*/*.json"))
        poll_once(_Settings(), {"state": "idle"}, **kwargs)
        assert len(calls) == 1
        assert store.articles["art-hold"]["summary"] == SUMMARY
        assert not list(Path(root).glob("outbox/*/*.json"))
    finally:
        httpd.shutdown()


def _run_empty(root):
    stopped = []
    add_endpoint("herald", "https://heraldfox.com", "sn_live_test", root=root)

    def transport(method, url, token, payload):
        assert method == "GET"
        assert token == "sn_live_test"
        return {"status": 200, "data": {"data": [], "meta": {}}, "retry_after": None, "error": None}

    for expected in (1, 2, 3):
        poll_once(
            _Settings(),
            {"state": "idle"},
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            ensure=lambda *_args: None,
            stop_models=lambda: stopped.append("stop"),
        )
        assert activity.poll_state()["empty_polls"] == expected
    assert activity.poll_state()["sleep_armed"] is True
    assert stopped
    on_resume(_Settings(), root, persist=lambda _settings: None)
    assert activity.poll_state()["empty_polls"] == 0
    assert activity.poll_state()["sleep_armed"] is False


def _run_guards(root):
    called = []

    def transport(*_args):
        called.append("fetch")
        return {"status": 200, "data": {"data": []}, "retry_after": None, "error": None}

    delay = poll_once(
        _Settings(),
        {"state": "working"},
        root=root,
        persist=lambda _settings: None,
        transport=transport,
    )
    assert delay == 2
    assert called == []
    try:
        add_endpoint("bad", "http://192.168.100.5", "token", root=root)
    except EndpointError:
        pass
    else:
        raise AssertionError("private endpoint URL was accepted")
    phase = {"state": "idle", "sleep_armed": True, "label": "Idle."}
    original = idle.blockers
    try:
        idle.blockers = lambda _settings, _phase: ["keyboard or mouse used 1s ago"]
        blocked = idle.annotate(_Settings(), phase, age=0)
        assert blocked["sleep_ok"] is False
        idle.blockers = lambda _settings, _phase: []
        clear = idle.annotate(_Settings(), phase, age=0)
        assert clear["sleep_ok"] is True
        stale = idle.annotate(_Settings(), phase, age=121)
        assert stale["sleep_ok"] is False
        idle_state = idle.annotate(_Settings(), {"state": "idle", "sleep_armed": False, "label": "Idle."}, age=0)
        assert idle_state["sleep_ok"] is False
    finally:
        idle.blockers = original


def _run_summary_age():
    from datetime import datetime, timezone
    from urllib.parse import parse_qs, urlparse

    from brief.queue import _collect, strike

    now = 1_800_000_000

    def iso(age):
        return datetime.fromtimestamp(now - age, timezone.utc).isoformat()

    young = {"id": "young", "published_at": iso(3600), "language": "en"}
    recent = {"id": "recent", "published_at": iso(2 * 86400), "language": "en"}
    old = {"id": "old", "published_at": iso(4 * 86400), "language": "en"}
    untried = {"id": "untried", "published_at": iso(4 * 86400), "language": "en"}
    cooldown = {}
    strike(cooldown, "old", now - 1000, summary=True)
    strike(cooldown, "young", now - 1000, summary=True)
    endpoint = {"name": "herald", "base_url": "https://heraldfox.com", "token": "t", "status": "published"}
    task, items = choose_batch(
        [
            {
                "endpoint": endpoint,
                "parsed": [],
                "new": [old, young, untried, recent],
                "summarized": [
                    {"id": "old-text", "published_at": iso(4 * 86400)},
                    {"id": "fresh-text", "published_at": iso(86400)},
                ],
                "error": None,
            }
        ],
        cooldown,
        now,
        8,
    )
    assert task == "summarize"
    assert [item[1]["id"] for item in items] == ["young"]
    cooled = dict(cooldown)
    strike(cooled, "young", now, summary=True)
    task, items = choose_batch(
        [
            {
                "endpoint": endpoint,
                "parsed": [],
                "new": [old, young, untried, recent],
                "summarized": [
                    {"id": "old-text", "published_at": iso(4 * 86400)},
                    {"id": "fresh-text", "published_at": iso(86400)},
                ],
                "error": None,
            }
        ],
        cooled,
        now,
        8,
    )
    assert [item[1]["id"] for item in items] == ["recent"]
    task, items = choose_batch(
        [
            {
                "endpoint": endpoint,
                "parsed": [],
                "new": [],
                "summarized": [
                    {"id": "old-text", "published_at": iso(4 * 86400)},
                    {"id": "fresh-text", "published_at": iso(86400)},
                ],
                "error": None,
            }
        ],
        {},
        now,
        8,
    )
    assert task is None
    assert items == []
    pages = {
        None: {"data": [old], "meta": {"next_cursor": "page-2"}},
        "page-2": {"data": [young], "meta": {"next_cursor": None}},
    }

    def transport(_method, url, _token, _payload):
        cursor = parse_qs(urlparse(url).query).get("cursor", [None])[0]
        return {"status": 200, "data": pages[cursor], "retry_after": None, "error": None}

    groups, problem = _collect([endpoint], transport, 8, cooldown, now)
    assert problem is None
    assert [row["id"] for row in groups[0]["parsed"]] == ["young"]
    assert "old" not in [row["id"] for row in groups[0]["new"]]
    third = strike(cooldown, "young", now, summary=True)
    third = strike(cooldown, "young", now, summary=True)
    assert third["until"] - now == 120
    download = strike({}, "blocked", now)
    download = strike({"blocked": download}, "blocked", now)
    download = strike({"blocked": download}, "blocked", now)
    assert download["until"] - now == 3600


def _run_batch_order():
    endpoint = {"name": "herald", "base_url": "https://heraldfox.com", "token": "t", "status": "published"}
    groups = [
        {
            "endpoint": endpoint,
            "parsed": [{"id": "parsed-1", "language": "en"}],
            "new": [{"id": "new-1", "language": "en"}],
            "summarized": [{"id": "sum-1", "language": "en"}],
            "error": None,
        }
    ]
    task, items = choose_batch(groups, {}, 0, 8)
    assert task == "summarize"
    assert [item[1]["id"] for item in items] == ["parsed-1"]
    task, items = choose_batch(
        [
            {
                "endpoint": endpoint,
                "parsed": [],
                "new": [],
                "summarized": [{"id": "sum-1"}],
                "error": None,
            }
        ],
        {},
        0,
        8,
    )
    assert task is None
    assert items == []


def _run_desk_round():
    from datetime import datetime, timezone
    from urllib.parse import parse_qs, urlparse

    from brief.queue import _collect_desks, _temporary_source_error

    endpoint = {"name": "herald", "base_url": "https://heraldfox.com", "token": "t", "status": "published"}
    legal = {"id": "l1", "industry": "legal", "language": "en", "source_text_status": "ok"}
    legal_next = {"id": "l2", "industry": "legal", "language": "en", "source_text_status": "ok"}
    digital = {"id": "d1", "industry": "digital-technology", "language": "en", "source_text_status": None}
    groups = [
        {
            "endpoint": endpoint,
            "ready": [legal, legal_next],
            "parsed": [],
            "new": [digital],
            "again": [],
            "error": None,
        }
    ]
    task, items = choose_batch(groups, {}, 0, 8)
    assert task == "summarize"
    assert [item[1]["id"] for item in items] == ["l1", "d1"]
    assert [item[2] for item in items] == ["ready", "fetch"]
    task, items = choose_batch(groups, {}, 0, 8, start_after="legal")
    assert [item[1]["id"] for item in items] == ["d1", "l1"]
    paced = {
        "id": "paced",
        "industry": "digital-technology",
        "language": "en",
        "source_text_status": "failed",
        "source_text_error": "host is being paced (rate_limited); next try in 3200s",
    }
    assert _temporary_source_error(paced)
    assert not _temporary_source_error(
        {"source_text_error": "host is being paced (rate_limited); next try in 700000s"}
    )
    assert not _temporary_source_error({"source_text_error": "publisher login wall"})
    task, items = choose_batch(
        [{"endpoint": endpoint, "ready": [], "parsed": [], "new": [], "again": [paced], "error": None}],
        {},
        0,
        8,
    )
    assert task == "fetch"
    assert items[0][2] == "again"
    now = 1_800_000_000
    young = datetime.fromtimestamp(now - 3600, timezone.utc).isoformat()
    catalog = {
        ("legal", "parsed"): [],
        ("legal", "ok"): [
            {
                "id": "legal-ok",
                "industry": "legal",
                "language": "en",
                "published_at": young,
                "source_text_status": "ok",
            }
        ],
        ("digital-technology", "parsed"): [],
        ("digital-technology", "ok"): [],
        ("digital-technology", "none"): [],
        ("digital-technology", "failed"): [
            {
                "id": "digital-paced",
                "industry": "digital-technology",
                "language": "en",
                "published_at": young,
                "source_text_status": "failed",
                "source_text_error": "host is being paced (rate_limited); next try in 40s",
            }
        ],
    }

    def transport(_method, url, _token, _payload):
        query = parse_qs(urlparse(url).query)
        industry = (query.get("industry") or [""])[0]
        source = (query.get("source_text") or [None])[0]
        processing = (query.get("processing") or [""])[0]
        rows = catalog.get((industry, source or processing), [])
        assert query.get("published_from"), url
        return {"status": 200, "data": {"data": rows, "meta": {}}, "retry_after": None, "error": None}

    groups, problem = _collect_desks(
        [endpoint],
        ["legal", "digital-technology"],
        transport,
        8,
        {},
        now,
    )
    assert problem is None
    task, items = choose_batch(groups, {}, now, 8)
    assert [item[1]["id"] for item in items] == ["legal-ok"]
    assert [item[2] for item in items] == ["ready"]
    from brief.queue import _next_desk_article

    asked = []
    pauses = []

    def step_transport(_method, url, _token, _payload):
        query = parse_qs(urlparse(url).query)
        industry = (query.get("industry") or [""])[0]
        source = (query.get("source_text") or [None])[0]
        asked.append((industry, source or (query.get("processing") or [""])[0]))
        if industry == "digital-technology" and source == "ok":
            rows = [
                {
                    "id": "digital-ok",
                    "industry": "digital-technology",
                    "language": "en",
                    "published_at": young,
                    "source_text_status": "ok",
                }
            ]
        else:
            rows = []
        return {"status": 200, "data": {"data": rows, "meta": {}}, "retry_after": None, "error": None}

    item, problem = _next_desk_article(
        endpoint,
        ["legal", "digital-technology"],
        step_transport,
        {},
        now,
        3 * 86400,
        None,
        pauses.append,
    )
    assert problem is None
    assert item[1]["id"] == "digital-ok"
    assert item[2] == "ready"
    assert pauses == [5]
    assert ("legal", "parsed") in asked
    assert ("digital-technology", "ok") in asked


def _run_title_support():
    from brief.article import title_retry

    text = title_retry(
        "title-shape",
        "en",
        "The plant opens. Work starts next year.",
        "Texas PUC approves a gas plant",
        "El Paso Electric will build a gas plant for Meta and Meta will pay the cost.",
    )
    assert "Use this excerpt as support" in text
    assert "Meta will pay the cost" in text
    assert "One line only." in text
    bare = title_retry("title-shape", "en", "Two lines.", "Original", "")
    assert "excerpt" not in bare.casefold()


def _run_partial_fields():
    from brief.article import check_excerpt
    from brief.queue import _partial_body

    ok, reason = check_excerpt(
        "AWS cut the time it takes to build a data center to 12 months.",
        "AWS reduces data center development timeline to 12 months",
        "The company says new sites can be ready in 12 months.",
    )
    assert ok, reason
    ok, reason = check_excerpt(
        "The company says new sites can be ready in 12 months.",
        "AWS reduces data center development timeline to 12 months",
        "The company says new sites can be ready in 12 months.",
    )
    assert reason == "unchanged-excerpt"
    ok, reason = check_excerpt(
        "AWS will open 400 sites next year.",
        "AWS reduces data center development timeline to 12 months",
        "The company says new sites can be ready in 12 months.",
    )
    assert reason == "invented-number"
    from brief.queue import _saved_detail, _write_body

    body = _partial_body(
        {"revision": 3},
        "A shorter path to a new data center",
        "AWS says a new site can be ready in 12 months.",
    )
    assert body["title"] == "A shorter path to a new data center"
    assert "excerpt" in body and "summary" not in body
    assert body["expected_revision"] == 3
    title_only = _write_body(
        {"revision": 4},
        "en",
        "Kentucky gas plant estimate rises 19 percent",
        None,
        None,
    )
    assert title_only == {
        "title": "Kentucky gas plant estimate rises 19 percent",
        "expected_revision": 4,
    }
    full = _write_body(
        {"revision": 4},
        "en",
        "Kentucky gas plant estimate rises 19 percent",
        "LG&E raised the estimate.",
        "The new figure is 19 percent.",
    )
    assert full["summary"] == "LG&E raised the estimate."
    assert full["excerpt"] == "The new figure is 19 percent."
    note = _saved_detail(title_only, "rhythm", "excerpt-shape")
    assert note.startswith("Partial. Title saved.")
    assert "Excerpt left empty: excerpt-shape." in note
    assert "Summary left empty: rhythm." in note


def _run_retry(root):
    from brief.queue import ask_retry, prepare_retry

    root.mkdir()
    cooldown = root / "cooldown.json"
    cooldown.write_text('{"art-1": {"attempts": 1, "until": 9999999999}}\n', encoding="utf-8")
    activity.set_poll(last_error="The model server is not responding", empty_polls=4, sleep_armed=True)
    seen = []
    ask_retry(root)
    assert (root / "retry-at").exists()
    prepare_retry(_Settings(), root, persist=lambda _settings: seen.append(activity.poll_state()), reset=lambda: seen.append("reset"))
    assert seen[0] == "reset"
    assert not cooldown.exists()
    assert activity.poll_state()["last_error"] is None
    assert activity.poll_state()["empty_polls"] == 0
    assert activity.poll_state()["sleep_armed"] is False


def _run_standing(root):
    from brief.standing import add_result, headline, model_line, recent_results

    add_result(ok=False, title="Summary model", task="summarize", detail="Free memory is too low.", root=root)
    add_result(ok=False, title="Summary model", task="summarize", detail="Free memory is too low.", root=root)
    found = recent_results(root)
    assert len(found) == 1
    assert found[0]["ok"] is False
    add_result(ok=True, title="Harbor ferry", task="new", detail="The ferry added a sailing.", article_id="art-1", root=root)
    found = recent_results(root)
    assert found[0]["title"] == "Harbor ferry"
    assert "Saved" not in found[0]["detail"]
    title = "La perovskita solar encuentra una vía para superar uno de sus grandes obstáculos comerciales: la degradación por la luz"
    fields = {
        "channel": "digital-technology",
        "language": "es",
        "publisher": "Example News",
        "published_at": "2026-11-29T04:40:00+00:00",
        "root": root,
    }
    add_result(ok=False, title=title, task="new", detail="summary failed the checker: opener-length", article_id="perov", **fields)
    add_result(ok=True, title="Other story", task="new", detail="Saved.", article_id="other", root=root)
    add_result(ok=False, title=title, task="new", detail="summary failed the checker: opener-length", article_id="perov", **fields)
    found = recent_results(root)
    assert [item.get("id") for item in found].count("perov") == 1
    assert found[0]["id"] == "perov"
    assert found[0]["channel"] == "digital-technology"
    assert found[0]["language"] == "es"
    assert found[0]["publisher"] == "Example News"
    for number in range(105):
        add_result(
            ok=True,
            title=f"Story {number}",
            task="new",
            detail="Saved.",
            article_id=f"keep-{number}",
            root=root,
        )
    kept = recent_results(root)
    assert len(kept) == 100
    assert kept[0]["id"] == "keep-104"
    assert kept[-1]["id"] == "keep-5"
    text = headline({"state": "working", "step": "summarizing", "article_title": "Harbor ferry", "phase_seconds": 12})
    assert "Harbor ferry" in text and "12s" in text
    assert "working" not in text.lower() or "Working on" in text
    failed = headline({"state": "idle", "last_error": "Free memory is too low."})
    assert failed == "Free memory is too low."
    covered = headline(
        {
            "state": "preparing",
            "models": {"main": "starting"},
            "results": [{"ok": False, "detail": "Free memory is too low."}],
        }
    )
    assert covered == "Free memory is too low."
    assert "failed" in model_line({"models": {"main": "failed", "ocr": "stopped"}})


def _run_paced(root):
    from brief.standing import recent_results

    posts = []
    article = {
        "id": "art-pace",
        "language": "en",
        "title": "Paced story",
        "source_text_status": None,
        "revision": 1,
    }

    def transport(method, url, token, payload):
        if method == "POST":
            posts.append(url)
            assert "defer=true" in url
            assert "refresh=true" not in url
            return {
                "status": 202,
                "retry_after": 50,
                "data": {"data": {"source_text_status": "pending", "source_text_error": "host is being paced"}},
                "error": None,
            }
        if method == "GET" and "source_text=none" in url:
            return {"status": 200, "data": {"data": [article], "meta": {}}, "retry_after": None, "error": None}
        return {"status": 200, "data": {"data": [], "meta": {}}, "retry_after": None, "error": None}

    add_endpoint("herald", "https://heraldfox.com", "sn_live_test", root=root)
    def partial_fn(_settings, *, title_og, excerpt_og, language):
        return "A different paced headline", "ok", "The paced story now has its own excerpt.", "ok"

    kwargs = dict(
        root=root,
        persist=lambda _settings: None,
        transport=transport,
        summarize_fn=_summarize,
        partial_fn=partial_fn,
        ensure=lambda *_args: None,
        stop_models=lambda: None,
    )
    poll_once(_Settings(), {"state": "idle"}, **kwargs)
    assert len(posts) == 1, posts
    poll_once(_Settings(), {"state": "idle"}, **kwargs)
    assert len(posts) == 1, posts
    found = recent_results(root)
    assert len(found) == 1
    assert found[0]["id"] == "art-pace"
    assert found[0]["task"] == "partial"
    assert found[0]["detail"].startswith("Partial.")


def _run_reconcile(root):
    from brief.queue import reconcile_results
    from brief.standing import add_result, recent_results

    add_result(
        ok=False,
        title="Paced story",
        task="fetch",
        detail="Herald Fox could not fetch the article",
        article_id="art-pace",
        root=root,
    )
    add_result(
        ok=False,
        title="Refused story",
        task="fetch",
        detail="Herald Fox could not fetch the article",
        article_id="art-no",
        channel="energy",
        language="en",
        root=root,
    )

    def transport(method, url, token, payload):
        if "art-pace" in url:
            body = {"id": "art-pace", "title": "Paced story", "source_text_status": "pending"}
        elif "art-no" in url:
            body = {
                "id": "art-no",
                "title": "Refused story",
                "industry": "energy",
                "language": "en",
                "source_text_status": "blocked",
                "source_text_error": "publisher refused access (http 403)",
            }
        else:
            return {"status": 404, "data": {}, "retry_after": None, "error": "missing"}
        return {"status": 200, "data": {"data": body}, "retry_after": None, "error": None}

    reconcile_results(root, [{"name": "herald", "base_url": "https://heraldfox.com", "token": "t"}], transport)
    found = {item["id"]: item for item in recent_results(root)}
    assert "art-pace" not in found
    assert "403" in found["art-no"]["detail"]
    assert found["art-no"]["retry"] is False


def _run_missing_page():
    from brief.queue import _load_source

    endpoint = {"name": "herald", "base_url": "https://heraldfox.com", "token": "t"}

    def waiting(method, url, token, payload):
        if method == "POST":
            return {"status": 404, "data": {}, "retry_after": None, "error": "Not Found"}
        return {
            "status": 200,
            "data": {"data": {"id": "art-404", "title": "Still here", "source_text_status": "pending"}},
            "retry_after": None,
            "error": None,
        }

    loaded = _load_source(endpoint, {"id": "art-404", "title": "Still here"}, waiting, "now")
    assert loaded.get("_rewrite") is True, loaded

    def gone(method, url, token, payload):
        return {"status": 404, "data": {}, "retry_after": None, "error": "Not Found"}

    try:
        _load_source(endpoint, {"id": "art-gone", "title": "Gone"}, gone, "now")
    except ValueError as exc:
        assert "no article" in str(exc).casefold(), exc
    else:
        raise AssertionError("a missing article should fail")

    def stored(method, url, token, payload):
        if method == "POST":
            return {"status": 404, "data": {}, "retry_after": None, "error": "Not Found"}
        text = "The harbor ferry carried 1200 people across the bay this morning and added a sailing."
        return {
            "status": 200,
            "data": {"data": {"id": "art-ready", "title": "Ferry", "source_text": text, "source_text_status": "ok"}},
            "retry_after": None,
            "error": None,
        }

    loaded = _load_source(endpoint, {"id": "art-ready", "title": "Ferry"}, stored, "now")
    assert "1200" in (loaded.get("source_text") or ""), loaded


def _run_expired_refusal():
    from brief.queue import _load_source

    endpoint = {"name": "herald", "base_url": "https://heraldfox.com", "token": "t"}
    posts = []

    def transport(method, url, token, payload):
        if method == "POST":
            posts.append(url)
            return {"status": 500, "data": {}, "retry_after": None, "error": "should not post"}
        return {
            "status": 200,
            "data": {
                "data": {
                    "id": "art-wall",
                    "title": "Walled",
                    "source_text_status": "expired",
                    "source_text_error": "publisher login wall",
                }
            },
            "retry_after": None,
            "error": None,
        }

    loaded = _load_source(
        endpoint,
        {"id": "art-wall", "source_text_status": "expired"},
        transport,
        "auto",
    )
    assert loaded.get("_terminal") == "failed"
    assert posts == []


def _run_text_preference():
    endpoint = {"name": "herald", "base_url": "https://heraldfox.com", "token": "t", "status": "published"}
    groups = [
        {
            "endpoint": endpoint,
            "ready": [{"id": "has-text", "source_text_status": "ok", "language": "en"}],
            "parsed": [],
            "new": [{"id": "needs", "source_text_status": None, "language": "en"}],
            "summarized": [{"id": "sum-1", "source_text_status": None, "language": "en"}],
            "error": None,
        }
    ]
    task, items = choose_batch(groups, {}, 0, 8)
    assert task == "summarize", task
    assert [item[1]["id"] for item in items] == ["has-text"]
    groups[0]["ready"] = []
    task, items = choose_batch(groups, {}, 0, 8)
    assert task == "fetch", task
    assert items[0][2] == "fetch"
    assert all(item[1]["id"] != "sum-1" for item in items)


def _run_stored_text(root):
    store = PartnerStore()
    store.add(
        id="art-ready",
        language="en",
        title="Harbor ferry adds a sailing",
        source_text_status="ok",
        source_text="The harbor ferry carried 1200 people across the bay this morning and back again.",
    )
    store.add(id="art-wait", language="en", title="A ferry still waiting", source_text_status="pending")
    store.add(id="art-none", language="en", title="A ferry with no text yet")
    httpd, base = serve_partner(store)
    try:
        add_endpoint("herald", base, store.key, root=root)

        def transport(method, url, token, payload):
            from brief.queue import partner_request

            return partner_request(method, url, token, payload, timeout=5)

        delay = poll_once(
            _Settings(),
            {"state": "idle"},
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            summarize_fn=_summarize,
            ensure=lambda *_args: None,
            stop_models=lambda: None,
        )
        assert delay == 5, delay
        assert store.posts == []
        assert store.articles["art-ready"]["summary"] == SUMMARY
        assert store.articles["art-ready"]["processing"] == "summarized"
        assert store.articles["art-wait"].get("summary") in (None, "")
        assert store.articles["art-none"].get("summary") in (None, "")
        poll_once(
            _Settings(),
            {"state": "idle"},
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            summarize_fn=_summarize,
            ensure=lambda *_args: None,
            stop_models=lambda: None,
        )
        assert store.posts == ["art-none"]
        assert store.articles["art-wait"].get("source_text_status") == "pending"
        assert "art-wait" not in store.posts
    finally:
        httpd.shutdown()


def _run_stop(root):
    from brief.jobs import Stopped, stop_requested
    from brief.queue import load_cooldown, set_queue_stopped

    store = PartnerStore()
    store.add(
        id="art-live",
        language="en",
        content="The harbor ferry carried 1200 people on the stored paragraph about the new sailing.",
    )
    httpd, base = serve_partner(store)
    try:
        add_endpoint("herald", base, store.key, root=root)

        def transport(method, url, token, payload):
            from brief.queue import partner_request

            return partner_request(method, url, token, payload, timeout=5)

        def summarize_fn(_settings, document, language):
            raise Stopped()

        poll_once(
            _Settings(),
            {"state": "idle"},
            root=root,
            persist=lambda _settings: None,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=lambda *_args: None,
            stop_models=lambda: None,
        )
        assert store.articles["art-live"].get("summary") in (None, "")
        assert "art-live" not in load_cooldown(root)
        unloaded = []
        activity.set_poll(article_id="art-live")
        (root / "cooldown.json").write_text(
            '{"art-live": {"attempts": 2, "until": 9999999999}}\n',
            encoding="utf-8",
        )
        assert set_queue_stopped(True, root=root, stop_models=lambda: unloaded.append("unload")) is True
        assert unloaded == ["unload"]
        assert stop_requested()
        assert "art-live" not in load_cooldown(root)
        assert set_queue_stopped(False, root=root, stop_models=lambda: None) is False
        assert not stop_requested()
        assert "art-live" not in load_cooldown(root)
    finally:
        from brief.jobs import clear_stop

        clear_stop()
        httpd.shutdown()


def _run_documents():
    import io
    import zipfile

    from brief.documents import assemble, prepare

    docx = io.BytesIO()
    with zipfile.ZipFile(docx, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Harbor ferry carried 1200 people.</w:t></w:r></w:p></w:body>"
            "</w:document>",
        )
    word = prepare(docx.getvalue(), "harbor.docx")
    assert word.kind == "docx" and not word.needs_ocr
    text, labels = assemble(word, lambda *_args: "should not run")
    assert "1200" in text and labels == []

    odt = io.BytesIO()
    with zipfile.ZipFile(odt, "w") as archive:
        archive.writestr(
            "content.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
            "<office:body><office:text><text:p>El ferry llevo 1200 personas.</text:p></office:text></office:body>"
            "</office:document-content>",
        )
    opened = prepare(odt.getvalue(), "ferry.odt")
    assert opened.kind == "odt" and not opened.needs_ocr
    text, _labels = assemble(opened, lambda *_args: "")
    assert "1200" in text

    png = b"\x89PNG\r\n\x1a\n" + (b"x" * 20000)
    mixed = io.BytesIO()
    with zipfile.ZipFile(mixed, "w") as archive:
        archive.writestr("Pictures/figure.png", png)
        archive.writestr(
            "content.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
            'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
            'xmlns:xlink="http://www.w3.org/1999/xlink">'
            "<office:body><office:text>"
            "<text:p>Opening line about the harbor.</text:p>"
            "<text:p><draw:frame>"
            '<draw:image xlink:href="Pictures/figure.png"/>'
            "</draw:frame></text:p>"
            "<text:p>Closing line leaves at 18:00.</text:p>"
            "</office:text></office:body>"
            "</office:document-content>",
        )
    placed = prepare(mixed.getvalue(), "mixed.odt")
    assert [block[0] for block in placed.blocks] == ["text", "ocr", "text"], [block[0] for block in placed.blocks]
    text, labels = assemble(placed, lambda _mime, _blob: "FIGURE TEXT")
    assert text.index("Opening") < text.index("FIGURE TEXT") < text.index("18:00"), text
    assert labels == ["image 1"]

    inline = io.BytesIO()
    with zipfile.ZipFile(inline, "w") as archive:
        archive.writestr("Pictures/figure.png", png)
        archive.writestr(
            "content.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
            'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
            'xmlns:xlink="http://www.w3.org/1999/xlink">'
            "<office:body><office:text>"
            "<text:p>The harbor "
            "<draw:frame><draw:image xlink:href=\"Pictures/figure.png\"/></draw:frame>"
            " carried 1200 people.</text:p>"
            "</office:text></office:body>"
            "</office:document-content>",
        )
    placed = prepare(inline.getvalue(), "inline.odt")
    text, _labels = assemble(placed, lambda _mime, _blob: "FIGURE TEXT")
    assert text.index("harbor") < text.index("FIGURE TEXT") < text.index("1200"), text

    icon = io.BytesIO()
    with zipfile.ZipFile(icon, "w") as archive:
        archive.writestr("Pictures/icon.png", b"\x89PNG\r\n\x1a\n" + b"x")
        archive.writestr(
            "content.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
            'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
            'xmlns:xlink="http://www.w3.org/1999/xlink">'
            "<office:body><office:text>"
            "<text:p>Opening line about the harbor.</text:p>"
            '<text:p><draw:image xlink:href="Pictures/icon.png"/></text:p>'
            "<text:p>Closing line leaves at 18:00.</text:p>"
            "</office:text></office:body>"
            "</office:document-content>",
        )
    skipped = prepare(icon.getvalue(), "icon.odt")
    assert not skipped.needs_ocr
    text, labels = assemble(skipped, lambda *_args: "SHOULD NOT RUN")
    assert "Opening" in text and "18:00" in text and labels == []

    stream = b"BT /F1 18 Tf 40 100 Td (Harbor ferry carried 1200 people.) Tj ET"
    pdf = _tiny_pdf(stream)
    paper = prepare(pdf, "ferry.pdf")
    assert paper.kind == "pdf" and not paper.needs_ocr, [block[0] for block in paper.blocks]
    text, _labels = assemble(paper, lambda *_args: "")
    assert "1200" in text

    blank = _tiny_pdf(b"BT ET")
    scan = prepare(blank, "scan.pdf")
    assert scan.needs_ocr and scan.blocks[0][0] == "ocr"
    text, labels = assemble(scan, lambda _mime, _blob: "FERRY 1200")
    assert text == "FERRY 1200" and labels == ["page 1"]

    from brief.documents import flow_from_xml

    layout = """<?xml version="1.0"?>
<pdf2xml>
<page number="1" height="800" width="600">
<text top="10" left="40" width="200" height="14">The harbor ferry carried 1200 people.</text>
<image top="40" left="40" width="180" height="90" src="figure.png"/>
<text top="150" left="40" width="220" height="14">The evening sailing leaves at 18:00.</text>
</page>
</pdf2xml>
"""
    blocks, truncated = flow_from_xml(layout, lambda _src: b"\x89PNG\r\n\x1a\nfake")
    assert not truncated
    assert [block[0] for block in blocks] == ["text", "ocr", "text"]
    prepared_layout = type(paper)("pdf", blocks, 1, False)
    text, labels = assemble(prepared_layout, lambda _mime, _blob: "FIGURE TEXT")
    assert text.index("1200") < text.index("FIGURE TEXT") < text.index("18:00"), text
    assert labels == ["page 1"]

    picture = b"\x89PNG\r\n\x1a\n" + b"not-a-real-body"
    image = prepare(picture, "sign.png")
    assert image.kind == "image" and image.needs_ocr
    note = prepare(b"Harbor ferry carried 1200 people.\n", "notes.txt")
    assert note.kind == "text" and not note.needs_ocr
    text, _labels = assemble(note, lambda *_args: "")
    assert "1200" in text
    page = prepare(b"<html><body><p>Harbor ferry carried 1200 people.</p></body></html>", "page.html")
    assert page.kind == "html" and "1200" in assemble(page, lambda *_args: "")[0]
    ppm = b"P3\n2 2\n255\n255 0 0 0 255 0 0 0 255 255 255 0\n"
    raster = prepare(ppm, "mark.ppm")
    assert raster.kind == "image" and raster.needs_ocr and raster.blocks[0][1] == "image/png"
    import io
    import zipfile

    deck = io.BytesIO()
    with zipfile.ZipFile(deck, "w") as archive:
        archive.writestr("ppt/slides/slide1.xml", "<p>slide</p>")
    from brief.documents import sniff

    assert sniff(deck.getvalue(), "deck.pptx") == "office"
    rtf = prepare(br"{\rtf1\ansi Harbor ferry carried 1200 people.}", "note.rtf")
    assert rtf.kind == "rtf" and "1200" in assemble(rtf, lambda *_args: "")[0]
    try:
        prepare(b"\x00\x01\x02\x03not-a-document", "blob.bin")
    except ValueError as exc:
        assert "not a document" in str(exc).lower() or "cannot" in str(exc).lower()
    else:
        raise AssertionError("an unknown binary file was accepted")


def _tiny_pdf(stream):
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    chunks = [b"%PDF-1.4\n"]
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(sum(len(chunk) for chunk in chunks))
        chunks.append(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = sum(len(chunk) for chunk in chunks)
    chunks.append(f"xref\n0 {len(objects) + 1}\n".encode())
    chunks.append(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        chunks.append(f"{offset:010d} 00000 n \n".encode())
    chunks.append(f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return b"".join(chunks)


def _run_document_mode(root):
    from brief import jobs
    from brief.fixture import PartnerStore, serve_partner
    from brief.queue import add_endpoint, poll_once, process_batch

    try:
        with jobs.priority("later"):
            pass
    except ValueError as exc:
        assert "stir, force, or slow" in str(exc)
    else:
        raise AssertionError("an unknown mode was accepted")

    with jobs.priority("stir"):
        assert jobs.yield_requested() and not jobs.interrupted()
    assert not jobs.yield_requested()
    jobs.hold_for_document("slow")
    assert not jobs.yield_requested() and not jobs.interrupted()
    jobs.release_document()

    with jobs.priority("force"):
        assert jobs.yield_requested() and jobs.interrupted()
    assert not jobs.interrupted() and not jobs.yield_requested()

    jobs.hold_for_document("stir")
    try:
        delay = poll_once(
            _Settings(),
            {"state": "idle"},
            root=root,
            persist=lambda _settings: None,
            transport=lambda *_args: (_ for _ in ()).throw(AssertionError("the queue fetched during a document")),
            ensure=lambda *_args: None,
            stop_models=lambda: None,
        )
        assert delay == 2, delay
    finally:
        jobs.release_document()

    store = PartnerStore()
    store.add(id="art-a", language="en", content="The harbor ferry carried 1200 people on the stored paragraph.")
    store.add(id="art-b", language="en", content="The harbor ferry carried 1200 people on the second paragraph.")
    httpd, base = serve_partner(store)
    calls = []
    try:
        add_endpoint("herald", base, store.key, root=root)

        def transport(method, url, token, payload):
            from brief.queue import partner_request

            return partner_request(method, url, token, payload, timeout=5)

        def summarize_fn(_settings, document, language):
            calls.append(document.get("text") or "")
            jobs.hold_for_document("stir")
            return SUMMARY, "ok"

        endpoint = {"name": "herald", "base_url": base, "token": store.key}
        articles = [
            ("parsed", "art-a"),
            ("parsed", "art-b"),
        ]
        process_batch(
            _Settings(),
            "summarize",
            [(endpoint, {"id": article_id, "language": "en", "revision": 1}, source) for source, article_id in articles],
            root=root,
            transport=transport,
            summarize_fn=summarize_fn,
            ensure=lambda *_args: None,
        )
        assert len(calls) == 1, calls
        assert store.articles["art-a"].get("summary") == SUMMARY
        assert store.articles["art-b"].get("summary") in (None, "")
    finally:
        jobs.release_document()
        httpd.shutdown()


def _run_units():
    from brief.__main__ import unit_bodies

    units = unit_bodies()
    assert "ollama.service" not in units["brief-api.service"]
    assert "Wants=ollama.service" not in units["brief-api.service"]
    assert "brief idle" not in units["brief-api.service"].lower() or "ExecStart=" in units["brief-idle.service"]
    assert "ExecStart=" in units["brief-idle.service"]


def run():
    previous = config.CONFIG_DIR
    _reset_poll()
    with tempfile.TemporaryDirectory() as tmp:
        config.CONFIG_DIR = Path(tmp)
        os.chmod(tmp, 0o700)
        try:
            _run_documents()
            _run_document_mode(Path(tmp) / "mode")
            _run_units()
            _run_standing(Path(tmp) / "standing")
            _run_retry(Path(tmp) / "retry")
            _run_summary_age()
            _run_batch_order()
            _run_desk_round()
            _run_title_support()
            _run_partial_fields()
            _run_missing_page()
            _run_expired_refusal()
            _run_text_preference()
            _run_paced(Path(tmp) / "paced")
            _run_reconcile(Path(tmp) / "reconcile")
            _run_guards(Path(tmp) / "guards")
            _reset_poll()
            _run_empty(Path(tmp) / "empty")
            _reset_poll()
            _run_force(Path(tmp) / "force")
            _run_pause(Path(tmp) / "pause")
            _run_source_fetch(Path(tmp) / "source")
            _reset_poll()
            _run_rewritten_title(Path(tmp) / "title")
            _reset_poll()
            _run_local_retries(Path(tmp) / "local-retry")
            _run_stored_text(Path(tmp) / "stored")
            _run_stop(Path(tmp) / "stop")
            _run_partner(Path(tmp) / "partner")
            _reset_poll()
            _run_outbox(Path(tmp) / "outbox")
            saved = load_config(Path(tmp) / "empty")
            assert saved["endpoints"][0]["name"] == "herald"
            mode = (Path(tmp) / "empty" / "endpoints.json").stat().st_mode
            assert mode & 0o077 == 0
        finally:
            config.CONFIG_DIR = previous
            _reset_poll()
