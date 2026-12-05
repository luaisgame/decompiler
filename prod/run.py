import subprocess
import sys
import os
import time
import urllib.request
import shutil
import json

REPO = "luaisgame/decompiler"
BRANCH = "main"
RAW = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(SCRIPT_DIR)
CHECK = os.path.join(SCRIPT_DIR, ".check_update")
CLOUDFLARED_CONFIG = os.path.expanduser(r"~\.cloudflared\config.yml")
TUNNEL_NAME = "storage"
TUNNEL_ID = None
TUNNEL_DOMAIN = "storage.luaisgame.com"
TUNNEL_DOMAIN_MC = "mc.luaisgame.com"
TUNNEL_DOMAIN_DM = "dm.luaisgame.com"

FILES = [
    "bot.py",
    "commands/__init__.py",
    "commands/core.py",
    "commands/assets.py",
    "commands/setup.py",
    "commands/blacklist.py",
    "commands/blacklistuser.py",
    "commands/blacklistserver.py",
    "commands/cookie.py",
    "commands/decompile.py",
    "commands/help.py",
    "commands/mc.py",
    "commands/modbot/__init__.py",
    "commands/modbot/core.py",
    "commands/modbot/db.py",
    "commands/modbot/config.py",
    "commands/modbot/warns.py",
    "commands/modbot/bans.py",
    "commands/modbot/tickets.py",
    "commands/modbot/welcome.py",
    "commands/modbot/purge.py",
    "commands/modbot/help.py",
    "commands/mc_suggest_data.py",
    "commands/mcp_server.py",
    "commands/support.py",
    "commands/dm/__init__.py",
    "commands/dm/db.py",
    "commands/dm/auth.py",
    "commands/dm/api.py",
    "commands/dm/realtime.py",
    "commands/dm/web.py",
    "commands/dm/static/app.js",
    "commands/dm/static/style.css",
    "decompile_client.luau",
    "saveinstance.luau",
    "minecraft_setup.py",
    "commands/playit_setup.py",
]

def ensure_cloudflared():
    if shutil.which("cloudflared"):
        return True
    print("[RUNNER] cloudflared not found, installing...")
    try:
        subprocess.run(
            ["winget", "install", "cloudflare.cloudflared",
             "--accept-package-agreements", "--accept-source-agreements"],
            check=True, capture_output=True
        )
    except Exception:
        pass
    if shutil.which("cloudflared"):
        return True
    for p in [
        os.path.expanduser(r"~\AppData\Local\cloudflared\cloudflared.exe"),
        r"C:\Program Files\cloudflared\cloudflared.exe",
    ]:
        if os.path.exists(p):
            os.environ["PATH"] = os.path.dirname(p) + os.pathsep + os.environ.get("PATH", "")
            return True
    print("[RUNNER] Failed to install cloudflared automatically.")
    return False

def get_cloudflared_path():
    path = shutil.which("cloudflared")
    if path:
        return path
    for p in [
        os.path.expanduser(r"~\AppData\Local\cloudflared\cloudflared.exe"),
        r"C:\Program Files\cloudflared\cloudflared.exe",
    ]:
        if os.path.exists(p):
            return p
    return None

def ensure_tunnel():
    global TUNNEL_ID, _tunnel_config_changed
    cf = get_cloudflared_path()
    if not cf:
        return False

    cert = os.path.expanduser(r"~\.cloudflared\cert.pem")
    if not os.path.exists(cert):
        print("[RUNNER] Cloudflare login required. Opening browser...")
        subprocess.run([cf, "tunnel", "login"], check=True)

    result = subprocess.run([cf, "tunnel", "list"], capture_output=True, text=True)
    if TUNNEL_NAME in (result.stdout or ""):
        for line in result.stdout.splitlines():
            if TUNNEL_NAME in line:
                TUNNEL_ID = line.split()[0]
                print(f"[RUNNER] Found existing tunnel: {TUNNEL_ID}")
                break
    else:
        print("[RUNNER] Creating tunnel...")
        result = subprocess.run(
            [cf, "tunnel", "create", TUNNEL_NAME],
            capture_output=True, text=True
        )
        for line in result.stdout.splitlines():
            if "Created tunnel" in line:
                TUNNEL_ID = line.split()[-1]
                break
        if not TUNNEL_ID:
            print("[RUNNER] Failed to create tunnel")
            return False

    # Route DNS for BOTH hostnames on every startup (idempotent), so a hostname
    # added later (mc.luaisgame.com) gets its CNAME without manual intervention.
    for domain in (TUNNEL_DOMAIN, TUNNEL_DOMAIN_MC, TUNNEL_DOMAIN_DM):
        subprocess.run(
            [cf, "tunnel", "route", "dns", TUNNEL_NAME, domain],
            capture_output=True
        )

    config_dir = os.path.expanduser(r"~\.cloudflared")
    os.makedirs(config_dir, exist_ok=True)
    cred_file = os.path.join(config_dir, f"{TUNNEL_ID}.json")
    config_content = f"""tunnel: {TUNNEL_ID}
credentials-file: {cred_file}

ingress:
  - hostname: {TUNNEL_DOMAIN}
    service: http://127.0.0.1:5000
  - hostname: {TUNNEL_DOMAIN_MC}
    service: http://127.0.0.1:5000
  - hostname: {TUNNEL_DOMAIN_DM}
    service: http://127.0.0.1:5000
  - service: http_status:404
"""
    old = None
    try:
        with open(CLOUDFLARED_CONFIG, "r") as f:
            old = f.read()
    except OSError:
        pass
    _tunnel_config_changed = (old != config_content)
    with open(CLOUDFLARED_CONFIG, "w") as f:
        f.write(config_content)
    print(f"[RUNNER] Tunnel config written to {CLOUDFLARED_CONFIG}")
    return True

_tunnel_config_changed = False

def _cloudflared_running():
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq cloudflared.exe"],
            capture_output=True, text=True
        )
        return "cloudflared.exe" in result.stdout
    except Exception:
        return False

def start_tunnel():
    cf = get_cloudflared_path()
    if not cf:
        return
    if _cloudflared_running():
        if _tunnel_config_changed:
            # Config changed but a tunnel is running with the old ingress — bounce
            # it so the new hostname (mc.luaisgame.com) is picked up.
            print("[RUNNER] Restarting cloudflared to apply new tunnel config...")
            try:
                subprocess.run(
                    ["taskkill", "/IM", "cloudflared.exe", "/F"],
                    capture_output=True, text=True
                )
            except Exception:
                pass
            time.sleep(2)
        else:
            print(f"[RUNNER] Tunnel already running: https://{TUNNEL_DOMAIN} + https://{TUNNEL_DOMAIN_MC} + https://{TUNNEL_DOMAIN_DM}")
            return
    subprocess.Popen(
        [cf, "tunnel", "run", TUNNEL_NAME],
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    print(f"[RUNNER] Tunnel started: https://{TUNNEL_DOMAIN} + https://{TUNNEL_DOMAIN_MC} + https://{TUNNEL_DOMAIN_DM}")

def fetch():
    for p in FILES:
        url = f"{RAW}/{p}"
        dest = os.path.join(PARENT_DIR, p)
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with urllib.request.urlopen(url, timeout=15) as r:
                data = r.read()
            with open(dest, "wb") as f:
                f.write(data)
            print(f"[SYNC] {p}")
        except Exception as e:
            print(f"[SYNC] FAILED {p}: {e}")
            return False
    return True

PY = sys.executable
if getattr(sys, "frozen", False):
    for n in ["python.exe", "python3.exe"]:
        for d in os.environ.get("PATH", "").split(os.pathsep):
            c = os.path.join(d, n)
            if os.path.exists(c):
                PY = c
                break

print("=" * 50)
print("  Decompiler Bot - GitHub Runner")
print("=" * 50)

if ensure_cloudflared():
    if ensure_tunnel():
        start_tunnel()

while True:
    print("[RUNNER] Fetching latest files from GitHub...")
    if not fetch():
        print("[RUNNER] Fetch failed, retrying in 5s...")
        time.sleep(5)
        continue

    bot_py = os.path.join(PARENT_DIR, "bot.py")
    p = subprocess.Popen([PY, bot_py], stdout=sys.stdout, stderr=sys.stderr)

    while p.poll() is None:
        time.sleep(10)
        if os.path.exists(CHECK):
            os.remove(CHECK)
            print("[RUNNER] Command used, fetching latest from GitHub...")
            break

    print("[RUNNER] Restarting...")
    try:
        p.terminate()
        p.wait(timeout=5)
    except Exception:
        p.kill()
    time.sleep(2)
