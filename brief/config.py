"""Settings live in the home folder, not on the Data disk."""

import os
import secrets
import subprocess
from dataclasses import dataclass
from pathlib import Path


CONFIG_DIR = Path.home() / ".config" / "brief"
ROOT = Path(__file__).resolve().parents[1]
LOCAL_PORT = 8788


def config_path():
    return CONFIG_DIR / "config.env"


def cert_path():
    return CONFIG_DIR / "cert.pem"


def key_path():
    return CONFIG_DIR / "key.pem"


def _parse(text):
    data = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value.strip()
    return data


def _save(data):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)
    lines = [
        f"MODEL={data['MODEL']}",
        f"OCR_MODEL={data['OCR_MODEL']}",
        f"IDLE_MINUTES={data['IDLE_MINUTES']}",
        f"PORT={data['PORT']}",
        f"VLLM_URL={data['VLLM_URL']}",
        f"OCR_URL={data['OCR_URL']}",
        f"ARTICLE_MAX_AGE_DAYS={data['ARTICLE_MAX_AGE_DAYS']}",
        f"TOKEN={data['TOKEN']}",
        "",
    ]
    path = config_path()
    path.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(path, 0o600)


def lan_facts():
    """Return interface, LAN address, and MAC for the default route."""
    out = subprocess.check_output(["ip", "route", "get", "1.1.1.1"], text=True)
    parts = out.split()
    iface = parts[parts.index("dev") + 1]
    ip = parts[parts.index("src") + 1]
    mac = Path(f"/sys/class/net/{iface}/address").read_text(encoding="utf-8").strip()
    return iface, ip, mac


def ensure_cert():
    cert = cert_path()
    key = key_path()
    if cert.exists() and key.exists():
        return
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-sha256",
            "-days",
            "1825",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-subj",
            "/CN=brief",
            "-addext",
            "subjectAltName=DNS:brief,IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    os.chmod(key, 0o600)
    os.chmod(cert, 0o644)


@dataclass
class Settings:
    model: str
    ocr_model: str
    idle_minutes: int
    port: int
    local_port: int
    vllm_url: str
    ocr_url: str
    token: str
    article_max_age_days: int
    iface: str
    lan_ip: str
    mac: str


def _settings_from(data):
    iface, ip, mac = lan_facts()
    minutes = int(data.get("IDLE_MINUTES", "15"))
    return Settings(
        model=data.get("MODEL", "inkling-2-mini"),
        ocr_model=data.get("OCR_MODEL", "glm-ocr"),
        idle_minutes=max(5, minutes),
        port=int(data["PORT"]),
        local_port=LOCAL_PORT,
        vllm_url=data.get("VLLM_URL", "http://127.0.0.1:8090/v1").rstrip("/"),
        ocr_url=data.get("OCR_URL", "http://127.0.0.1:8001/v1").rstrip("/"),
        token=data["TOKEN"],
        article_max_age_days=max(1, int(data.get("ARTICLE_MAX_AGE_DAYS", "3"))),
        iface=iface,
        lan_ip=ip,
        mac=mac,
    )


def ensure():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)
    path = config_path()
    data = _parse(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not data.get("TOKEN"):
        data["TOKEN"] = secrets.token_urlsafe(32)
    if not data.get("PORT"):
        data["PORT"] = str(secrets.randbelow(25000) + 20000)
    data.setdefault("MODEL", "inkling-2-mini")
    data.setdefault("OCR_MODEL", "glm-ocr")
    data.setdefault("IDLE_MINUTES", "15")
    data.setdefault("VLLM_URL", "http://127.0.0.1:8090/v1")
    data.setdefault("OCR_URL", "http://127.0.0.1:8001/v1")
    data.setdefault("ARTICLE_MAX_AGE_DAYS", "3")
    data["IDLE_MINUTES"] = str(max(5, int(data["IDLE_MINUTES"])))
    data["ARTICLE_MAX_AGE_DAYS"] = str(max(1, int(data["ARTICLE_MAX_AGE_DAYS"])))
    _save(data)
    ensure_cert()
    return _settings_from(data)


def load():
    path = config_path()
    if not path.exists():
        raise SystemExit("Run python3 -m brief setup first")
    return _settings_from(_parse(path.read_text(encoding="utf-8")))


def update(key, value):
    allowed = {"MODEL": str, "OCR_MODEL": str, "IDLE_MINUTES": str, "PORT": str, "ARTICLE_MAX_AGE_DAYS": str}
    if key not in allowed:
        raise SystemExit(
            f"Unknown setting {key}. Use MODEL, OCR_MODEL, IDLE_MINUTES, PORT, or ARTICLE_MAX_AGE_DAYS."
        )
    data = _parse(config_path().read_text(encoding="utf-8"))
    if key == "IDLE_MINUTES":
        value = str(max(5, int(value)))
    if key == "ARTICLE_MAX_AGE_DAYS":
        value = str(max(1, int(value)))
    if key == "PORT":
        port = int(value)
        if not 1024 < port < 65535:
            raise SystemExit("PORT must be between 1025 and 65534")
        value = str(port)
    data[key] = value
    _save(data)
    return _settings_from(data)


def rotate_token():
    data = _parse(config_path().read_text(encoding="utf-8"))
    data["TOKEN"] = secrets.token_urlsafe(32)
    _save(data)
    return _settings_from(data)
