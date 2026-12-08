"""Manage the local summary service."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
import urllib.request
from pathlib import Path

from brief import config, idle, upnp
from brief.extract import chunk_text, html_to_text, is_blocked_ip
from brief.client import magic_packet
from brief.server import bearer_ok


UNIT_DIR = Path.home() / ".config" / "systemd" / "user"


def unit_bodies():
    python = sys.executable
    root = config.ROOT
    return {
        "brief-api.service": textwrap.dedent(
            f"""\
            [Unit]
            Description=Article brief API
            After=network-online.target
            RequiresMountsFor={root}

            [Service]
            WorkingDirectory={root}
            ExecStart={python} -m brief serve
            Environment=PYTHONUNBUFFERED=1
            Restart=on-failure
            RestartSec=2

            [Install]
            WantedBy=default.target
            """
        ),
        "brief-idle.service": textwrap.dedent(
            f"""\
            [Unit]
            Description=Suspend this computer when it is idle
            After=brief-api.service
            RequiresMountsFor={root}

            [Service]
            WorkingDirectory={root}
            ExecStart={python} -m brief idle
            Environment=PYTHONUNBUFFERED=1
            Restart=on-failure
            RestartSec=5

            [Install]
            WantedBy=default.target
            """
        ),
    }


def _write_units():
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    for name, body in unit_bodies().items():
        (UNIT_DIR / name).write_text(body, encoding="utf-8")


def _connection_name(iface):
    try:
        name = subprocess.check_output(
            ["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", iface],
            text=True,
        ).strip()
    except Exception:
        return None
    if not name or name == "--":
        return None
    return name


def enable_wol(iface):
    name = _connection_name(iface)
    if not name:
        return "NetworkManager has no active Ethernet connection"
    result = subprocess.run(
        ["nmcli", "connection", "modify", name, "802-3-ethernet.wake-on-lan", "magic"],
        capture_output=True,
        text=True,
    )
    stored = ""
    if result.returncode == 0:
        subprocess.run(["nmcli", "device", "reapply", iface], capture_output=True, text=True, timeout=20)
        stored = subprocess.check_output(
            ["nmcli", "-g", "802-3-ethernet.wake-on-lan", "connection", "show", name],
            text=True,
        ).strip()
    wakeup = Path(f"/sys/class/net/{iface}/device/power/wakeup")
    state = wakeup.read_text(encoding="utf-8").strip() if wakeup.exists() else "unknown"
    return f"NetworkManager wake-on-lan is {stored or 'unchanged'}; PCI wakeup is {state}"


def _try_root_wol(iface):
    script = config.ROOT / "install-wol.sh"
    result = subprocess.run(
        ["sudo", "-n", "sh", str(script), iface],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return True, (result.stdout or "").strip()
    return False, "sudo needs a password"


def _desktop_file():
    dest = Path.home() / ".local" / "share" / "applications" / "article-brief.desktop"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        textwrap.dedent(
            """\
            [Desktop Entry]
            Name=Article Brief
            Comment=Summarize an article on this computer
            Exec=xdg-open http://127.0.0.1:8788
            Terminal=false
            Type=Application
            Categories=Utility;
            """
        ),
        encoding="utf-8",
    )


def _wait_http(url, seconds):
    for _ in range(seconds):
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return True
        except Exception:
            time.sleep(1)
    return False


def _public_ip():
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=5) as response:
            return response.read().decode().strip()
    except Exception:
        return ""


def _service_state(name):
    result = subprocess.run(
        ["systemctl", "--user", "is-active", name],
        capture_output=True,
        text=True,
    )
    return (result.stdout or result.stderr).strip()


def cmd_setup(_args):
    stay = config.CONFIG_DIR / "stay-awake"
    existed = stay.exists()
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not existed:
        stay.write_text("setup\n", encoding="utf-8")
    try:
        settings = config.ensure()
        _write_units()
        _desktop_file()
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        wol = enable_wol(settings.iface)
        rooted, root_message = _try_root_wol(settings.iface)
        linger = subprocess.run(
            ["loginctl", "enable-linger", os.environ.get("USER", "admin")],
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["systemctl", "--user", "enable", "--now", "brief-api.service", "brief-idle.service"],
            check=True,
        )
        if not _wait_http(f"http://127.0.0.1:{settings.local_port}/healthz", 20):
            subprocess.run(["journalctl", "--user", "-u", "brief-api.service", "-n", "40", "--no-pager"])
            raise SystemExit("The summary API did not start")
        time.sleep(2)
        mapped, map_message, wan = upnp.mapping_status(settings.port, settings.lan_ip)
        print()
        print(f"Local page: http://127.0.0.1:{settings.local_port}")
        print(f"Wake setting: {wol}")
        if rooted:
            print(f"Root wake hook: {root_message}")
        else:
            print("Root wake hook was not installed. Run this once and type your password:")
            print(f"  sudo sh {config.ROOT / 'install-wol.sh'} {settings.iface}")
        if linger.returncode != 0:
            print("Could not enable boot start. The services still resume after sleep while you stay logged in.")
        print(f"Router: {map_message}")
        if wan:
            print(f"Router public address: {wan}")
        if not mapped:
            print("If the router line says the port is not mapped, open http://192.168.100.1")
            print(f"and forward TCP {settings.port} and UDP 9 to {settings.lan_ip}.")
        print("Copy the client folder to your other servers with: python3 -m brief export-client")
    finally:
        if not existed:
            stay.unlink(missing_ok=True)


def cmd_start(_args):
    _write_units()
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(
        ["systemctl", "--user", "enable", "--now", "brief-api.service", "brief-idle.service"],
        check=True,
    )
    subprocess.run(
        ["systemctl", "--user", "restart", "brief-api.service", "brief-idle.service"],
        check=True,
    )
    print("Started")


def cmd_stop(_args):
    from brief import engines

    settings = config.load()
    subprocess.run(
        ["systemctl", "--user", "stop", "brief-api.service", "brief-idle.service"],
        check=False,
    )
    engines.stop_all()
    ok, message = upnp.delete_mapping(settings.port)
    print(message if ok else f"Services stopped. Router mapping: {message}")


def cmd_export(_args):
    settings = config.load()
    dest = config.CONFIG_DIR / "remote-bundle"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(mode=0o700)
    os.chmod(dest, 0o700)
    shutil.copy(config.ROOT / "brief" / "client.py", dest / "client.py")
    shutil.copy(config.cert_path(), dest / "cert.pem")
    _mapped, _message, wan = upnp.mapping_status(settings.port, settings.lan_ip)
    host = wan or _public_ip() or settings.lan_ip
    env = (
        f"BRIEF_URL=https://{host}:{settings.port}\n"
        f"BRIEF_TOKEN={settings.token}\n"
        "BRIEF_CA=./cert.pem\n"
        f"BRIEF_MAC={settings.mac}\n"
        "BRIEF_WOL_PORT=9\n"
    )
    env_path = dest / "brief.env"
    env_path.write_text(env, encoding="utf-8")
    os.chmod(env_path, 0o600)
    (dest / "README.txt").write_text(
        textwrap.dedent(
            """\
            Copy this folder to the web server and run:

              python3 client.py --url "https://example.com/story"
              python3 client.py --file article.txt --title "The headline"

            Call it from the site's backend. Do not put the token in browser JavaScript.
            The home computer can take about a minute to wake from sleep.
            """
        ),
        encoding="utf-8",
    )
    print(dest)


def cmd_status(_args):
    settings = config.load()
    print(f"Model: {settings.model}")
    print(f"OCR: {settings.ocr_model}")
    print(f"Local page: http://127.0.0.1:{settings.local_port}")
    print(f"API port: {settings.port}")
    print(f"LAN: {settings.lan_ip}  {settings.mac}  {settings.iface}")
    print(f"Idle sleep after: {settings.idle_minutes} minutes away from the keyboard")
    print(f"Articles older than {settings.article_max_age_days} days are left alone")
    for name in (
        "brief-api.service",
        "brief-idle.service",
        "strata-main.service",
        "vllm-main.service",
        "vllm-ocr.service",
        "ollama.service",
    ):
        print(f"{name}: {_service_state(name)}")
    from brief.queue import EndpointError, load_config

    try:
        endpoints = load_config()
    except EndpointError as exc:
        print(f"Endpoints: {exc}")
        endpoints = None
    if endpoints is not None:
        if not endpoints["endpoints"]:
            print("Endpoints: none configured")
        for item in endpoints["endpoints"]:
            print(f"Endpoint: {item['name']}  {item['base_url']}")
    body = idle.report(settings)
    print(f"State: {body.get('state')} — {body.get('label')}")
    print(
        f"Empty polls: {body.get('empty_polls', 0)}/{body.get('empty_target', 3)}"
        f"  sleep armed: {bool(body.get('sleep_armed'))}"
    )
    if body.get("last_poll"):
        print(f"Last poll: {body['last_poll']}")
    if body.get("last_error"):
        print(f"Last poll error: {body['last_error']}")
    if body["sleep_ok"]:
        print("Sleep: idle, will suspend on the next check")
    elif body["blockers"]:
        print("Sleep: awake because " + "; ".join(body["blockers"]))
    else:
        print("Sleep: awake because sleep is not armed")
    mapped, message, wan = upnp.mapping_status(settings.port, settings.lan_ip)
    print(f"Router: {message}")
    if wan:
        seen = _public_ip()
        print(f"Router address: {wan}")
        if seen:
            print(f"Address seen from the internet: {seen}")
            if seen != wan:
                print("Those addresses differ, so a mapping on this router may not be reachable.")
    wakeup = Path(f"/sys/class/net/{settings.iface}/device/power/wakeup")
    if wakeup.exists():
        print(f"PCI wakeup: {wakeup.read_text(encoding='utf-8').strip()}")


def cmd_doctor(args):
    cmd_status(args)
    print(enable_wol(config.load().iface))
    api_unit = unit_bodies()["brief-api.service"]
    if "ollama.service" in api_unit:
        print("API unit: still starts Ollama")
    else:
        print("API unit: does not start Ollama")
    for name in ("brief-strata", "brief-vllm-ocr"):
        path = Path.home() / ".local" / "bin" / name
        print(f"{name}: {'present' if path.exists() else 'missing'}")
    endpoints = config.CONFIG_DIR / "endpoints.json"
    if endpoints.exists():
        print(f"endpoints.json mode {endpoints.stat().st_mode & 0o777:o}")


def cmd_call(args):
    settings = config.load()
    os.environ["BRIEF_URL"] = f"https://127.0.0.1:{settings.port}"
    os.environ["BRIEF_TOKEN"] = settings.token
    os.environ["BRIEF_CA"] = str(config.cert_path())
    os.environ["BRIEF_WOL"] = "0"
    os.environ["BRIEF_MAC"] = ""
    from brief.client import summarize

    text = args.text
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    result = summarize(text=text, url=args.url, title=getattr(args, "title", None))
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_self_test(_args):
    packet = magic_packet("d8:5e:d3:6f:6e:50")
    assert len(packet) == 102 and packet.startswith(b"\xff" * 6)
    page = "<html><style>skip</style><script>nope</script><p>The council voted 5 to 2.</p></html>"
    text = html_to_text(page)
    assert "voted" in text and "skip" not in text and "nope" not in text
    assert is_blocked_ip("192.168.100.5")
    assert is_blocked_ip("127.0.0.1")
    assert is_blocked_ip("169.254.169.254")
    assert not is_blocked_ip("8.8.8.8")
    chunks = chunk_text(("para\n\n" * 50) + ("word " * 3000))
    assert len(chunks) > 1
    assert bearer_ok("Bearer secret", "secret")
    assert not bearer_ok("Bearer no", "secret")
    assert not bearer_ok("", "secret")
    import tempfile

    from brief import auth

    with tempfile.TemporaryDirectory() as login_root:
        assert not auth.has_login(login_root)
        created, reason = auth.create("bison", "correct horse", login_root)
        assert created and not reason, reason
        assert auth.check("bison", "correct horse", login_root)
        assert not auth.check("bison", "wrong password", login_root)
        assert not auth.check("other", "correct horse", login_root)
        assert auth.session_ok(created, login_root)
        assert (auth.path(login_root).stat().st_mode & 0o777) == 0o600
        again, reason = auth.create("bison", "correct horse", login_root)
        assert again is None and reason
        mismatch, reason = auth.prepare_new_password("new password", "other password")
        assert mismatch is None and reason == "Passwords do not match"
        same, reason = auth.prepare_new_password("", "")
        assert same == "" and not reason
        changed, reason = auth.update("correct horse", "bison2", "new password", login_root)
        assert changed and changed != created and not reason, reason
        assert not auth.session_ok(created, login_root)
        assert auth.session_ok(changed, login_root)
        assert auth.check("bison2", "new password", login_root)
        assert not auth.check("bison", "correct horse", login_root)
        kept, reason = auth.update("new password", "bison3", "", login_root)
        assert kept and auth.check("bison3", "new password", login_root) and not reason, reason
        rejected, reason = auth.update("nope", "bison3", "", login_root)
        assert rejected is None and reason == "Current password is wrong"
        assert auth.session_ok(kept, login_root)
        auth.clear_session(login_root)
        assert not auth.session_ok(kept, login_root)
        opened = auth.open_session("bison3", "new password", login_root)
        assert opened and auth.session_ok(opened, login_root)
        assert auth.open_session("bison3", "wrong password", login_root) is None
    from brief.article import check_summary
    from brief.checks import run as run_orchestration
    from brief.extract import parse_document

    good = (
        "Regulators published new compliance guidance for banks this week. "
        "The rule cuts reporting deadlines to five days and requires updated documentation."
    )
    ok, reason = check_summary(good, "Banks face new compliance guidance")
    assert ok, reason
    copied = good.replace("Regulators published new compliance guidance for banks this week.", "Banks face new compliance guidance.")
    ok, reason = check_summary(copied, "Banks face new compliance guidance")
    assert reason == "copied-title"
    from brief.article import finish_summary, retry_instruction

    kept = finish_summary(
        copied,
        "Banks face new compliance guidance",
        "The rule cuts reporting deadlines to five days.",
        "en",
    )
    assert "banks face new compliance guidance" not in kept.casefold(), kept
    headline = "El PP reabre su debate interno sobre la financiación de la sanidad ligada a la despoblación"
    roundup = (
        headline
        + ", y el Real Decreto 1072/2026 plantea la preparación frente a amenazas graves para la salud. "
        "Madrid y La Rioja ya definieron sus prioridades sanitarias para el Ejecutivo central."
    )
    kept = finish_summary(
        roundup,
        headline,
        "El Real Decreto 1072/2026 plantea la preparación. Madrid y La Rioja definieron prioridades.",
        "es",
    )
    assert headline.casefold() not in kept.casefold(), kept
    ok, reason = check_summary(
        kept,
        headline,
        excerpt="El Real Decreto 1072/2026 plantea la preparación. Madrid y La Rioja definieron prioridades.",
    )
    assert ok, (reason, kept)
    hiv_title = "Casi la mitad de los nuevos diagnósticos de VIH en España llegan tarde pese al descenso de casos"
    hiv = (
        "El titular habla de que "
        + hiv_title
        + ", pero el texto no aporta datos concretos sobre ese diagnóstico. "
        "Lo que sí aparece es una mezcla de noticias sobre listas de espera de 900000 pacientes y reformas autonómicas."
    )
    kept = finish_summary(hiv, hiv_title, "listas de espera de 900000 pacientes y reformas autonómicas.", "es")
    assert hiv_title.casefold() not in kept.casefold(), kept
    assert "titular habla" not in kept.casefold(), kept
    sourced = (
        "Ingenieros reunidos en Córdoba dijeron que el campo necesita una transformación digital "
        "y un profesional que lea los datos de los cultivos."
    )
    ok, reason = check_summary(
        sourced,
        "Del dato a la solución",
        excerpt="una adecuada transformación digital y la interpretación de un profesional.",
    )
    assert ok, (reason, sourced)
    stock_phrase = (
        "Regulators published the new filing guidance for banks this week. "
        "It is worth noting that the deadline moved to five days."
    )
    ok, reason = check_summary(stock_phrase, "Banks face a filing change", excerpt="The deadline moved to five days.")
    assert reason.startswith("banned-phrase"), reason
    assert "worth noting" in reason
    assert "worth noting" in retry_instruction(reason, "en").lower()
    assert hiv_title in retry_instruction("copied-title", "es", title=hiv_title)
    page = (
        '<html lang="en"><head><title>Ignored</title>'
        '<meta property="og:title" content="Harbor ferry adds a sailing">'
        '<meta property="og:site_name" content="North Line">'
        '<meta property="article:published_time" content="2026-11-29T12:00:00Z">'
        '<link rel="canonical" href="https://example.com/ferry">'
        "</head><body><p>The ferry carried 1200 people.</p></body></html>"
    )
    parsed = parse_document(page, "https://example.com/other")
    assert parsed["title"] == "Harbor ferry adds a sailing"
    assert parsed["url"] == "https://example.com/ferry"
    assert parsed["publisher"] == "North Line"
    assert parsed["published_at"] == "2026-11-29T12:00:00Z"
    assert "1200" in parsed["text"]
    from brief.article import SENTENCE_RE, prepare_summary, retry_instruction

    noisy = (
        "<html><body><nav><a>Subscribe</a> Iniciar sesión</nav>"
        "<div class=\"menu\">Mundo Judicial Asociaciones judiciales</div>"
        "<div class=\"elementor-widget-theme-post-content\">"
        + ("<p>Los centros de datos ya compiten por la red y la comunidad paga el coste.</p>" * 8)
        + "<p>Morrison R. Waite citó Munn v. Illinois, 1 de marzo de 1877. El 3 de noviembre cambió la factura.</p>"
        + "</div></body></html>"
    )
    body = html_to_text(noisy)
    assert "1877" in body and "Subscribe" not in body and "Mundo Judicial" not in body, body[:240]
    spoken = (
        "Manufacturers reported a PMI of 55.5 in the U.S. this October. "
        "Carriers said the reading beat the forecast and extended the growth streak."
    )
    prepared = prepare_summary(spoken, "en")
    ok, reason = check_summary(
        prepared,
        "October's 55.5 manufacturing PMI beats expectations",
        excerpt="U.S. manufacturing grew for its 10th straight month.",
    )
    assert ok, (reason, prepared)
    assert "U.S." not in prepared and "55.5" not in prepared
    long_opener = (
        "Investigadores de Hong Kong y Zhejiang descubrieron que los desequilibrios entre cristales "
        "aceleran la degradación de las células solares de perovskita cuando la luz incide durante "
        "muchas horas seguidas en el laboratorio. El tratamiento reparó estos defectos."
    )
    fitted = prepare_summary(long_opener, "es")
    ok, reason = check_summary(fitted, "Una vía para la perovskita", excerpt="El ensayo duró horas.")
    assert ok, (reason, fitted)
    first = [item for item in SENTENCE_RE.findall(fitted) if item.strip()][0]
    assert len(first.split()) == 32, fitted
    huge = (
        "Regulators published "
        + " ".join(["one"] * 110)
        + " update for banks today. Lenders must file the new reports within five days."
    )
    huge_fit = prepare_summary(huge, "en")
    huge_first = [item for item in SENTENCE_RE.findall(huge_fit) if item.strip()][0]
    assert len(huge_first.split()) <= 100, huge_fit
    assert "words" in retry_instruction("opener-length", "en", long_opener).lower()
    aside = "x" * 500 + " The aside mentions 140 characters."
    no_digit = (
        "Marchena denied that the courts are politicized. "
        "He said the complaint judges the whole system by a handful of famous cases."
    )
    ok, reason = check_summary(no_digit, "Marchena niega la politización", excerpt=aside)
    assert ok, (reason, no_digit)
    ok, reason = check_summary(no_digit, "Rates fall 9.6 percent", excerpt="Demand weakened.")
    assert reason == "missing-number"
    from brief.article import ensure_number

    kept = ensure_number(no_digit, "Rates fall 9.6 percent", "Demand weakened.", "en")
    ok, reason = check_summary(kept, "Rates fall 9.6 percent", excerpt="Demand weakened.")
    assert ok, (reason, kept)
    roomy = (
        "Operators published a plan for new data center power in three regions. "
        "Residents asked for a written grid study before construction"
        + ", including access and backup power" * 24
        + "."
    )
    assert 520 < len(roomy) <= 1600, len(roomy)
    from brief.article import PROMPTS, SUMMARY_LIMIT, VOICE, _rules

    assert SUMMARY_LIMIT == 450
    assert len(roomy) > SUMMARY_LIMIT
    english_rules = _rules("en")
    spanish_rules = _rules("es")
    assert "fewer than 450 characters" in english_rules
    assert "menos de 450 caracteres" in spanish_rules
    assert "fewer than 450 characters" in PROMPTS["en"]["system"].format(limit=SUMMARY_LIMIT)
    assert "fewer than {limit} characters" in PROMPTS["en"]["user"]
    assert "menos de 450 caracteres" in PROMPTS["es"]["system"].format(limit=SUMMARY_LIMIT)
    assert "menos de {limit} caracteres" in PROMPTS["es"]["user"]
    assert "fewer than {limit} characters" in VOICE["en"]["system"]
    assert "menos de {limit} caracteres" in VOICE["es"]["system"]
    from brief.article import TITLE_MAX, _title_rules, check_title

    assert TITLE_MAX == 180
    assert "Aim for about 180 characters" in _title_rules("en")
    assert "Apunta a unos 180 caracteres" in _title_rules("es")
    assert "must not be the original headline" in _title_rules("en")
    assert "No repitas el titular original" in _title_rules("es")
    ferry = "The harbor ferry carried 1200 people across the bay."
    long_headline = "North Line adds another harbor crossing " + ("this morning " * 20)
    assert len(long_headline) > TITLE_MAX
    ok, reason = check_title(long_headline.strip(), "Harbor ferry adds a sailing", ferry)
    assert ok, (reason, len(long_headline))
    ok, reason = check_title(
        "North Line adds another harbor crossing",
        "Harbor ferry adds a sailing",
        ferry,
    )
    assert ok, reason
    ok, reason = check_title("Harbor ferry adds a sailing", "Harbor ferry adds a sailing", ferry)
    assert reason == "unchanged-title"
    ok, reason = check_title(
        "Harbor ferry adds a sailing this morning",
        "Harbor ferry adds a sailing",
        ferry,
    )
    assert reason == "unchanged-title", reason
    from brief.article import choose_title, retry_instruction as title_retry

    kept, reason = choose_title(
        "Morning Docket 12.04.26: AI, State Department, judicial nominee, immigration rights",
        "Morning Docket: 12.04.26",
        "A morning list of AI lawsuits and a judicial nominee.",
    )
    assert reason == "ok", (reason, kept)
    assert kept.lower().startswith("ai"), kept
    assert "morning docket" not in kept.lower()
    glued = (
        "How Appealing Weekly Roundup: Texas book ratings law, Newsom Supreme Court pick"
        "Howard Bashman's How Appealing roundup: Texas book ratings law and the Steinberg nomination"
    )
    kept, reason = choose_title(
        glued,
        "How Appealing Weekly Roundup",
        "Howard Bashman rounds up the week.",
    )
    assert reason == "ok", (reason, kept)
    assert kept.startswith("Howard Bashman"), kept
    kept, reason = choose_title(
        "Harbor ferry adds a sailing this morning",
        "Harbor ferry adds a sailing",
        ferry,
    )
    assert reason == "unchanged-title", (reason, kept)
    quoted = title_retry(
        "unchanged-title",
        "en",
        "Morning Docket 12.04.26: AI news today",
        "Morning Docket: 12.04.26",
    )
    assert 'Do not include this headline: "Morning Docket: 12.04.26"' in quoted
    ok, reason = check_title(
        "The harbor ferry carried 1200 people",
        "Harbor ferry adds a sailing",
        ferry,
    )
    assert reason == "copied-opening", reason
    ok, reason = check_title(
        "A harbor crossing for 1400 people",
        "Harbor ferry adds a sailing",
        ferry,
    )
    assert reason == "invented-number", reason
    ok, reason = check_title(
        "The morning crossing carried 1200 people",
        "Harbor ferry adds a sailing",
        ferry,
    )
    assert ok, (reason,)
    sec = "SEC Charges Freedom Holding Corp. and CEO Timur Turlov with Fraud"
    ok, reason = check_title(
        "SEC accuses Freedom Holding Corp. and CEO Timur Turlov of misleading investors",
        sec,
        "The SEC charged Freedom Holding and Timur Turlov with fraud over the brokerage.",
    )
    assert ok, reason
    ok, reason = check_title(
        "SEC charges the firm. Investors were misled about the brokerage.",
        sec,
        "The SEC charged Freedom Holding and Timur Turlov with fraud.",
    )
    assert reason == "title-shape", reason
    ok, reason = check_title(
        "DOJ delays substantive comments on the Union Pacific-Norfolk Southern merger until Jan. 15",
        "DOJ delays comment on high-stakes Union Pacific-Norfolk Southern railroad merger until January 15",
        "The comment period runs to January 15.",
    )
    assert ok, reason
    ok, reason = check_title(
        "Entre latinos con menos recursos en EE. UU., los nacidos allí muestran más del doble de depresión que los inmigrantes",
        "Entre los latinos con menos recursos en EE. UU., los nacidos allí registran el doble de depresión",
        "Los nacidos en EE. UU. registran el doble de depresión.",
    )
    assert ok, reason
    from brief.article import check_excerpt, excerpt_retry, shape_excerpt
    from brief.article import title_retry as headline_retry

    kept, reason = choose_title(
        "DOJ delays substantive comments on the Union Pacific-Norfolk Southern merger until Jan. 15, 2027"
        "DOJ pushes the rail merger view to Jan. 15, 2027",
        "DOJ delays comment on the Union Pacific-Norfolk Southern railroad merger until January 15",
        "The department set the date as January 15.",
    )
    assert reason == "invented-number", (reason, kept)
    named = headline_retry(
        "invented-number",
        "en",
        kept,
        "DOJ delays comment on the merger until January 15",
        "The department set the date as January 15.",
    )
    assert "2027" in named, named

    china = (
        "A Chinese power company says its zero-power grid project is now in commercial operation. "
        "Datang Wangtan Power Generation Co., part of China Datang Corp., said the Tangshan plant began operating on December 5."
    )
    ok, reason = check_excerpt(
        china,
        "China Group Brings Zero-Power Grid Connection Project Online",
        "Datang Wangtan Power Generation Co. began operating on December 5.",
    )
    assert ok, reason
    volvo = (
        "Volvo Group has opened a $700 million Class 8 truck plant near Monterrey, Mexico, "
        "adding to its U.S. production footprint. The story first appeared on FreightWaves."
        "Volvo Group has opened a $700 million Class 8 truck plant near Monterrey."
    )
    shaped = shape_excerpt(volvo)
    assert shaped.count("Volvo Group") == 1, shaped
    ok, reason = check_excerpt(
        shaped,
        "Volvo opens $700M Class 8 truck plant in Mexico",
        "Volvo Group opened a $700 million plant near Monterrey, adding to its U.S. footprint.",
    )
    assert ok, (reason, shaped)
    aside = shape_excerpt(
        "The user asks to rewrite the excerpt in English, but the original is Spanish. Need decide."
    )
    ok, reason = check_excerpt(aside, "GL.iNet y las reverse shells", "GL.iNet reconoció el método.")
    assert reason == "excerpt-shape", reason
    spanish = excerpt_retry("excerpt-shape", "es", aside, "GL.iNet", "GL.iNet reconoció el método.")
    assert spanish.startswith("Devuelve solo la entradilla"), spanish
    assert "Rewrite the excerpt" not in spanish
    from brief import article as article_mod

    asks = []

    def fake_ask(_settings, messages, _temperature):
        text = messages[-1]["content"]
        if "Original headline:" in text or text.startswith("Rewrite the headline"):
            asks.append("title")
            if asks.count("title") < 3:
                return "SEC charges the firm. Investors were misled about the brokerage."
            return "SEC accuses Freedom Holding and Timur Turlov of misleading investors"
        asks.append("summary")
        return (
            "The SEC charged Freedom Holding and chief executive Timur Turlov with fraud. "
            "The complaint says investors were misled about the brokerage business."
        )

    original_ask = article_mod._ask
    article_mod._ask = fake_ask
    try:
        built = article_mod.build_article(
            object(),
            {
                "title": sec,
                "text": (
                    "The SEC charged Freedom Holding and Timur Turlov with fraud. "
                    "The complaint says investors were misled about the brokerage business."
                ),
                "language": "en",
            },
            ["en"],
        )
    finally:
        article_mod._ask = original_ask
    assert asks.count("summary") == 2, asks
    assert asks.count("title") == 3, asks
    assert built["summary_status"]["en"] == "ok"
    assert built["title_status"] == "ok"
    assert "Freedom Holding and Timur Turlov" in built["title"]
    ok, reason = check_title(
        '"Titular: Casi la mitad de los nuevos diagnósticos de VIH en España llegan tarde pese al descenso de casos"',
        "Casi la mitad de los nuevos diagnósticos de VIH en España llegan tarde pese al descenso de casos",
        "Los nuevos diagnósticos llegan tarde.",
    )
    assert reason == "unchanged-title", reason
    assert "leverage" in english_rules and "eight words" in english_rules
    assert "apalancar" in spanish_rules and "ocho palabras" in spanish_rules
    ok, reason = check_summary(prepare_summary(roomy, "en"), "A round table on new campuses", excerpt="The grid is tight.")
    assert ok, (reason, len(roomy))
    one_sentence = (
        "Regulators published new compliance guidance for banks this week "
        "and cut the reporting deadline to five days."
    )
    ok, reason = check_summary(one_sentence, "Banks face new compliance guidance")
    assert ok, (reason, one_sentence)
    four = (
        "Regulators published new compliance guidance for banks this week. "
        "Banks must file the reports sooner than before. "
        "The deadline is now five days. "
        "Documentation must be updated before the next filing."
    )
    ok, reason = check_summary(four, "Banks face new compliance guidance")
    assert ok, (reason, four)
    long_summary = (
        "Operators published a plan for a round table on data center power across three regions. "
        "Residents asked for a written grid study before any construction permit is issued. "
    ) * 12
    kept_long = prepare_summary(long_summary, "en")
    assert len(kept_long) > 1600, len(kept_long)
    assert len(kept_long) == len(long_summary.strip())
    ok, reason = check_summary(kept_long, "The Great Data Center Divide", excerpt="Power is scarce.")
    assert ok, (reason, kept_long[:180], len(kept_long))
    fragment = (
        "Regulators published new compliance guidance for banks this week "
        "and cut reporting deadlines without finishing the thought"
    )
    ok, reason = check_summary(fragment, "Banks face new compliance guidance")
    assert reason == "structure", reason
    from brief.article import _voice_keeps_draft, clip_for_partner

    assert _voice_keeps_draft(four, four)
    assert not _voice_keeps_draft(four, one_sentence)
    assert _voice_keeps_draft("a" * 800, "b" * 400)
    assert not _voice_keeps_draft("a" * 400, "b" * 200)
    packed = ("Regulators published the new filing rule for every bank this week. " * 80).strip()
    clipped = clip_for_partner(packed, 4000)
    assert len(clipped) <= 4000 and clipped.endswith(".")
    assert "digit" in retry_instruction("missing-number", "en").lower()
    assert "2 or 3" not in retry_instruction("sentences", "en", "One sentence only.")
    assert "period" in retry_instruction("structure", "en", fragment).lower()
    dashed = (
        "Regulators published new compliance guidance for banks this week. "
        "The rule cuts reporting deadlines to five days — and requires updated documentation."
    )
    ok, reason = check_summary(dashed, "Banks face new compliance guidance")
    assert reason == "dash", reason
    choppy = (
        "Banks moved. Rates rose today now. "
        "The filing desk kept every paper the banks sent in this week and the week before that one."
    )
    ok, reason = check_summary(choppy, "Banks moved rates")
    assert reason == "rhythm", (reason, choppy)
    opposed = (
        "It's not a delay. It's a new filing rule for every bank that still reports on paper this quarter."
    )
    ok, reason = check_summary(opposed, "Banks face a filing change")
    assert reason == "antithesis", reason
    invented = (
        "Regulators published new compliance guidance for banks this week. "
        "The fine is 44000 dollars and the clock for the new reports starts now."
    )
    ok, reason = check_summary(
        invented,
        "Banks face new compliance guidance",
        excerpt="The rule covers filings and nothing in the note gives a fine.",
    )
    assert reason == "invented-number", reason
    stock = (
        "Regulators published new compliance guidance for banks this week. "
        "The rule will leverage the reports the banks already file each quarter."
    )
    ok, reason = check_summary(stock, "Banks face new compliance guidance")
    assert reason.startswith("banned-word"), reason
    assert "leverage" in reason
    assert "leverage" in retry_instruction(reason, "en").lower()
    company = (
        "EngineStands.com and Chapman Freeborn delivered a CFM56-3C engine from Lithuania to Johannesburg. "
        "The complete engine moved by road through Belgium and then by air to South Africa."
    )
    company_title = "EngineStands.com y Chapman Freeborn entregan un motor CFM56-3C"
    company_source = "EngineStands.com y Chapman Freeborn han coordinado la entrega de un motor CFM56-3C."
    ok, reason = check_summary(company, company_title, excerpt=company_source)
    assert ok, (reason, company)
    invented = company.replace("EngineStands.com", "secret-deals.com")
    ok, reason = check_summary(invented, company_title, excerpt=company_source)
    assert reason.startswith("url"), reason
    linked = company.replace("EngineStands.com", "https://enginestands.com")
    ok, reason = check_summary(linked, company_title, excerpt=company_source)
    assert reason == "url", reason
    breach = (
        "House and Senate lawmakers asked IDScan.net how it stores driver license scans "
        "after a breach exposed 153 million records. "
        "The same letter also went to Clear Secure, Intellicheck, and Persona Identities."
    )
    ok, reason = check_summary(
        breach,
        "Lawmakers Probe Data Security at ID Verification Firms",
        excerpt="the recent data breach at IDScan.net that exposed 153 million drivers licenses.",
    )
    assert ok, (reason, breach)
    from brief.article import finish_summary

    fixed = finish_summary(choppy, "Banks moved rates", "", "en")
    ok, reason = check_summary(fixed, "Banks moved rates")
    assert ok, (reason, fixed)
    dated = prepare_summary(
        "Lawmakers wrote on Nov. 23 and asked the firms to explain a breach of 153 million license scans.",
        "en",
    )
    assert "Nov." not in dated, dated
    assert len(SENTENCE_RE.findall(dated)) == 1, dated
    named = (
        "House lawmakers asked IDScan.net to explain the breach of 153 million license scans. "
        "Clear Secure got the same letter. ID.me got it too. "
        "The firms were told to limit how long they keep the scans."
    )
    named_source = "breach at IDScan.net and a letter to ID.me exposed 153 million drivers licenses."
    kept_name = finish_summary(
        named,
        "Lawmakers Probe Data Security at ID Verification Firms",
        named_source,
        "en",
    )
    assert "IDScan.net" in kept_name, kept_name
    assert "ID.me" in kept_name, kept_name
    assert "and net" not in kept_name, kept_name
    ok, reason = check_summary(
        kept_name,
        "Lawmakers Probe Data Security at ID Verification Firms",
        excerpt=named_source,
    )
    assert ok, (reason, kept_name)
    spaced = finish_summary(
        "Lawmakers asked IDScan. net about the breach of 153 million license scans and the retention policy.",
        "Lawmakers Probe Data Security at ID Verification Firms",
        named_source,
        "en",
    )
    assert "IDScan.net" in spaced, spaced
    spanish = (
        "Sanidad publicó la nueva regla de dispensación para los hospitales de referencia esta semana. "
        "El cambio acorta el plazo de los informes y deja el fármaco en la farmacia del centro."
    )
    ok, reason = check_summary(spanish, "Sanidad cambia la dispensación", excerpt="El plazo pasa a cinco días.")
    assert ok, reason
    run_orchestration()
    print("self-test ok")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Article summaries on this computer")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("setup", help="Install services, the model, and wake-on-LAN")
    sub.add_parser("start")
    sub.add_parser("stop")
    sub.add_parser("status")
    sub.add_parser("doctor", help="Check sleep, wake, and the router mapping")
    sub.add_parser("export-client", help="Write the folder you copy to your web servers")
    sub.add_parser("update-model", help="Show the vLLM models this computer serves")
    endpoints = sub.add_parser("endpoints", help="Manage partner endpoints")
    endpoint_commands = endpoints.add_subparsers(dest="action", required=True)
    endpoint_commands.add_parser("list")
    endpoint_add = endpoint_commands.add_parser("add")
    endpoint_add.add_argument("--name", required=True)
    endpoint_add.add_argument("--url", required=True)
    endpoint_add.add_argument("--token", required=True)
    endpoint_add.add_argument("--industry")
    endpoint_add.add_argument("--language")
    endpoint_remove = endpoint_commands.add_parser("remove")
    endpoint_remove.add_argument("--name", required=True)
    sub.add_parser("rotate-token", help="Issue a new token for your servers")
    sub.add_parser("stay-awake", help="Do not auto-sleep for the next 6 hours")
    sub.add_parser("allow-sleep")
    sub.add_parser("retry", help="Clear the cooldown and check the queue again")
    sub.add_parser("self-test")
    idle_parser = sub.add_parser("idle")
    idle_parser.add_argument("--check", action="store_true")
    sub.add_parser("serve")

    config_parser = sub.add_parser("config")
    config_parser.add_argument(
        "key",
        nargs="?",
        choices=("MODEL", "OCR_MODEL", "IDLE_MINUTES", "PORT", "ARTICLE_MAX_AGE_DAYS"),
    )
    config_parser.add_argument("value", nargs="?")

    call = sub.add_parser("call", help="Summarize through the local HTTPS API")
    call.add_argument("--text")
    call.add_argument("--file")
    call.add_argument("--url")
    call.add_argument("--title")

    args = parser.parse_args(argv)
    if args.command == "setup":
        cmd_setup(args)
    elif args.command == "start":
        cmd_start(args)
    elif args.command == "stop":
        cmd_stop(args)
    elif args.command == "status":
        cmd_status(args)
    elif args.command == "doctor":
        cmd_doctor(args)
    elif args.command == "export-client":
        cmd_export(args)
    elif args.command == "update-model":
        settings = config.load()
        print(f"Summaries use {settings.model} at {settings.vllm_url}")
        print(f"OCR uses {settings.ocr_model} at {settings.ocr_url}")
        print("The weights stay in the Hugging Face cache. This does not start a server.")
    elif args.command == "rotate-token":
        config.rotate_token()
        subprocess.run(["systemctl", "--user", "restart", "brief-api.service"], check=True)
        print("Token rotated. Run python3 -m brief export-client and update your servers.")
    elif args.command == "stay-awake":
        path = config.CONFIG_DIR / "stay-awake"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("manual\n", encoding="utf-8")
        print("Auto-sleep is paused for 6 hours.")
    elif args.command == "allow-sleep":
        (config.CONFIG_DIR / "stay-awake").unlink(missing_ok=True)
        print("Auto-sleep is allowed again.")
    elif args.command == "retry":
        from brief.queue import ask_retry

        ask_retry()
        print("Retry requested. The queue is checked again within a few seconds.")
    elif args.command == "self-test":
        cmd_self_test(args)
    elif args.command == "serve":
        from brief.server import serve

        serve()
    elif args.command == "idle":
        if args.check:
            idle.check(config.load() if config.config_path().exists() else config.ensure())
        else:
            idle.loop()
    elif args.command == "endpoints":
        from brief.queue import EndpointError, add_endpoint, load_config, remove_endpoint

        try:
            if args.action == "list":
                data = load_config()
                if not data["endpoints"]:
                    print("No endpoints configured")
                for item in data["endpoints"]:
                    extra = item["industry"] or "all industries"
                    print(f"{item['name']}  {item['base_url']}  {extra}")
            elif args.action == "add":
                add_endpoint(
                    args.name,
                    args.url,
                    args.token,
                    industry=args.industry,
                    language=args.language,
                )
                print(f"Saved endpoint {args.name}")
            elif args.action == "remove":
                remove_endpoint(args.name)
                print(f"Removed endpoint {args.name}")
        except EndpointError as exc:
            raise SystemExit(str(exc)) from exc
    elif args.command == "config":
        if args.key and args.value:
            config.update(args.key, args.value)
            subprocess.run(["systemctl", "--user", "restart", "brief-api.service"], check=False)
            print(f"{args.key} updated. If you changed PORT or the address, run export-client again.")
        else:
            settings = config.load()
            print(f"MODEL={settings.model}")
            print(f"OCR_MODEL={settings.ocr_model}")
            print(f"IDLE_MINUTES={settings.idle_minutes}")
            print(f"PORT={settings.port}")
            print(f"ARTICLE_MAX_AGE_DAYS={settings.article_max_age_days}")
            print("TOKEN is stored in ~/.config/brief/config.env")
    elif args.command == "call":
        cmd_call(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
