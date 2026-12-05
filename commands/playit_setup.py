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

Credentials live on the server next to bot.py, never in this repo:
  cloudflare_token.txt  - Cloudflare API token (Zone.DNS edit, both zones)
  playit_session.txt    - playit.gg web session key (write access)

Per-server state is stored in <server>/.playit (JSON):
  {"tunnel_id", "auto_domain", "port", "domain", "subdomain", "address",
   "srv_record_id", "cname_record_id"}
"""

import json
import os
import time
import urllib.parse
import urllib.request

from . import core


PLAYIT_API = "https://api.playit.gg"
CF_API = "https://api.cloudflare.com/client/v4"

PLAYIT_AGENT_SECRET_FILE = r"C:\ProgramData\playit_gg\playit.toml"

CF_ZONES = {
    "luau.online": "3bd9bbb14d8e10173a5d305d18896540",
    "luaisgame.com": "a3eaab55c0f5775741491e1883e22e22",
}


class TunnelError(Exception):
    """A tunnel setup/teardown failure, safe to show to the panel."""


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


def _secret_file(name):
    path = os.path.join(core.BASE_DIR, name)
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            value = fh.read().strip()
        if value:
            return value
    return os.environ.get(name.upper().replace(".", "_"), "") or ""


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


def _playit_session():
    """playit.gg web session key with write access (playit_session.txt)."""
    return _secret_file("playit_session.txt")


# ---------------------------------------------------------------------------
# playit.gg
# ---------------------------------------------------------------------------

def _playit(path, payload=None, auth=None):
    if auth is None:
        secret = _playit_agent_secret()
        if not secret:
            raise TunnelError("No playit agent secret key found on this machine")
        auth = f"Agent-Key {secret}"
    data = _http_json(PLAYIT_API + path, payload=payload or {}, headers={"Authorization": auth})
    if data.get("status") == "error":
        inner = data.get("data", {}) or {}
        message = inner.get("message") or inner.get("type") or str(data)
        raise TunnelError(f"playit: {message}")
    if data.get("status") == "fail":
        raise TunnelError(f"playit: {data.get('error', data)}")
    return data.get("data", data)


def playit_list_tunnels():
    """All tunnels the local agent's account can see (agent key, read-only)."""
    data = _playit("/v1/tunnels/list")
    return data.get("tunnels", []) if isinstance(data, dict) else []


def playit_create_tunnel(name, local_port):
    """Create a minecraft-java tunnel -> 127.0.0.1:<local_port>. Returns tunnel id."""
    session = _playit_session()
    if not session:
        raise TunnelError("No playit session configured (playit_session.txt)")
    data = _playit("/v1/agents/rundata")
    agent_id = data.get("agent_id")
    if not agent_id:
        raise TunnelError("playit agent id not found")
    payload = {
        "name": str(name)[:60],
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
    tunnel_id = data.get("id")
    if not tunnel_id:
        raise TunnelError("playit did not return a tunnel id")
    return tunnel_id


def playit_delete_tunnel(tunnel_id):
    session = _playit_session()
    if not session:
        raise TunnelError("No playit session configured (playit_session.txt)")
    try:
        _playit("/tunnels/delete", payload={"tunnel_id": tunnel_id}, auth=f"Bearer {session}")
    except TunnelError as exc:
        if "TunnelNotFound" in str(exc):
            return
        raise


def playit_tunnel_allocation(tunnel_id):
    """(auto_domain, port) once playit has allocated the tunnel, else (None, None)."""
    for tunnel in playit_list_tunnels():
        if tunnel.get("id") != tunnel_id:
            continue
        for alloc in tunnel.get("public_allocations", []) or []:
            if alloc.get("type") == "PortAllocation":
                details = alloc.get("details", {}) or {}
                return details.get("auto_domain"), details.get("port")
    return None, None


# ---------------------------------------------------------------------------
# Cloudflare DNS
# ---------------------------------------------------------------------------

def _cf_token():
    return _secret_file("cloudflare_token.txt")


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
    zone = CF_ZONES.get(_zone_of(name))
    if not zone:
        raise TunnelError(f"Zone not configured for {name}")
    zone_id = CF_ZONES[zone]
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


def setup_tunnel(server_dir, server_name, domain, subdomain, local_port=None):
    """Create the playit tunnel + Cloudflare records. Returns the saved state."""
    if domain not in CF_ZONES:
        raise TunnelError(f"Unknown tunnel domain: {domain} (use luau.online or luaisgame.com)")
    port = int(local_port) if local_port else _read_server_port(server_dir)
    print(f"[TUNNEL] Creating playit tunnel for {server_name} -> 127.0.0.1:{port}")
    tunnel_id = playit_create_tunnel(server_name, port)

    auto_domain = None
    public_port = None
    for _ in range(20):
        time.sleep(2)
        auto_domain, public_port = playit_tunnel_allocation(tunnel_id)
        if auto_domain and public_port:
            break
    if not auto_domain or not public_port:
        raise TunnelError("Tunnel created but playit never assigned a public address")

    print(f"[TUNNEL] {server_name}: {auto_domain}:{public_port} -> DNS {subdomain}.{domain}")
    srv_id = cf_upsert_srv(domain, subdomain, auto_domain, public_port)
    cname_id = cf_upsert_cname(domain, subdomain, auto_domain)

    address = f"{subdomain}.{domain}" if subdomain else domain
    state = {
        "tunnel_id": tunnel_id,
        "auto_domain": auto_domain,
        "port": public_port,
        "domain": domain,
        "subdomain": subdomain,
        "address": address,
        "srv_record_id": srv_id,
        "cname_record_id": cname_id,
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
    srv_id = cf_upsert_srv(domain, subdomain, state["auto_domain"], state["port"])
    cname_id = cf_upsert_cname(domain, subdomain, state["auto_domain"])
    if state.get("srv_record_id") and state["srv_record_id"] != srv_id:
        cf_delete_record(state["srv_record_id"])
    if state.get("cname_record_id") and state["cname_record_id"] != cname_id:
        cf_delete_record(state["cname_record_id"])
    state["domain"] = domain
    state["subdomain"] = subdomain
    state["address"] = f"{subdomain}.{domain}" if subdomain else domain
    state["srv_record_id"] = srv_id
    state["cname_record_id"] = cname_id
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
