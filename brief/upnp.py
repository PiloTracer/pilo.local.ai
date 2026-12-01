"""Ask the home router to forward this computer's summary port.

The mapping lives on the router, so it stays in place while this computer sleeps.
"""

import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


SEARCH = (
    "M-SEARCH * HTTP/1.1\r\n"
    "HOST: 239.255.255.250:1900\r\n"
    'MAN: "ssdp:discover"\r\n'
    "MX: 2\r\n"
    "ST: {target}\r\n"
    "\r\n"
)


class Gateway:
    def __init__(self, control_url, service_urn):
        self.control_url = control_url
        self.service_urn = service_urn


def _local_name(tag):
    return tag.rsplit("}", 1)[-1]


def _discover_locations(timeout=3):
    targets = (
        "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
        "urn:schemas-upnp-org:service:WANIPConnection:1",
        "urn:schemas-upnp-org:service:WANPPPConnection:1",
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(1)
    try:
        sock.bind(("", 0))
        for target in targets:
            sock.sendto(SEARCH.format(target=target).encode("ascii"), ("239.255.255.250", 1900))
        found = []
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, _addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            for line in data.decode("utf-8", "replace").splitlines():
                if line.lower().startswith("location:"):
                    location = line.split(":", 1)[1].strip()
                    if location not in found:
                        found.append(location)
        return found
    finally:
        sock.close()


def _gateway_from_xml(location, xml_bytes):
    root = ET.fromstring(xml_bytes)
    for element in root.iter():
        if _local_name(element.tag) != "service":
            continue
        fields = {_local_name(child.tag): (child.text or "").strip() for child in list(element)}
        service_type = fields.get("serviceType", "")
        if "WANIPConnection" not in service_type and "WANPPPConnection" not in service_type:
            continue
        control = fields.get("controlURL", "")
        if not control:
            continue
        return Gateway(urllib.parse.urljoin(location, control), service_type)
    return None


def find_gateway():
    errors = []
    for location in _discover_locations():
        try:
            with urllib.request.urlopen(location, timeout=4) as response:
                xml_bytes = response.read(1_000_000)
        except Exception as exc:
            errors.append(str(exc))
            continue
        try:
            gateway = _gateway_from_xml(location, xml_bytes)
        except ET.ParseError as exc:
            errors.append(str(exc))
            continue
        if gateway:
            return gateway, ""
    if not errors:
        return None, "The router did not answer a UPnP search. Port mapping is probably turned off."
    return None, "Could not read the router's UPnP description."


def _soap(gateway, action, body):
    envelope = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        f'<u:{action} xmlns:u="{gateway.service_urn}">{body}</u:{action}>'
        "</s:Body></s:Envelope>"
    )
    request = urllib.request.Request(
        gateway.control_url,
        data=envelope.encode("utf-8"),
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{gateway.service_urn}#{action}"',
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            payload = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(detail[:400] or f"HTTP {exc.code}") from exc
    return ET.fromstring(payload)


def _text(root, name):
    for element in root.iter():
        if _local_name(element.tag) == name and element.text:
            return element.text.strip()
    return ""


def external_ip(gateway):
    root = _soap(gateway, "GetExternalIPAddress", "")
    return _text(root, "NewExternalIPAddress")


def _add(gateway, protocol, external_port, internal_port, internal_ip, description):
    body = (
        "<NewRemoteHost></NewRemoteHost>"
        f"<NewExternalPort>{external_port}</NewExternalPort>"
        f"<NewProtocol>{protocol}</NewProtocol>"
        f"<NewInternalPort>{internal_port}</NewInternalPort>"
        f"<NewInternalClient>{internal_ip}</NewInternalClient>"
        "<NewEnabled>1</NewEnabled>"
        f"<NewPortMappingDescription>{description}</NewPortMappingDescription>"
        "<NewLeaseDuration>0</NewLeaseDuration>"
    )
    _soap(gateway, "AddPortMapping", body)


def _delete(gateway, protocol, external_port):
    body = (
        "<NewRemoteHost></NewRemoteHost>"
        f"<NewExternalPort>{external_port}</NewExternalPort>"
        f"<NewProtocol>{protocol}</NewProtocol>"
    )
    _soap(gateway, "DeletePortMapping", body)


def _mapped_client(gateway, protocol, external_port):
    body = (
        "<NewRemoteHost></NewRemoteHost>"
        f"<NewExternalPort>{external_port}</NewExternalPort>"
        f"<NewProtocol>{protocol}</NewProtocol>"
    )
    try:
        root = _soap(gateway, "GetSpecificPortMappingEntry", body)
    except RuntimeError:
        return ""
    return _text(root, "NewInternalClient")


def ensure_mapping(port, internal_ip):
    gateway, error = find_gateway()
    if not gateway:
        return False, error
    try:
        wan = external_ip(gateway)
    except Exception as exc:
        wan = ""
        error = str(exc)
    try:
        _add(gateway, "TCP", port, port, internal_ip, "brief")
        _add(gateway, "UDP", 9, 9, internal_ip, "brief-wol")
    except Exception as exc:
        return False, f"The router refused the port mapping: {exc}"
    message = f"TCP {port} and UDP 9 forward to {internal_ip}"
    if wan:
        message += f". The router says its public address is {wan}"
    if error:
        message += f". {error}"
    return True, message


def mapping_status(port, internal_ip):
    gateway, error = find_gateway()
    if not gateway:
        return False, error, ""
    try:
        wan = external_ip(gateway)
    except Exception:
        wan = ""
    client = _mapped_client(gateway, "TCP", port)
    if client == internal_ip:
        return True, f"TCP {port} forwards to {internal_ip}", wan
    if client:
        return False, f"TCP {port} forwards to {client}, not this computer", wan
    return False, f"TCP {port} is not mapped on the router", wan


def delete_mapping(port):
    gateway, error = find_gateway()
    if not gateway:
        return False, error
    try:
        _delete(gateway, "TCP", port)
        _delete(gateway, "UDP", 9)
    except Exception as exc:
        return False, str(exc)
    return True, "Removed the router port mappings"
