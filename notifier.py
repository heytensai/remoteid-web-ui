"""Notification dispatcher — routes events to configured targets.

Each target type has a directory at ``templates/notifications/<type>/``
containing Jinja2 templates for each event (``geozone_enter.j2``,
``new_unknown.j2``, ``new_known.j2``, ``new_trusted.j2``).
The rendered output is dispatched differently per type:

- **discord**: the template renders a JSON payload that is POSTed to the
  configured ``webhook_url``.
- **ntfy**: the template renders the plain-text message body. Metadata
  (title, priority, tags, click URL) is sent as ntfy HTTP headers.
- **teams**: the template renders an Adaptive Card JSON payload that is
  POSTed to the configured Incoming Webhook URL.
- **mqtt**: the template renders a JSON payload that is published to
  ``{topic_prefix}/{event}`` on the configured ``broker_url`` using a
  minimal publish-only MQTT 3.1.1 client (QoS 0). Optional username and
  password authenticate the connection.
"""

import base64
import http.client
import logging
import os
import secrets
import socket
import ssl
import struct
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Dict, List, Set
from urllib.parse import urlparse

from jinja2 import Environment, Template, TemplateError, Undefined

from config import FEET_PER_METER

logger = logging.getLogger(__name__)

TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), "templates", "notifications")

_jinja_env = Environment(keep_trailing_newline=True)
_jinja_env.filters["json_escape"] = lambda s: (
    s.replace("\\", "\\\\")
     .replace('"', '\\"')
     .replace("\n", "\\n")
     .replace("\r", "\\r")
     .replace("\t", "\\t")
)


def format_altitude(altitude, height, height_type=None, use_metric=True):
    """Render an altitude string like ``200ft AGL (4500ft MSL)``.

    Returns an empty string when neither altitude nor height is available.
    ``height_type`` (e.g. ``"agl"``) labels the height value; altitude is
    labeled ``MSL``.  When only one value is present it is rendered alone.
    """
    def render(value):
        if value is None or isinstance(value, Undefined):
            return None
        if use_metric:
            return f"{value:.0f}m"
        return f"{value * FEET_PER_METER:.0f}ft"

    height_display = render(height)
    altitude_display = render(altitude)
    if height_display is None and altitude_display is None:
        return ""
    parts = []
    if height_display is not None:
        label = (height_type or "AGL").upper() if height_type is not None else "AGL"
        parts.append(f"{height_display} {label}")
    if altitude_display is not None:
        parts.append(f"{altitude_display} MSL")
    if len(parts) == 2:
        return f"{parts[0]} ({parts[1]})"
    return parts[0]


_jinja_env.globals["format_altitude"] = format_altitude

VALID_EVENTS = ("geozone_enter", "geozone_exit", "new_unknown", "new_known",
                "new_trusted", "drone_proximity")

_NTFY_EVENT_HEADERS = {
    "geozone_enter": {
        "title": "Geozone Alert",
        "priority": 4,
        "tags": "warning,drone",
    },
    "geozone_exit": {
        "title": "Geozone Exit",
        "priority": 3,
        "tags": "drone",
    },
    "new_unknown": {
        "title": "Unknown Drone Detected",
        "priority": 4,
        "tags": "warning,drone",
    },
    "new_known": {
        "title": "Known Drone New Flight",
        "priority": 3,
        "tags": "drone",
    },
    "new_trusted": {
        "title": "Trusted Drone New Flight",
        "priority": 3,
        "tags": "white_check_mark,drone",
    },
    "drone_proximity": {
        "title": "Drone Proximity Alert",
        "priority": 4,
        "tags": "warning,drone",
    },
}


NOTIFIER_USER_AGENT = \
    "RemoteID-WebUI-Notifier/1.0 (+https://github.com/zmonkey/remoteid-web-ui)"


def _send_discord(webhook_url: str, payload: str):
    """POST a JSON payload to a Discord webhook URL."""
    data = payload.encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": NOTIFIER_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp_body = resp.read().decode("utf-8", errors="replace")
            logger.debug("Discord webhook response %s: %s", resp.status, resp_body)
            if not 200 <= resp.status < 300:
                logger.warning(
                    "Discord webhook returned %s: %s", resp.status, resp_body
                )
    except urllib.error.HTTPError as e:
        resp_body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        logger.warning(
            "Discord webhook HTTP %s (headers=%s): body=%s",
            e.code, dict(e.headers), resp_body,
        )
    except urllib.error.URLError as e:
        logger.warning("Discord webhook connection failed: %s", e.reason)


def _send_teams(webhook_url: str, payload: str, token: str = ""):
    """POST a JSON payload to a Microsoft Teams Incoming Webhook URL.

    Optionally sends a Bearer token for tenant-restricted webhooks.
    """
    data = payload.encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": NOTIFIER_USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp_body = resp.read().decode("utf-8", errors="replace")
            logger.debug("Teams webhook response %s: %s", resp.status, resp_body)
            if not 200 <= resp.status < 300:
                logger.warning(
                    "Teams webhook returned %s: %s", resp.status, resp_body,
                )
    except urllib.error.HTTPError as e:
        resp_body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        logger.warning(
            "Teams webhook HTTP %s (headers=%s): body=%s",
            e.code, dict(e.headers), resp_body,
        )
    except urllib.error.URLError as e:
        logger.warning("Teams webhook connection failed: %s", e.reason)


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that forces IPv4 to avoid Docker IPv6 issues."""

    def connect(self):
        host = self.host
        port = self.port or 443
        # Resolve to IPv4 only, bypassing IPv6
        addrs = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        if not addrs:
            raise OSError(f"DNS lookup for {host} returned no IPv4 addresses")
        err = None
        for family, socktype, proto, _, sockaddr in addrs:
            try:
                raw = socket.socket(family, socktype, proto)
                raw.settimeout(self.timeout)
                raw.connect(sockaddr)
                if self._tunnel_host:
                    self._tunnel()
                self.sock = self._context.wrap_socket(raw, server_hostname=host)
                return
            except OSError as exc:
                err = exc
                if raw:
                    raw.close()
        raise err or OSError(f"Could not connect to {host}:{port}")


class _IPv4HTTPHandler(urllib.request.HTTPSHandler):
    """HTTPS handler that forces IPv4 connections."""

    def https_open(self, req):
        return self.do_open(_IPv4HTTPSConnection, req)


def _send_ntfy(webhook_url: str, payload: str, token: str = "",  # pylint: disable=too-many-arguments,too-many-positional-arguments
               username: str = "", password: str = "",
               title: str = "", priority: int = 0,
               tags: str = "", click_url: str = ""):
    """POST a plain-text message to an ntfy publish URL.

    ``payload`` is the message body (plain text). Metadata is sent as
    ntfy HTTP headers: ``Title``, ``Priority``, ``Tags``, ``Click``.

    Supports two auth methods (mutually exclusive):
    - Bearer token: set ``token``
    - Basic auth: set ``username`` and ``password``
    """
    parsed = urlparse(webhook_url)
    logger.debug("ntfy target: %s://%s (scheme=%s, port=%s)",
                 parsed.scheme, parsed.hostname, parsed.scheme,
                 parsed.port or (443 if parsed.scheme == "https" else 80))

    # DNS resolution debug
    try:
        addrinfos = socket.getaddrinfo(
            parsed.hostname, parsed.port or 443,
            socket.AF_UNSPEC, socket.SOCK_STREAM,
        )
        family_names = {socket.AF_INET: "IPv4", socket.AF_INET6: "IPv6"}
        resolved = ", ".join(
            f"{family_names.get(ai[0], ai[0])}: {ai[4][0]}"
            for ai in addrinfos
        )
        logger.debug("ntfy DNS resolved %s -> %s", parsed.hostname, resolved)
    except socket.gaierror as e:
        logger.warning("ntfy DNS resolution failed for %s: %s", parsed.hostname, e)

    data = payload.encode("utf-8")
    headers = {
        "User-Agent": NOTIFIER_USER_AGENT,
    }
    if username:
        creds = base64.b64encode(f"{username}:{password}".encode()).decode()
        headers["Authorization"] = f"Basic {creds}"
    elif token:
        headers["Authorization"] = f"Bearer {token}"
    if title:
        headers["Title"] = title
    if priority:
        headers["Priority"] = str(priority)
    if tags:
        headers["Tags"] = tags
    if click_url:
        headers["Click"] = click_url
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers=headers,
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(_IPv4HTTPHandler)
        with opener.open(req, timeout=15) as resp:
            resp_body = resp.read().decode("utf-8", errors="replace")
            logger.debug("ntfy response %s: %s", resp.status, resp_body)
            if not 200 <= resp.status < 300:
                logger.warning(
                    "ntfy returned %s: %s", resp.status, resp_body,
                )
    except urllib.error.HTTPError as e:
        resp_body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        logger.warning(
            "ntfy HTTP %s (headers=%s): body=%s",
            e.code, dict(e.headers), resp_body,
        )
    except urllib.error.URLError as e:
        logger.warning("ntfy connection failed: %s", e.reason)
        _log_connection_debug(parsed)
    except OSError as e:
        logger.warning("ntfy socket error: %s (errno=%s)", e, e.errno)
        _log_connection_debug(parsed)


def _log_connection_debug(parsed):
    """Log diagnostics when ntfy connection fails."""
    logger.debug("ntfy diagnostics: Python %s, SSL %s",
                 sys.version.split()[0], ssl.OPENSSL_VERSION)
    logger.debug("ntfy diagnostics: URL=%s:%s, host=%s",
                 parsed.scheme, parsed.port or "default", parsed.hostname)
    # Try connecting manually to isolate the failure
    for family_name, family in [("IPv4", socket.AF_INET),
                                 ("IPv6", socket.AF_INET6)]:
        try:
            infos = socket.getaddrinfo(
                parsed.hostname, parsed.port or 443,
                family, socket.SOCK_STREAM,
            )
            for info in infos:
                sockaddr = info[4]
                sock = socket.socket(family, socket.SOCK_STREAM)
                sock.settimeout(5)
                try:
                    sock.connect(sockaddr)
                    logger.debug("ntfy diagnostics: %s %s connect OK",
                                 family_name, sockaddr[0])
                except OSError as e:
                    logger.debug("ntfy diagnostics: %s %s connect failed: %s",
                                 family_name, sockaddr[0], e)
                finally:
                    sock.close()
        except socket.gaierror:
            logger.debug("ntfy diagnostics: %s DNS failed", family_name)


def _mqtt_encode_string(s: str) -> bytes:
    """UTF-8 string with 2-byte big-endian length prefix (MQTT spec)."""
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b


def _mqtt_varint(n: int) -> bytes:
    """Encode a remaining-length value as an MQTT variable byte integer."""
    out = bytearray()
    while True:
        b, n = n % 128, n // 128
        if n:
            b |= 0x80
        out.append(b)
        if not n:
            return bytes(out)


def _mqtt_recv_exact(sock, n: int) -> bytes:
    """Read exactly ``n`` bytes from ``sock`` (handles short reads)."""
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise OSError("MQTT broker closed the connection")
        data += chunk
    return data


def _mqtt_topic(prefix: str, event: str) -> str:
    """Build the publish topic from a configurable prefix and the event name."""
    prefix = (prefix or "").strip().strip("/")
    return f"{prefix}/{event}" if prefix else event


def _send_mqtt(broker_url: str, payload: str, topic: str,
               username: str = "", password: str = ""):
    """Publish a message to an MQTT broker (publish-only, QoS 0).

    The minimal MQTT 3.1.1 client only implements the CONNECT/CONNACK,
    PUBLISH, and DISCONNECT packets — enough for fire-and-forget
    notifications. Supports unauthenticated brokers plus username/password
    auth, over plain TCP (``mqtt://``) or TLS (``mqtts://``).

    Errors are logged, never raised (notifications are best-effort). """
    parsed = urlparse(broker_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("mqtt", "mqtts"):
        logger.warning("Unsupported MQTT broker scheme %r for %r",
                       scheme, broker_url)
        return
    use_tls = scheme == "mqtts"
    host = parsed.hostname or "localhost"
    port = parsed.port or (8883 if use_tls else 1883)

    connect_flags = 0x02  # clean session
    if username:
        connect_flags |= 0x80
    if password:
        connect_flags |= 0x40
    client_id = f"remoteid-{secrets.token_hex(4)}"
    # Variable header: protocol name, protocol level, flags, keepalive (30s)
    variable_header = (
        _mqtt_encode_string("MQTT")
        + bytes([0x04, connect_flags])
        + struct.pack(">H", 30)
    )
    var_payload = _mqtt_encode_string(client_id)
    if username:
        var_payload += _mqtt_encode_string(username)
    if password:
        var_payload += _mqtt_encode_string(password)
    connect_body = variable_header + var_payload
    connect_packet = (
        b"\x10" + _mqtt_varint(len(connect_body)) + connect_body
    )

    publish_body = _mqtt_encode_string(topic) + payload.encode("utf-8")
    publish_packet = b"\x30" + _mqtt_varint(len(publish_body)) + publish_body

    raw = None
    sock = None
    try:
        raw = socket.create_connection((host, port), timeout=15)
        sock = raw
        if use_tls:
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw, server_hostname=host)

        sock.sendall(connect_packet)
        connack = _mqtt_recv_exact(sock, 4)
        if connack[0] != 0x20 or connack[1] != 0x02:
            logger.warning("MQTT broker %s sent an unexpected CONNACK: %r",
                           broker_url, connack)
            return
        if connack[3] != 0:
            logger.warning("MQTT broker %s rejected connection (return code %d)",
                           broker_url, connack[3])
            return

        sock.sendall(publish_packet)
        sock.sendall(b"\xe0\x00")  # DISCONNECT
        logger.debug("Published %d bytes to MQTT topic %r via %s",
                     len(payload), topic, broker_url)
    except (OSError, ValueError, struct.error, ssl.SSLError) as e:
        logger.warning("MQTT publish to %s failed: %s", broker_url, e)
    finally:
        if sock is not None:
            sock.close()
        elif raw is not None:
            raw.close()


class NotifierService:
    """Loads notification templates and dispatches events to all configured targets."""

    def __init__(
        self,
        notifications: List,
        server_url: str,
        url_prefix: str = "",
    ):
        base = server_url.rstrip("/")
        prefix = url_prefix.rstrip("/")
        self._server_url = base + prefix
        self._targets: List[Dict] = []
        self._templates: Dict[str, Template] = {}
        self._template_mtimes: Dict[str, float] = {}
        self._template_paths: Dict[str, str] = {}
        self._warned_missing_templates: Set[str] = set()
        self._load_templates()

        for nt in notifications:
            target_type = nt.type
            for event in nt.events:
                key = f"{target_type}/{event}"
                if key not in self._templates:
                    logger.warning(
                        "No template for %s (target %r), skipping",
                        key, nt.name,
                    )
                    continue
            self._targets.append(nt)
            logger.info(
                "Registered notifier %r (type=%s, events=%s)",
                nt.name, nt.type, nt.events,
            )

        if not self._targets:
            logger.info("No notification targets configured — notifications disabled")

    def has_targets(self) -> bool:
        """Return True if any notification targets are configured."""
        return bool(self._targets)

    def _load_templates(self):
        """Walk ``templates/notifications/<type>/<event>.j2`` and load each."""
        if not os.path.isdir(TEMPLATE_DIR):
            logger.warning("Notification template directory not found: %s", TEMPLATE_DIR)
            return
        for type_name in os.listdir(TEMPLATE_DIR):
            type_dir = os.path.join(TEMPLATE_DIR, type_name)
            if not os.path.isdir(type_dir):
                continue
            for fname in os.listdir(type_dir):
                if not fname.endswith(".j2"):
                    continue
                event_name = fname[:-3]  # strip ".j2"
                if event_name not in VALID_EVENTS:
                    logger.warning("Unknown event template %s/%s, skipping", type_name, fname)
                    continue
                fpath = os.path.join(type_dir, fname)
                try:
                    with open(fpath, encoding="utf-8") as fh:
                        src = fh.read()
                    self._templates[f"{type_name}/{event_name}"] = _jinja_env.from_string(src)
                    self._template_paths[f"{type_name}/{event_name}"] = fpath
                    self._template_mtimes[f"{type_name}/{event_name}"] = os.path.getmtime(fpath)
                    logger.debug("Loaded template %s", fpath)
                except OSError as e:
                    logger.warning("Failed to read template %s: %s", fpath, e)
                except TemplateError as e:
                    logger.warning("Invalid template %s: %s", fpath, e)

    def _refresh_template_if_changed(self, key: str):
        """Reload template from disk if the file's mtime has changed."""
        fpath = self._template_paths.get(key)
        if not fpath:
            return
        try:
            mtime = os.path.getmtime(fpath)
        except OSError:
            return
        cached = self._template_mtimes.get(key)
        if cached is not None and mtime <= cached:
            return
        try:
            with open(fpath, encoding="utf-8") as fh:
                src = fh.read()
            self._templates[key] = _jinja_env.from_string(src)
            self._template_mtimes[key] = mtime
            logger.info("Reloaded template %s (mtime changed)", fpath)
        except (OSError, TemplateError) as e:
            logger.warning("Failed to reload template %s: %s", fpath, e)

    def _warn_missing_template(self, key: str, event: str, target_name: str) -> None:
        """Warn once per type/event key that a template is unavailable.

        A missing template must never be a silent failure again (#196):
        templates that failed to load at startup used to be skipped at
        dispatch time with no log, so alerts vanished without a trace.
        Warning once per key keeps repeated events from spamming the log.
        """
        if key in self._warned_missing_templates:
            return
        self._warned_missing_templates.add(key)
        logger.warning(
            "Missing template for %s — event %s will not be delivered "
            "to target %r; check startup logs for 'Invalid template' warnings",
            key, event, target_name,
        )

    def dispatch(self, event: str, **ctx):
        """Dispatch an event to all configured targets that listen for it.

        ``event`` is one of :data:`VALID_EVENTS`.
        Extra keyword arguments are passed to the template context.

        Templates are cached in memory and automatically reloaded from
        disk when their file modification time changes.
        """
        ctx.setdefault("server_url", self._server_url)
        ctx.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
        ctx.setdefault("flight_url", None)

        # Build a deep-link URL so notification recipients click through
        # to the relevant flight, not just the dashboard root (#182).
        # &live=true opens in Live mode so the drone updates in real-time.
        if "session_id" in ctx:
            ctx["flight_url"] = f"{self._server_url}?session={ctx['session_id']}&live=true"
        elif "uas_id" in ctx:
            ctx["flight_url"] = f"{self._server_url}?uas={ctx['uas_id']}&live=true"
        elif "uas_id_a" in ctx:
            ctx["flight_url"] = f"{self._server_url}?uas={ctx['uas_id_a']}&live=true"

        for nt in self._targets:
            if not nt.enabled:
                continue
            if event not in nt.events:
                continue
            key = f"{nt.type}/{event}"
            self._refresh_template_if_changed(key)
            template = self._templates.get(key)
            if template is None:
                self._warn_missing_template(key, event, nt.name)
                continue

            try:
                if nt.type == "discord":
                    payload = template.render(**ctx)
                    logger.debug("Discord payload for %s: %s", nt.name, payload)
                    _send_discord(nt.webhook_url, payload)
                    logger.info("Sent %s notification via %s (%s)", event, nt.type, nt.name)
                elif nt.type == "ntfy":
                    payload = template.render(**ctx)
                    ntfy_headers = dict(_NTFY_EVENT_HEADERS.get(event, {}))
                    if ctx.get("flight_url"):
                        ntfy_headers["click_url"] = ctx["flight_url"]
                    elif ctx.get("server_url"):
                        ntfy_headers["click_url"] = ctx["server_url"]
                    logger.debug("ntfy payload for %s: %s", nt.name, payload)
                    _send_ntfy(nt.webhook_url, payload, token=nt.token,
                               username=nt.username, password=nt.password,
                               **ntfy_headers)
                    logger.info("Sent %s notification via %s (%s)", event, nt.type, nt.name)
                elif nt.type == "teams":
                    payload = template.render(**ctx)
                    logger.debug("Teams payload for %s: %s", nt.name, payload)
                    _send_teams(nt.webhook_url, payload, token=nt.token)
                    logger.info("Sent %s notification via %s (%s)", event, nt.type, nt.name)
                elif nt.type == "mqtt":
                    payload = template.render(**ctx)
                    topic = _mqtt_topic(nt.topic_prefix, event)
                    logger.debug("MQTT payload for %s: %s", nt.name, payload)
                    _send_mqtt(nt.broker_url, payload, topic,
                               username=nt.username, password=nt.password)
                    logger.info("Sent %s notification via %s (%s)", event, nt.type, nt.name)
                else:
                    logger.warning("Unknown notification type %r for target %r", nt.type, nt.name)
            except TemplateError as e:
                logger.warning("Template rendering failed for %s/%s: %s", nt.type, event, e)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception("Notification dispatch failed for %s/%s", nt.type, event)
