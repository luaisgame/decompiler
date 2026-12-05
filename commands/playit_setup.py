"""playit.gg tunnel + Cloudflare DNS automation for the MC panel.

Creating a server can optionally stand up a playit tunnel and wire a
subdomain of luau.online / luaisgame.com to it, fully automatic:

  * playit tunnel  - the local agent's key (read-only, from
                     C:\\ProgramData\\playit_gg\\playit.toml) lists tunnels;
                     a web-session key (Bearer auth, obtained once via
                     /login/signin) creates and deletes them.
  * Cloudflare DNS - one SRV record (carries the playit port so players
                     type just the domain) plus one CNAME record (DNS-only)
                     pointing at the tunnel's auto-domain.

Credentials are DPAPI-encrypted for the Windows account running the bot and
live next to bot.py, never in this repo:
  cloudflare_token.dpapi      - Cloudflare API token
  playit_session.dpapi        - playit.gg web session key
  playit_credentials.dpapi    - Playit email/password for session refresh
Legacy plaintext token files are encrypted and removed when first read.

Per-server state is stored in <server>/.playit (JSON):
  {"tunnel_id", "auto_domain", "port", "domain", "subdomain", "address",
   "srv_record_id", "cname_record_id"}
"""

import base64
import ctypes
import json
import os
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request

from . import core


PLAYIT_API = "https://api.playit.gg"
CF_API = "https://api.cloudflare.com/client/v4"

PLAYIT_AGENT_SECRET_FILE = r"C:\ProgramData\playit_gg\playit.toml"
PLAYIT_CREDENTIALS_FILE = "playit_credentials.dpapi"
PLAYIT_SESSION_FILE = "playit_session.dpapi"
CF_TOKEN_FILE = "cloudflare_token.dpapi"
_PLAYIT_CREDENTIALS_LOCK = threading.RLock()
_PLAYIT_DATA_LOCK = threading.RLock()
_PLAYIT_SESSION_EXPIRED = {"AuthRequired", "SessionExpired", "InvalidToken", "NoLongerValid"}
_PLAYIT_CACHE_TTL = 20
_PLAYIT_RUNDATA_CACHE = {"at": 0.0, "data": None}
_PLAYIT_TUNNELS_CACHE = {"at": 0.0, "data": None}

CF_ZONES = {
    "luau.online": "3bd9bbb14d8e10173a5d305d18896540",
    "luaisgame.com": "a3eaab55c0f5775741491e1883e22e22",
}


class TunnelError(Exception):
    """A tunnel setup/teardown failure, safe to show to the panel."""


def _dpapi_transform(data, protect):
    """Protect/unprotect bytes with Windows DPAPI for the current bot account."""
    if os.name != "nt":
        raise TunnelError("DPAPI credential storage is only available on Windows")
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(wintypes.BYTE)),
        ]

    source_buffer = ctypes.create_string_buffer(data)
    source = DataBlob(
        len(data),
        ctypes.cast(source_buffer, ctypes.POINTER(wintypes.BYTE)),
    )
    result = DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN

    if protect:
        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(DataBlob), wintypes.LPCWSTR,
            ctypes.POINTER(DataBlob), wintypes.LPVOID, wintypes.LPVOID,
            wintypes.DWORD, ctypes.POINTER(DataBlob),
        ]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        ok = crypt32.CryptProtectData(
            ctypes.byref(source), "playit credentials", None, None, None,
            flags, ctypes.byref(result),
        )
        description = None
    else:
        description = wintypes.LPWSTR()
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(DataBlob), ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(DataBlob), wintypes.LPVOID, wintypes.LPVOID,
            wintypes.DWORD, ctypes.POINTER(DataBlob),
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source), ctypes.byref(description), None, None, None,
            flags, ctypes.byref(result),
        )

    if not ok:
        error = ctypes.get_last_error()
        raise OSError(error, "Windows DPAPI operation failed")
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL
        kernel32.LocalFree(ctypes.cast(result.pbData, wintypes.HLOCAL))
        if description:
            kernel32.LocalFree(ctypes.cast(description, wintypes.HLOCAL))


def _write_dpapi_json(filename, value):
    path = os.path.join(core.BASE_DIR, filename)
    encrypted = _dpapi_transform(
        json.dumps(value, separators=(",", ":")).encode("utf-8"), True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="ascii") as fh:
        fh.write(base64.b64encode(encrypted).decode("ascii"))
    os.replace(tmp, path)


def _read_dpapi_json(filename):
    path = os.path.join(core.BASE_DIR, filename)
    try:
        with open(path, "r", encoding="ascii") as fh:
            encrypted = base64.b64decode(fh.read().strip(), validate=True)
        value = json.loads(_dpapi_transform(encrypted, False).decode("utf-8"))
        return value if isinstance(value, dict) else None
    except Exception:
        return None


def save_playit_credentials(email, password):
    """Persist Playit credentials encrypted for the Windows account running the bot."""
    email = str(email or "").strip()
    password = str(password or "")
    if not email or not password:
        raise TunnelError("Both Playit email and password are required")
    _write_dpapi_json(PLAYIT_CREDENTIALS_FILE, {
        "email": email,
        "password": password,
    })


def _load_playit_credentials():
    encrypted = _read_dpapi_json(PLAYIT_CREDENTIALS_FILE)
    if encrypted and encrypted.get("email") and encrypted.get("password"):
        return encrypted
    email = os.environ.get("PLAYIT_EMAIL", "").strip()
    password = os.environ.get("PLAYIT_PASSWORD", "")
    if email and password:
        return {"email": email, "password": password}
    return None


# ---------------------------------------------------------------------------
# small HTTP helper
# ---------------------------------------------------------------------------

def _http_json(url, method="POST", payload=None, headers=None, timeout=30):
    req = urllib.request.Request(url, method=method)
    if payload is not None:
        req.data = json.dumps(payload).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8"))
        except Exception:
            raise TunnelError(f"HTTP {exc.code} from {url}")


def _playit_agent_secret():
    """Read the local playit agent's (read-only) secret key."""
    env = os.environ.get("PLAYIT_SECRET_KEY", "").strip()
    if env:
        return env
    try:
        with open(PLAYIT_AGENT_SECRET_FILE, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("secret_key"):
                    value = line.split("=", 1)[1].strip().strip('"')
                    if value:
                        return value
    except OSError:
        pass
    return ""


def _read_playit_session():
    encrypted = _read_dpapi_json(PLAYIT_SESSION_FILE)
    if encrypted and encrypted.get("session_key"):
        return str(encrypted["session_key"])

    # Migrate the legacy plaintext token created by older deployments.
    legacy_path = os.path.join(core.BASE_DIR, "playit_session.txt")
    try:
        with open(legacy_path, "r", encoding="utf-8") as fh:
            session = fh.read().strip()
        if session and os.name == "nt":
            try:
                _write_dpapi_json(PLAYIT_SESSION_FILE, {"session_key": session})
                os.remove(legacy_path)
            except Exception as exc:
                print(f"[TUNNEL] Could not migrate legacy Playit session to DPAPI: {exc}")
        return session
    except OSError:
        return os.environ.get("PLAYIT_SESSION", "").strip()


def _save_playit_session(session):
    session = str(session or "").strip()
    if not session:
        raise TunnelError("Playit returned an empty session")
    _write_dpapi_json(PLAYIT_SESSION_FILE, {"session_key": session})
    legacy_path = os.path.join(core.BASE_DIR, "playit_session.txt")
    try:
        os.remove(legacy_path)
    except OSError:
        pass


def _refresh_playit_session(expired_session=None):
    """Re-authenticate only when needed; never persist the password in plaintext."""
    with _PLAYIT_CREDENTIALS_LOCK:
        current = _read_playit_session()
        if current and expired_session and current != expired_session:
            return current

        credentials = _load_playit_credentials()
        if not credentials:
            raise TunnelError(
                "Playit session expired and no encrypted credentials are configured")
        response = _http_json(
            PLAYIT_API + "/login/signin",
            payload={
                "email": credentials["email"],
                "password": credentials["password"],
            },
        )
        if response.get("status") != "success":
            details = response.get("data", {}) or {}
            message = details.get("message") or details.get("type") or "login failed"
            raise TunnelError(f"Playit re-authentication failed: {message}")
        data = response.get("data", {}) or {}
        session = data.get("session_key")
        if not session:
            raise TunnelError("Playit login did not return a session key")
        if (data.get("auth") or {}).get("read_only"):
            raise TunnelError("Playit account session is read-only")
        _save_playit_session(session)
        print("[TUNNEL] Refreshed Playit session using encrypted credentials.")
        return session


def _playit_session():
    """Return a live web session, re-authenticating if none is stored."""
    session = _read_playit_session()
    return session or _refresh_playit_session()


# ---------------------------------------------------------------------------
# playit.gg
# ---------------------------------------------------------------------------

def _playit(path, payload=None, auth=None, _retry_auth=True):
    if auth is None:
        secret = _playit_agent_secret()
        if not secret:
            raise TunnelError("No playit agent secret key found on this machine")
        auth = f"Agent-Key {secret}"
    data = _http_json(PLAYIT_API + path, payload=payload or {}, headers={"Authorization": auth})
    if data.get("status") == "error":
        inner = data.get("data", {}) or {}
        message = inner.get("message") or inner.get("type") or str(data)
        if (
            _retry_auth
            and auth.lower().startswith("bearer ")
            and (message in _PLAYIT_SESSION_EXPIRED or inner.get("type") == "auth")
        ):
            expired_session = auth[7:].strip()
            refreshed = _refresh_playit_session(expired_session)
            return _playit(
                path, payload=payload, auth=f"Bearer {refreshed}", _retry_auth=False)
        raise TunnelError(f"playit: {message}")
    if data.get("status") == "fail":
        raise TunnelError(f"playit: {data.get('error', data)}")
    return data.get("data", data)


def _invalidate_playit_cache():
    with _PLAYIT_DATA_LOCK:
        _PLAYIT_RUNDATA_CACHE.update(at=0.0, data=None)
        _PLAYIT_TUNNELS_CACHE.update(at=0.0, data=None)


def playit_agent_data(force=False):
    """Cached rundata avoids hitting Playit's rate-limited endpoint repeatedly."""
    with _PLAYIT_DATA_LOCK:
        now = time.monotonic()
        cached = _PLAYIT_RUNDATA_CACHE
        if not force and cached["data"] is not None and now - cached["at"] < _PLAYIT_CACHE_TTL:
            return cached["data"]
        data = _playit("/v1/agents/rundata")
        _PLAYIT_RUNDATA_CACHE.update(at=now, data=data)
        return data


def playit_list_tunnels(force=False):
    """All tunnels the local agent's account can see (agent key, read-only)."""
    with _PLAYIT_DATA_LOCK:
        now = time.monotonic()
        cached = _PLAYIT_TUNNELS_CACHE
        if not force and cached["data"] is not None and now - cached["at"] < _PLAYIT_CACHE_TTL:
            return cached["data"]
        data = _playit("/v1/tunnels/list")
        tunnels = data.get("tunnels", []) if isinstance(data, dict) else []
        _PLAYIT_TUNNELS_CACHE.update(at=now, data=tunnels)
        return tunnels


def _normalize_playit_name(name, allow_short=False):
    safe_name = unicodedata.normalize("NFKD", str(name or ""))
    safe_name = safe_name.encode("ascii", "ignore").decode("ascii")
    safe_name = re.sub(r"[^A-Za-z0-9 _-]", "-", safe_name).strip()[:60]
    if len(safe_name) < 3:
        if allow_short:
            return (safe_name + "-mc")[:60]
        raise TunnelError("Playit tunnel names must be at least 3 ASCII characters")
    return safe_name


def playit_rename_tunnel(tunnel_id, name):
    """Rename a tunnel in the Playit account."""
    session = _playit_session()
    if not session:
        raise TunnelError("No Playit session is available")
    safe_name = _normalize_playit_name(name)
    _playit(
        "/tunnels/rename",
        payload={"tunnel_id": str(tunnel_id), "name": safe_name},
        auth=f"Bearer {session}",
    )
    _invalidate_playit_cache()
    return safe_name


def playit_create_tunnel(name, local_port):
    """Create a minecraft-java tunnel -> 127.0.0.1:<local_port>. Returns tunnel id."""
    session = _playit_session()
    if not session:
        raise TunnelError("No Playit session is available")
    data = playit_agent_data()
    agent_id = data.get("agent_id")
    if not agent_id:
        raise TunnelError("playit agent id not found")
    safe_name = _normalize_playit_name(name, allow_short=True)
    payload = {
        "name": safe_name,
        "protocol": {"type": "raw-ports", "details": {
            "port_type": "tcp", "port_count": 1, "software_description": "Minecraft"}},
        "origin": {"type": "agent", "data": {
            "agent_id": agent_id,
            "config": {"fields": [
                {"name": "local_ip", "value": "127.0.0.1"},
                {"name": "local_port", "value": str(int(local_port))},
            ]},
        }},
        "endpoint": {"type": "region", "details": {"region": "global", "port": None}},
        "enabled": True,
    }
    data = _playit("/v1/tunnels/create", payload=payload, auth=f"Bearer {session}")
    _invalidate_playit_cache()
    tunnel_id = data.get("id")
    if not tunnel_id:
        raise TunnelError("playit did not return a tunnel id")
    return tunnel_id


def playit_delete_tunnel(tunnel_id):
    session = _playit_session()
    if not session:
        raise TunnelError("No Playit session is available")
    try:
        _playit("/tunnels/delete", payload={"tunnel_id": tunnel_id}, auth=f"Bearer {session}")
        _invalidate_playit_cache()
    except TunnelError as exc:
        if "TunnelNotFound" in str(exc):
            return
        raise


def playit_tunnel_allocation(tunnel_id):
    """(auto_domain, port) once playit has allocated the tunnel, else (None, None)."""
    for tunnel in playit_list_tunnels(force=True):
        if tunnel.get("id") != tunnel_id:
            continue
        auto_domain, port = _tunnel_allocation(tunnel)
        if auto_domain or port:
            return auto_domain, port
    return None, None


def _tunnel_allocation(tunnel):
    for allocation in tunnel.get("public_allocations", []) or []:
        if allocation.get("type") == "PortAllocation":
            details = allocation.get("details", {}) or {}
            return details.get("auto_domain"), details.get("port")
    return None, None


def _tunnel_origin(tunnel):
    origin = tunnel.get("origin", {}) or {}
    details = origin.get("details", {}) or origin.get("data", {}) or {}
    config = (
        details.get("config_data")
        or details.get("config")
        or tunnel.get("agent_config")
        or {}
    )
    fields = config.get("fields", []) if isinstance(config, dict) else []
    values = {
        str(field.get("name")): str(field.get("value"))
        for field in fields
        if isinstance(field, dict) and field.get("name") is not None
    }
    return details.get("agent_id") or values.get("agent_id"), values.get("local_port")


def _tunnel_hostnames(tunnel):
    hosts = set()
    for address in tunnel.get("connect_addresses", []) or []:
        value = address.get("value", {}) or {}
        for key in ("address", "domain", "hostname"):
            host = str(value.get(key) or "").strip().lower().rstrip(".")
            if host:
                hosts.add(host.split(":", 1)[0])
    for allocation in tunnel.get("public_allocations", []) or []:
        details = allocation.get("details", {}) or {}
        for key in ("hostname", "auto_domain"):
            host = str(details.get(key) or "").strip().lower().rstrip(".")
            if host:
                hosts.add(host.split(":", 1)[0])
    return hosts


def _playit_agent_id():
    data = playit_agent_data()
    agent_id = data.get("agent_id")
    if not agent_id:
        raise TunnelError("playit agent id not found")
    return str(agent_id)


def _find_existing_tunnel(server_name, local_port, domain=None, subdomain=None, tunnels=None):
    """Find an existing tunnel by target plus its domain/name, never port alone."""
    agent_id = _playit_agent_id()
    wanted_host = (
        f"{subdomain}.{domain}".lower().rstrip(".")
        if domain and subdomain else ""
    )
    wanted_subdomain = str(subdomain or "").lower()
    candidates = []
    for tunnel in (tunnels if tunnels is not None else playit_list_tunnels()):
        tunnel_agent, tunnel_port = _tunnel_origin(tunnel)
        if tunnel_port is None or str(tunnel_port) != str(int(local_port)):
            continue
        if tunnel_agent and str(tunnel_agent) != agent_id:
            continue
        hosts = _tunnel_hostnames(tunnel)
        exact_host = bool(wanted_host and wanted_host in hosts)
        same_subdomain = bool(
            wanted_subdomain
            and any(host.split(".", 1)[0] == wanted_subdomain for host in hosts)
        )
        same_name = str(tunnel.get("name") or "").strip().casefold() == str(server_name).strip().casefold()
        rank = 3 if exact_host else 2 if same_subdomain else 1 if same_name else 0
        if rank:
            candidates.append((rank, tunnel))

    if not candidates:
        return None
    best_rank = max(rank for rank, _tunnel in candidates)
    best = [tunnel for rank, tunnel in candidates if rank == best_rank]
    if len(best) > 1:
        names = ", ".join(str(tunnel.get("name") or tunnel.get("id")) for tunnel in best)
        raise TunnelError(
            f"Multiple existing Playit tunnels match {server_name} on port {local_port}: {names}")
    return best[0]


def _known_domain_parts(hostname):
    hostname = str(hostname or "").lower().rstrip(".")
    for zone in sorted(CF_ZONES, key=len, reverse=True):
        suffix = "." + zone
        if hostname.endswith(suffix):
            subdomain = hostname[:-len(suffix)]
            if subdomain and "." not in subdomain:
                return zone, subdomain
    return None, None


def adopt_existing_tunnel(server_dir, server_name):
    """Discover and persist a matching Playit tunnel without creating another."""
    existing = load_state(server_dir)
    tunnels = playit_list_tunnels()
    if existing and existing.get("tunnel_id"):
        tunnel = next(
            (item for item in tunnels
             if str(item.get("id")) == str(existing["tunnel_id"])),
            None,
        )
        if tunnel:
            auto_domain, public_port = _tunnel_allocation(tunnel)
            existing["playit_name"] = str(tunnel.get("name") or existing.get("playit_name") or server_name)
            if auto_domain:
                existing["auto_domain"] = auto_domain
            if public_port:
                existing["port"] = public_port
            if auto_domain and public_port and (
                not existing.get("address") or existing.get("dns_mode") == "pending"
            ):
                save_state(server_dir, existing)
                return setup_tunnel(
                    server_dir,
                    server_name,
                    existing.get("domain") or "luau.online",
                    existing.get("subdomain") or str(server_name).lower(),
                )
            if auto_domain and public_port and existing.get("address") and existing.get("dns_mode") in (
                "playit-delegated", "cloudflare", "existing-playit-domain"
            ):
                address = str(existing["address"])
                delegated = _cf_is_playit_delegated(address)
                if delegated:
                    existing["dns_mode"] = "playit-delegated"
                    save_state(server_dir, existing)
                    return existing
                known_hosts = _tunnel_hostnames(tunnel)
                srv_id, cname_id, dns_mode, address = _configure_tunnel_dns(
                    existing.get("domain") or "luau.online",
                    existing.get("subdomain") or str(server_name).lower(),
                    auto_domain,
                    public_port,
                    known_hosts,
                )
                _delete_replaced_dns(existing, srv_id, cname_id)
                existing.update({
                    "auto_domain": auto_domain,
                    "port": public_port,
                    "address": address,
                    "srv_record_id": srv_id,
                    "cname_record_id": cname_id,
                    "dns_mode": dns_mode,
                })
            save_state(server_dir, existing)
            return existing
    local_port = _read_server_port(server_dir)
    tunnel = _find_existing_tunnel(
        server_name, local_port, subdomain=str(server_name).lower(), tunnels=tunnels)
    if not tunnel:
        return None
    tunnel_id = str(tunnel.get("id") or "")
    auto_domain, public_port = _tunnel_allocation(tunnel)
    if not tunnel_id or not auto_domain or not public_port:
        return None

    hostnames = _tunnel_hostnames(tunnel)
    custom_host = next(
        (host for host in sorted(hostnames)
         if _known_domain_parts(host)[0] is not None),
        "",
    )
    domain, subdomain = _known_domain_parts(custom_host)
    domain = domain or "luau.online"
    subdomain = subdomain or str(server_name).lower()
    delegated = False
    if custom_host:
        try:
            delegated = _cf_is_playit_delegated(custom_host)
        except Exception as exc:
            print(f"[TUNNEL] Could not inspect existing DNS delegation for {custom_host}: {exc}")

    srv_id = cname_id = None
    address = custom_host or f"{auto_domain}:{public_port}"
    dns_mode = "playit-delegated" if delegated else "existing-playit-domain" if custom_host else "unconfigured"
    if custom_host and not delegated:
        srv_id, cname_id, dns_mode, address = _configure_tunnel_dns(
            domain, subdomain, auto_domain, public_port, hostnames)

    state = {
        "tunnel_id": tunnel_id,
        "playit_name": str(tunnel.get("name") or server_name),
        "auto_domain": auto_domain,
        "port": public_port,
        "domain": domain,
        "subdomain": subdomain,
        "address": address,
        "srv_record_id": srv_id,
        "cname_record_id": cname_id,
        "dns_mode": dns_mode,
        "detected": True,
    }
    save_state(server_dir, state)
    print(f"[TUNNEL] Adopted existing Playit tunnel for {server_name}: {state['address']}")
    return state


# ---------------------------------------------------------------------------
# Cloudflare DNS
# ---------------------------------------------------------------------------

def _cf_token():
    encrypted = _read_dpapi_json(CF_TOKEN_FILE)
    if encrypted and encrypted.get("token"):
        return str(encrypted["token"])
    legacy_path = os.path.join(core.BASE_DIR, "cloudflare_token.txt")
    try:
        with open(legacy_path, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
        if token and os.name == "nt":
            try:
                _write_dpapi_json(CF_TOKEN_FILE, {"token": token})
                os.remove(legacy_path)
            except Exception as exc:
                print(f"[TUNNEL] Could not migrate Cloudflare token to DPAPI: {exc}")
        return token
    except OSError:
        return os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()


def _cf(path, method="GET", payload=None, query=None):
    token = _cf_token()
    if not token:
        raise TunnelError("No Cloudflare token configured (cloudflare_token.txt)")
    url = CF_API + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = _http_json(url, method=method, payload=payload, headers={"Authorization": f"Bearer {token}"})
    if not data.get("success"):
        errors = data.get("errors", []) or []
        raise TunnelError("Cloudflare: " + "; ".join(
            str(e.get("message") or e) for e in errors if isinstance(e, dict)) or str(errors))
    return data.get("result")


def _cf_upsert(record_type, name, body):
    """Create or update a DNS record by type+name; returns the record id."""
    zone = _zone_of(name)
    zone_id = CF_ZONES.get(zone)
    if not zone_id:
        raise TunnelError(f"Zone not configured for {name}")
    existing = _cf(f"/zones/{zone_id}/dns_records", query={"type": record_type, "name": name})
    if existing:
        _cf(f"/zones/{zone_id}/dns_records/{existing[0]['id']}", method="PATCH", payload=body)
        return existing[0]["id"]
    created = _cf(f"/zones/{zone_id}/dns_records", method="POST", payload=body)
    return created["id"]


def _zone_of(fqdn):
    labels = fqdn.rstrip(".").split(".")
    for i in range(len(labels) - 1):
        candidate = ".".join(labels[i:])
        if candidate in CF_ZONES:
            return candidate
    raise TunnelError(f"No configured zone matches {fqdn}")


def _cf_is_playit_delegated(fqdn):
    """True if Cloudflare delegates this subdomain to Playit's nameservers."""
    zone = _zone_of(fqdn)
    zone_id = CF_ZONES[zone]
    records = _cf(
        f"/zones/{zone_id}/dns_records",
        query={"type": "NS", "name": fqdn},
    )
    return any(
        str(record.get("content", "")).lower().rstrip(".").endswith(
            ("ns.playit.gg", "playit-dns.com"))
        for record in (records or [])
    )


def cf_upsert_srv(zone, subdomain, target, port):
    """SRV _minecraft._tcp.<sub>.<zone> -> 0 5 <port> <target> (port lives here)."""
    name = "_minecraft._tcp." + ((subdomain + ".") if subdomain else "") + zone
    body = {
        "type": "SRV",
        "name": name,
        "data": {
            "service": "_minecraft",
            "proto": "_tcp",
            "name": subdomain,
            "priority": 0,
            "weight": 5,
            "port": int(port),
            "target": target,
        },
        "ttl": 120,
    }
    return _cf_upsert("SRV", name, body)


def cf_upsert_cname(zone, subdomain, target):
    """CNAME <sub>.<zone> -> <target> (DNS-only, Minecraft needs raw TCP)."""
    name = ((subdomain + ".") if subdomain else "") + zone
    body = {"type": "CNAME", "name": name, "content": target, "proxied": False, "ttl": 120}
    return _cf_upsert("CNAME", name, body)


def cf_delete_record(record_id):
    if not record_id:
        return
    for zone_id in CF_ZONES.values():
        try:
            _cf(f"/zones/{zone_id}/dns_records/{record_id}", method="DELETE")
            return
        except TunnelError:
            continue


# ---------------------------------------------------------------------------
# per-server state + orchestration
# ---------------------------------------------------------------------------

def load_state(server_dir):
    path = os.path.join(server_dir, ".playit")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def save_state(server_dir, state):
    path = os.path.join(server_dir, ".playit")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    os.replace(tmp, path)


def _read_server_port(server_dir, fallback=25565):
    path = os.path.join(server_dir, "server.properties")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip().startswith("server-port"):
                    return int(line.split("=", 1)[1].strip())
    except (OSError, ValueError):
        pass
    return fallback


def _configure_tunnel_dns(domain, subdomain, auto_domain, public_port, known_hosts=()):
    address = f"{subdomain}.{domain}" if subdomain else domain
    address_key = address.lower().rstrip(".")
    known_hosts = {str(host).lower().rstrip(".") for host in known_hosts}
    if _cf_is_playit_delegated(address):
        if address_key not in known_hosts:
            raise TunnelError(
                f"{address} is delegated to Playit but is not assigned to this tunnel. "
                "Choose another subdomain or assign it to this tunnel in Playit.")
        return None, None, "playit-delegated", address

    srv_id = cf_upsert_srv(domain, subdomain, auto_domain, public_port)
    cname_id = cf_upsert_cname(domain, subdomain, auto_domain)
    return srv_id, cname_id, "cloudflare", address


def _delete_replaced_dns(old_state, srv_id, cname_id):
    if not old_state:
        return
    if old_state.get("srv_record_id") and old_state["srv_record_id"] != srv_id:
        cf_delete_record(old_state["srv_record_id"])
    if old_state.get("cname_record_id") and old_state["cname_record_id"] != cname_id:
        cf_delete_record(old_state["cname_record_id"])


def setup_tunnel(server_dir, server_name, domain, subdomain, local_port=None, tunnel_name=None):
    """Create or adopt a Playit tunnel, then configure its chosen DNS name."""
    if domain not in CF_ZONES:
        raise TunnelError(f"Unknown tunnel domain: {domain} (use luau.online or luaisgame.com)")
    port = int(local_port) if local_port else _read_server_port(server_dir)
    desired_tunnel_name = _normalize_playit_name(tunnel_name or server_name, allow_short=True)
    old_state = load_state(server_dir)
    tunnel = None
    tunnels = playit_list_tunnels(force=True)
    if old_state and old_state.get("tunnel_id"):
        tunnel = next(
            (item for item in tunnels if str(item.get("id")) == str(old_state["tunnel_id"])),
            None,
        )
    if tunnel:
        _agent_id, existing_port = _tunnel_origin(tunnel)
        if existing_port and str(existing_port) != str(port):
            raise TunnelError(
                f"Existing Playit tunnel targets local port {existing_port}, "
                f"but {server_name} uses {port}.")
    if not tunnel:
        tunnel = _find_existing_tunnel(server_name, port, domain, subdomain, tunnels=tunnels)

    if tunnel:
        tunnel_id = str(tunnel["id"])
        current_name = str(tunnel.get("name") or "")
        if current_name != desired_tunnel_name:
            playit_rename_tunnel(tunnel_id, desired_tunnel_name)
            tunnel = dict(tunnel)
            tunnel["name"] = desired_tunnel_name
        print(f"[TUNNEL] Reusing existing Playit tunnel {tunnel_id} for {server_name}.")
        auto_domain, public_port = _tunnel_allocation(tunnel)
    else:
        print(f"[TUNNEL] Creating playit tunnel for {server_name} -> 127.0.0.1:{port}")
        tunnel_id = playit_create_tunnel(desired_tunnel_name, port)
        auto_domain = None
        public_port = None
        save_state(server_dir, {
            "tunnel_id": tunnel_id,
            "playit_name": desired_tunnel_name,
            "auto_domain": "",
            "port": None,
            "domain": domain,
            "subdomain": subdomain,
            "address": "",
            "srv_record_id": None,
            "cname_record_id": None,
            "dns_mode": "pending",
        })

    for _ in range(12 if not (auto_domain and public_port) else 0):
        time.sleep(5)
        auto_domain, public_port = playit_tunnel_allocation(tunnel_id)
        if auto_domain and public_port:
            break
    if not auto_domain or not public_port:
        raise TunnelError("Tunnel created but playit never assigned a public address")

    known_hosts = _tunnel_hostnames(tunnel) if tunnel else set()
    srv_id, cname_id, dns_mode, address = _configure_tunnel_dns(
        domain, subdomain, auto_domain, public_port, known_hosts)
    _delete_replaced_dns(old_state, srv_id, cname_id)
    print(f"[TUNNEL] {server_name}: {auto_domain}:{public_port} -> {address}")
    state = {
        "tunnel_id": tunnel_id,
        "playit_name": desired_tunnel_name,
        "auto_domain": auto_domain,
        "port": public_port,
        "domain": domain,
        "subdomain": subdomain,
        "address": address,
        "srv_record_id": srv_id,
        "cname_record_id": cname_id,
        "dns_mode": dns_mode,
    }
    save_state(server_dir, state)
    return state


def update_tunnel_subdomain(server_dir, subdomain, domain=None):
    """Re-point the DNS records to a different subdomain/domain (changed at will)."""
    state = load_state(server_dir)
    if not state:
        raise TunnelError("This server has no tunnel")
    domain = domain or state["domain"]
    if domain not in CF_ZONES:
        raise TunnelError(f"Unknown tunnel domain: {domain} (use luau.online or luaisgame.com)")
    address = f"{subdomain}.{domain}" if subdomain else domain
    old_address = str(state.get("address") or "").lower().rstrip(".")
    if state.get("dns_mode") == "playit-delegated" and address.lower().rstrip(".") == old_address:
        if _cf_is_playit_delegated(address):
            return state
    known_hosts = {old_address} if old_address else set()
    try:
        tunnel = next(
            (item for item in playit_list_tunnels()
             if str(item.get("id")) == str(state.get("tunnel_id"))),
            None,
        )
        if tunnel:
            known_hosts.update(_tunnel_hostnames(tunnel))
    except Exception as exc:
        print(f"[TUNNEL] Could not inspect existing tunnel domains: {exc}")
    srv_id, cname_id, dns_mode, address = _configure_tunnel_dns(
        domain, subdomain, state["auto_domain"], state["port"], known_hosts)
    _delete_replaced_dns(state, srv_id, cname_id)
    state["domain"] = domain
    state["subdomain"] = subdomain
    state["address"] = address
    state["srv_record_id"] = srv_id
    state["cname_record_id"] = cname_id
    state["dns_mode"] = dns_mode
    save_state(server_dir, state)
    return state


def remove_tunnel(server_dir):
    """Delete DNS records, the playit tunnel and the .playit state file."""
    state = load_state(server_dir)
    if not state:
        raise TunnelError("This server has no tunnel")
    cf_delete_record(state.get("srv_record_id"))
    cf_delete_record(state.get("cname_record_id"))
    if state.get("tunnel_id"):
        print(f"[TUNNEL] Deleting playit tunnel {state['tunnel_id']}")
        playit_delete_tunnel(state["tunnel_id"])
    path = os.path.join(server_dir, ".playit")
    try:
        os.remove(path)
    except OSError:
        pass
