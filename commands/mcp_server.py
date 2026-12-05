"""MCP (Model Context Protocol) server for the Minecraft panel + host PC.

Lets an AI client (Claude Desktop, Cursor, Claude Code, ...) drive the panel
over Streamable HTTP: list/start/stop servers, run console commands, read the
console, browse files, list mods and manage backups. The fs_* tools extend
that to the host PC itself: browse/read/write/move/copy/delete files and
folders, list drives, search by name pattern and run shell commands.

Two hard rules:
  * Only the BOT OWNER may mint a token (session cookie + owner check).
  * Every MCP request re-verifies that the account which minted the token is
    STILL the owner, so a token dies the moment ownership moves.

Transport is JSON-RPC 2.0 over POST /mcp - the `mcp` package is not installed
here, so the small slice of the protocol we need is implemented by hand.
"""

import asyncio
import fnmatch
import hmac
import json
import os
import secrets
import shutil
import time

import psutil
from aiohttp import web

from . import core
from .dm import auth as dm_auth


MCP_TOKEN_FILE = os.path.join(core.BASE_DIR, "mcp_token.json")

# Versions we can actually speak. Anything else negotiates to the newest.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = PROTOCOL_VERSIONS[0]

SERVER_INFO = {"name": "luaisgame-mc-panel", "version": "1.0.0"}

INSTRUCTIONS = (
    "Owner-only control. Minecraft panel: servers are addressed by their exact "
    "name from list_servers. send_command runs a console command and returns "
    "its output; read_console returns the recent console tail. Backups are "
    "folders (backup1, backup2, ...) under the server's backup group. Host PC: "
    "the fs_* tools browse, read, write, create, move, copy and delete files "
    "and folders anywhere on the machine (fs_list, fs_read, fs_write, fs_mkdir, "
    "fs_delete, fs_move, fs_copy, fs_info), list drives and free space "
    "(fs_drives), search for files by name pattern (fs_search) and run shell "
    "commands (fs_run). Every fs_* path must be an absolute path."
)


class ToolError(Exception):
    """A tool-level failure: reported as isError, not as a JSON-RPC error."""


# ---------------------------------------------------------------------------
# token storage + auth
# ---------------------------------------------------------------------------

def _load_token():
    try:
        with open(MCP_TOKEN_FILE, "r", encoding="utf-8") as fh:
            record = json.load(fh)
        if isinstance(record, dict) and record.get("token"):
            return record
    except (OSError, ValueError):
        pass
    return None


def _save_token(record):
    tmp = MCP_TOKEN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2)
    os.replace(tmp, MCP_TOKEN_FILE)


def _delete_token():
    try:
        os.remove(MCP_TOKEN_FILE)
        return True
    except OSError:
        return False


def mint_token(label=""):
    """Create (or replace) the single owner MCP token."""
    record = {
        "version": 1,
        "token": "mcp_" + secrets.token_urlsafe(32),
        "owner_id": str(core.BOT_OWNER_ID),
        "created": time.time(),
        "label": str(label or "")[:80],
    }
    _save_token(record)
    return record


def endpoint_url(request):
    """Public /mcp URL for this request (honours the tunnel's https)."""
    host = (request.headers.get("X-Forwarded-Host") or request.host or "").lower()
    if host.endswith("luaisgame.com"):
        scheme = "https"
    else:
        scheme = (request.headers.get("X-Forwarded-Proto") or request.scheme or "http").lower()
    return f"{scheme}://{host}/mcp"


def _owner_account(owner_id):
    """The site account that owns this token, if it exists yet."""
    try:
        return dm_auth.db.row("SELECT * FROM users WHERE discord_id=?", (str(owner_id),))
    except Exception:
        return None


def _extract_token(request):
    auth = request.headers.get("Authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    header_token = (request.headers.get("X-MCP-Token") or "").strip()
    if header_token:
        return header_token
    # Some MCP clients can only configure a URL, never a header.
    return (request.query.get("token") or "").strip()


def check_request_auth(request):
    """None when the request may proceed, otherwise a reason to reject it."""
    token = _extract_token(request)
    if not token:
        return "Missing bearer token"
    record = _load_token()
    if not record:
        return "No MCP token has been minted"
    if not hmac.compare_digest(token, str(record.get("token", ""))):
        return "Invalid token"
    # The minting account must still be the bot owner.
    owner_id = str(record.get("owner_id", ""))
    if owner_id != str(core.BOT_OWNER_ID):
        return "Token owner is no longer the bot owner"
    user = _owner_account(owner_id)
    if user is not None:
        if user.get("banned"):
            return "Owner account is banned"
        if not dm_auth.is_owner_user(user):
            return "Minting account is no longer the owner"
    return None


# ---------------------------------------------------------------------------
# JSON-RPC plumbing
# ---------------------------------------------------------------------------

def _rpc_result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _rpc_error(msg_id, code, message):
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _wants_sse(request):
    accept = (request.headers.get("Accept") or "").lower()
    if "application/json" in accept:
        return False
    return "text/event-stream" in accept


def _respond(request, payload):
    if _wants_sse(request):
        body = "".join(
            f"event: message\ndata: {json.dumps(item)}\n\n"
            for item in (payload if isinstance(payload, list) else [payload])
        )
        return web.Response(
            text=body,
            content_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )
    return web.json_response(payload)


async def _handle_initialize(params):
    requested = str((params or {}).get("protocolVersion") or "")
    version = requested if requested in PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": SERVER_INFO,
        "instructions": INSTRUCTIONS,
    }


async def _handle_tools_call(params):
    params = params or {}
    name = str(params.get("name") or "")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        raise _ToolArgsError("arguments must be an object")
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        raise _ToolArgsError(f"Unknown tool: {name}")
    try:
        text = await handler(args)
    except ToolError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    except Exception as exc:  # never leak a traceback to the client
        return {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                "isError": True}
    return {"content": [{"type": "text", "text": text or "(no output)"}],
            "isError": False}


class _ToolArgsError(Exception):
    pass


async def _dispatch_one(msg):
    """JSON-RPC for one message; returns None for notifications."""
    if not isinstance(msg, dict):
        return _rpc_error(None, -32600, "Invalid Request")
    msg_id = msg.get("id", None)
    is_notification = "id" not in msg
    method = msg.get("method")
    if not isinstance(method, str):
        if is_notification:
            return None
        return _rpc_error(msg_id, -32600, "Invalid Request")
    params = msg.get("params") or {}

    if method == "initialize":
        result = await _handle_initialize(params)
    elif method in ("notifications/initialized", "notifications/cancelled",
                    "notifications/roots/list_changed"):
        return None
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            result = await _handle_tools_call(params)
        except _ToolArgsError as exc:
            if is_notification:
                return None
            return _rpc_error(msg_id, -32602, str(exc))
    elif method in ("resources/list", "resources/templates/list"):
        result = {"resources": []}
    elif method in ("prompts/list",):
        result = {"prompts": []}
    elif method in ("resources/read", "resources/subscribe", "resources/unsubscribe",
                    "completion/complete", "logging/setLevel"):
        if is_notification:
            return None
        return _rpc_error(msg_id, -32601, f"Method not found: {method}")
    else:
        if is_notification:
            return None
        return _rpc_error(msg_id, -32601, f"Method not found: {method}")

    if is_notification:
        return None
    return _rpc_result(msg_id, result)


# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------

async def handle_post(request):
    failure = check_request_auth(request)
    if failure:
        return web.json_response(
            {"error": failure},
            status=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload = await request.json()
    except Exception:
        return web.json_response(
            _rpc_error(None, -32700, "Parse error"), status=400)

    if isinstance(payload, list):
        responses = []
        for item in payload:
            response = await _dispatch_one(item)
            if response is not None:
                responses.append(response)
        if not responses:
            return web.Response(status=202)
        return _respond(request, responses)

    response = await _dispatch_one(payload)
    if response is None:
        return web.Response(status=202)
    return _respond(request, response)


async def handle_get(request):
    # Streamable HTTP: no server-push stream here, so say so explicitly.
    failure = check_request_auth(request)
    if failure:
        return web.json_response({"error": failure}, status=401,
                                 headers={"WWW-Authenticate": "Bearer"})
    return web.Response(status=405, headers={"Allow": "POST"})


async def handle_delete(request):
    failure = check_request_auth(request)
    if failure:
        return web.json_response({"error": failure}, status=401,
                                 headers={"WWW-Authenticate": "Bearer"})
    # Stateless server: there is no session to tear down.
    return web.Response(status=405, headers={"Allow": "POST"})


async def api_token(request):
    """GET/POST/DELETE /api/mcp/token - owner session required, always."""
    if not core._is_mc_owner(request):
        return web.json_response({"error": "Owner only"}, status=403)

    if request.method == "GET":
        record = _load_token()
        return web.json_response({
            "exists": bool(record),
            "endpoint": endpoint_url(request),
            "token": record.get("token", "") if record else "",
            "owner_id": record.get("owner_id", "") if record else "",
            "created": record.get("created", 0) if record else 0,
            "label": record.get("label", "") if record else "",
        })

    if request.method == "DELETE":
        existed = _load_token() is not None
        _delete_token()
        return web.json_response({"ok": True, "revoked": existed})

    # POST: mint, or rotate when asked.
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    existing = _load_token()
    if existing and not data.get("rotate"):
        return web.json_response({
            "ok": True, "rotated": False, "token": existing.get("token", ""),
            "endpoint": endpoint_url(request),
            "created": existing.get("created", 0),
        })
    record = mint_token(data.get("label", ""))
    return web.json_response({
        "ok": True, "rotated": bool(existing), "token": record["token"],
        "endpoint": endpoint_url(request), "created": record["created"],
    }, status=201 if not existing else 200)


def register(app):
    app.router.add_post("/mcp", handle_post)
    app.router.add_get("/mcp", handle_get)
    app.router.add_delete("/mcp", handle_delete)
    app.router.add_get("/api/mcp/token", api_token)
    app.router.add_post("/api/mcp/token", api_token)
    app.router.add_delete("/api/mcp/token", api_token)


# ---------------------------------------------------------------------------
# shared helpers for the tools
# ---------------------------------------------------------------------------

def _server_dir(name):
    name = str(name or "")
    if not core._mc_valid_server_name(name):
        raise ToolError("Invalid server name")
    server_dir = core._mc_safe_server_dir(name)
    if not server_dir:
        raise ToolError(f"Server '{name}' not found")
    return server_dir


def _is_running(name):
    proc = core.mc_processes.get(name)
    return proc is not None and proc.returncode is None


def _json(payload):
    return json.dumps(payload, indent=2, sort_keys=False)


def _clean_path(value):
    path = core._mc_clean_rel_path(value or "")
    if path is None:
        raise ToolError("Invalid path")
    return path


def _backup_listing(name):
    backup_dir = core._mc_backup_group(name)
    if not os.path.isdir(backup_dir):
        return []
    backups = []
    for filename in os.listdir(backup_dir):
        path = os.path.join(backup_dir, filename)
        if filename.startswith("backup") and filename[6:].isdigit() and os.path.isdir(path):
            backups.append({"name": filename, "type": "folder",
                            "size": core._mc_dir_size(path),
                            "created": os.path.getmtime(path)})
        elif filename.endswith(".zip") and os.path.isfile(path):
            backups.append({"name": filename, "type": "zip",
                            "size": os.path.getsize(path),
                            "created": os.path.getmtime(path)})
    backups.sort(key=lambda b: b["created"], reverse=True)
    return backups


# ---------------------------------------------------------------------------
# host PC filesystem tools (fs_*) - owner-only, like everything else here
# ---------------------------------------------------------------------------

FS_READ_LIMIT = 2 * 1024 * 1024


def _fs_abs(value, label="path"):
    path = str(value or "").strip()
    if not path:
        raise ToolError(f"{label} is required")
    path = os.path.expandvars(os.path.expanduser(path))
    if not os.path.isabs(path):
        raise ToolError(f"{label} must be an absolute path")
    return os.path.normpath(path)


def _fs_guard_drive_root(path):
    norm = path.rstrip("\\/")
    for part in psutil.disk_partitions(all=False):
        if part.mountpoint.rstrip("\\/") == norm:
            raise ToolError("Refusing to delete a drive root")


async def _tool_fs_list(args):
    target = _fs_abs(args.get("path"))
    if not os.path.isdir(target):
        raise ToolError("Not a directory")

    def _scan():
        entries = []
        with os.scandir(target) as iterator:
            for item in iterator:
                try:
                    is_dir = item.is_dir()
                    st = item.stat()
                except OSError:
                    continue
                entries.append({
                    "name": item.name,
                    "type": "dir" if is_dir else "file",
                    "size": None if is_dir else st.st_size,
                    "modified": st.st_mtime,
                })
        entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
        return entries

    entries = await asyncio.to_thread(_scan)
    return _json({"path": target, "entries": entries})


async def _tool_fs_read(args):
    target = _fs_abs(args.get("path"))
    if not os.path.isfile(target):
        raise ToolError("File not found")

    def _read():
        if os.path.getsize(target) > FS_READ_LIMIT:
            raise ToolError("File is larger than 2 MB - too big to return.")
        with open(target, "rb") as fh:
            return fh.read()

    try:
        data = await asyncio.to_thread(_read)
    except ToolError:
        raise
    except OSError as exc:
        raise ToolError(str(exc))
    if b"\x00" in data:
        raise ToolError("Binary file - cannot be returned as text.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError("File is not valid UTF-8.")


async def _tool_fs_write(args):
    target = _fs_abs(args.get("path"))
    content = args.get("content")
    if content is None:
        raise ToolError("content is required")
    append = bool(args.get("append"))
    if os.path.isdir(target):
        raise ToolError("Target is a directory")
    parent = os.path.dirname(target)
    if not os.path.isdir(parent):
        raise ToolError(f"Parent directory does not exist: {parent}")
    print(f"[MCP] fs_write {target} (append={append})")

    def _write():
        with open(target, "a" if append else "w", encoding="utf-8", newline="") as fh:
            fh.write(str(content))

    try:
        await asyncio.to_thread(_write)
    except OSError as exc:
        raise ToolError(str(exc))
    return f"Wrote {os.path.getsize(target)} bytes to {target}"


async def _tool_fs_mkdir(args):
    target = _fs_abs(args.get("path"))
    if os.path.exists(target):
        raise ToolError("Path already exists")
    print(f"[MCP] fs_mkdir {target}")
    try:
        await asyncio.to_thread(os.makedirs, target)
    except OSError as exc:
        raise ToolError(str(exc))
    return f"Created directory {target}"


async def _tool_fs_delete(args):
    target = _fs_abs(args.get("path"))
    recursive = bool(args.get("recursive"))
    _fs_guard_drive_root(target)
    if not os.path.exists(target):
        raise ToolError("Path does not exist")
    print(f"[MCP] fs_delete {target} (recursive={recursive})")
    try:
        if os.path.isdir(target):
            if not recursive:
                raise ToolError("Directory - set recursive: true to delete it and its contents")
            await asyncio.to_thread(shutil.rmtree, target)
            return f"Deleted directory {target}"
        await asyncio.to_thread(os.remove, target)
        return f"Deleted file {target}"
    except ToolError:
        raise
    except OSError as exc:
        raise ToolError(str(exc))


async def _tool_fs_move(args):
    src = _fs_abs(args.get("source"), "source")
    dst = _fs_abs(args.get("destination"), "destination")
    if not os.path.exists(src):
        raise ToolError("Source does not exist")
    if os.path.isdir(dst):
        dst = os.path.join(dst, os.path.basename(src))
    print(f"[MCP] fs_move {src} -> {dst}")
    try:
        await asyncio.to_thread(shutil.move, src, dst)
    except OSError as exc:
        raise ToolError(str(exc))
    return f"Moved {src} -> {dst}"


async def _tool_fs_copy(args):
    src = _fs_abs(args.get("source"), "source")
    dst = _fs_abs(args.get("destination"), "destination")
    recursive = bool(args.get("recursive"))
    if not os.path.exists(src):
        raise ToolError("Source does not exist")
    if os.path.isdir(src) and not recursive:
        raise ToolError("Directory - set recursive: true to copy it and its contents")
    print(f"[MCP] fs_copy {src} -> {dst}")

    def _copy():
        if os.path.isdir(src):
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)

    try:
        await asyncio.to_thread(_copy)
    except OSError as exc:
        raise ToolError(str(exc))
    return f"Copied {src} -> {dst}"


async def _tool_fs_info(args):
    target = _fs_abs(args.get("path"))
    if not os.path.exists(target):
        raise ToolError("Path does not exist")
    st = os.stat(target)
    is_dir = os.path.isdir(target)
    return _json({
        "path": target,
        "type": "dir" if is_dir else "file",
        "size": None if is_dir else st.st_size,
        "modified": st.st_mtime,
        "created": getattr(st, "st_ctime", None),
    })


async def _tool_fs_drives(args):
    drives = []
    for part in psutil.disk_partitions(all=False):
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except Exception:
            continue
        drives.append({
            "mount": part.mountpoint,
            "device": part.device,
            "fstype": part.fstype,
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
        })
    return _json({"drives": drives})


async def _tool_fs_search(args):
    root = _fs_abs(args.get("root"), "root")
    if not os.path.isdir(root):
        raise ToolError("Root is not a directory")
    pattern = str(args.get("pattern") or "").strip() or "*"
    max_results = min(max(int(args.get("max_results") or 50), 1), 500)

    def _search():
        results = []
        for dirpath, dirnames, filenames in os.walk(root):
            for name in dirnames + filenames:
                if fnmatch.fnmatch(name.lower(), pattern.lower()):
                    full = os.path.join(dirpath, name)
                    results.append({
                        "name": name,
                        "path": full,
                        "type": "dir" if os.path.isdir(full) else "file",
                    })
                    if len(results) >= max_results:
                        return results, True
        return results, False

    try:
        results, truncated = await asyncio.to_thread(_search)
    except OSError as exc:
        raise ToolError(str(exc))
    return _json({"root": root, "pattern": pattern, "count": len(results),
                  "truncated": truncated, "results": results})


async def _tool_fs_run(args):
    command = str(args.get("command") or "").strip()
    if not command:
        raise ToolError("command is required")
    if args.get("cwd"):
        cwd = _fs_abs(args.get("cwd"), "cwd")
        if not os.path.isdir(cwd):
            raise ToolError("cwd is not a directory")
    else:
        cwd = os.path.expanduser("~")
    timeout = float(args.get("timeout_seconds") or 30)
    timeout = min(max(timeout, 1), 300)
    print(f"[MCP] fs_run ({cwd}): {command[:200]}")
    try:
        proc = await asyncio.create_subprocess_shell(
            command, cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            out, _ = await proc.communicate()
            return f"Command timed out after {timeout}s\n\n" + out.decode(errors="replace")[:20000]
        return f"Exit code: {proc.returncode}\n\n" + out.decode(errors="replace")[:20000]
    except Exception as exc:
        raise ToolError(str(exc))


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------

async def _tool_list_servers(args):
    return _json({"servers": core._mc_get_servers()})


async def _tool_server_status(args):
    name = str(args.get("name") or "")
    server_dir = _server_dir(name)
    running = _is_running(name)
    status = {
        "name": name,
        "running": running,
        "auto_restart": os.path.exists(core._mc_keepalive_path(name)),
        "loader": core._mc_loader_of(server_dir),
        "version": core._mc_version_of(server_dir),
        "backups": len(_backup_listing(name)),
        "console_tail": [text for _n, text in core.mc_console_buffers.get(name, [])[-30:]],
    }
    if running:
        status["players"] = await core._mc_get_live_players(name)
    else:
        status["players"] = []
    return _json(status)


async def _tool_start_server(args):
    name = str(args.get("name") or "")
    _server_dir(name)
    loader = str(args.get("loader") or "fabric")
    if loader not in ("fabric", "forge", "paper"):
        raise ToolError("loader must be fabric, forge or paper")
    ok, err = await core._mc_start_server(name, loader)
    if not ok:
        raise ToolError(err or "Start failed")
    return f"Start requested for '{name}' ({loader})."


async def _tool_stop_server(args):
    name = str(args.get("name") or "")
    _server_dir(name)
    # Manual stop: leave the auto-restart list first, exactly like the panel.
    core._mc_mark_keepalive(name, False)
    task = core.mc_restart_tasks.pop(name, None)
    if task is not None and not task.done():
        task.cancel()
    core.mc_restart_attempts.pop(name, None)
    proc = core.mc_processes.get(name)
    if not proc or proc.returncode is not None:
        raise ToolError("Server is not running")
    try:
        proc.stdin.write(b"save-all flush\n")
        await proc.stdin.drain()
    except Exception:
        pass
    await asyncio.sleep(1)
    try:
        proc.stdin.write(b"stop\n")
        await proc.stdin.drain()
    except Exception:
        proc.kill()
    return f"Stop requested for '{name}'."


async def _tool_send_command(args):
    name = str(args.get("name") or "")
    _server_dir(name)
    command = str(args.get("command") or "").strip()
    if not command:
        raise ToolError("command is required")
    if not _is_running(name):
        raise ToolError("Server is not running")
    timeout = float(args.get("timeout_seconds") or 4.0)
    timeout = min(max(timeout, 0.1), 15.0)
    lines = await core._mc_run_command_capture(
        name, command, timeout=timeout, silent=False, tail=0.6)
    return "\n".join(lines)


async def _tool_read_console(args):
    name = str(args.get("name") or "")
    _server_dir(name)
    limit = int(args.get("limit") or 60)
    limit = min(max(limit, 1), 500)
    lines = [text for _n, text in core.mc_console_buffers.get(name, [])[-limit:]]
    return "\n".join(lines) if lines else "(console is empty)"


async def _tool_list_players(args):
    name = str(args.get("name") or "")
    _server_dir(name)
    online = await core._mc_get_live_players(name)
    known = set(online)
    server_dir = core._mc_safe_server_dir(name)
    if server_dir:
        try:
            with open(os.path.join(server_dir, "usercache.json"), "r", encoding="utf-8") as fh:
                for entry in json.load(fh):
                    player_name = str(entry.get("name", ""))
                    if player_name:
                        known.add(player_name)
        except Exception:
            pass
    players = [{"name": p, "online": p in online} for p in sorted(known, key=str.lower)]
    return _json({"online": online, "players": players})


async def _tool_list_backups(args):
    name = str(args.get("name") or "")
    _server_dir(name)
    return _json({"backups": _backup_listing(name)})


async def _tool_create_backup(args):
    name = str(args.get("name") or "")
    server_dir = _server_dir(name)
    if _is_running(name):
        await core._mc_run_command_capture(name, "save-all flush", timeout=3.0, silent=True)
    try:
        path = await asyncio.to_thread(core._mc_create_backup, name, server_dir)
    except Exception as exc:
        raise ToolError(str(exc))
    return f"Created backup '{os.path.basename(path)}' for '{name}'."


async def _tool_list_files(args):
    name = str(args.get("name") or "")
    server_dir = _server_dir(name)
    rel = _clean_path(args.get("path") or "")
    target = core._mc_resolve_server_path(server_dir, rel)
    if not target or not os.path.isdir(target):
        raise ToolError("Folder not found")
    entries = []
    try:
        with os.scandir(target) as iterator:
            for item in iterator:
                entry = core._mc_file_entry(
                    item.path, core._mc_join_rel_path(rel, item.name))
                if entry:
                    entries.append(entry)
    except OSError as exc:
        raise ToolError(str(exc))
    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
    return _json({"path": rel, "entries": entries})


async def _tool_read_file(args):
    name = str(args.get("name") or "")
    server_dir = _server_dir(name)
    rel = _clean_path(args.get("path") or "")
    if not rel:
        raise ToolError("path is required")
    target = core._mc_resolve_server_path(server_dir, rel)
    if not target or not os.path.isfile(target):
        raise ToolError("File not found")
    try:
        size = os.path.getsize(target)
        if size > core.MC_FILE_EDIT_LIMIT:
            raise ToolError("File is larger than 2 MB - too big to return.")
        with open(target, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise ToolError(str(exc))
    if b"\x00" in data:
        raise ToolError("Binary file - cannot be returned as text.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError("File is not valid UTF-8.")


async def _tool_list_mods(args):
    name = str(args.get("name") or "")
    server_dir = _server_dir(name)
    mods_dir = core._mc_resolve_server_path(server_dir, "mods")
    if not mods_dir or not os.path.isdir(mods_dir):
        return _json({"mods": []})
    mods = []
    for filename in sorted(os.listdir(mods_dir)):
        if filename.endswith(".jar"):
            path = os.path.join(mods_dir, filename)
            mods.append({"name": filename, "size": os.path.getsize(path)})
    return _json({"mods": mods})


async def _tool_list_commands(args):
    name = str(args.get("name") or "")
    _server_dir(name)
    if not _is_running(name):
        raise ToolError("Server is not running - commands come from a live `help`.")
    cached = core.mc_commands_cache.get(name)
    if cached and cached[0] > time.monotonic():
        commands = cached[1]
    else:
        lines = await core._mc_run_command_capture(
            name, "help", timeout=4.0, silent=True, tail=2.5)
        commands = core._mc_parse_help(lines)
        if commands:
            core.mc_commands_cache[name] = (time.monotonic() + 600, commands)
    return _json({"commands": commands})


TOOL_HANDLERS = {
    "list_servers": _tool_list_servers,
    "server_status": _tool_server_status,
    "start_server": _tool_start_server,
    "stop_server": _tool_stop_server,
    "send_command": _tool_send_command,
    "read_console": _tool_read_console,
    "list_players": _tool_list_players,
    "list_backups": _tool_list_backups,
    "create_backup": _tool_create_backup,
    "list_files": _tool_list_files,
    "read_file": _tool_read_file,
    "list_mods": _tool_list_mods,
    "list_commands": _tool_list_commands,
    "fs_list": _tool_fs_list,
    "fs_read": _tool_fs_read,
    "fs_write": _tool_fs_write,
    "fs_mkdir": _tool_fs_mkdir,
    "fs_delete": _tool_fs_delete,
    "fs_move": _tool_fs_move,
    "fs_copy": _tool_fs_copy,
    "fs_info": _tool_fs_info,
    "fs_drives": _tool_fs_drives,
    "fs_search": _tool_fs_search,
    "fs_run": _tool_fs_run,
}


def _obj(properties, required=None):
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


_NAME = {"name": {"type": "string", "description": "Exact server name from list_servers."}}

TOOLS = [
    {
        "name": "list_servers",
        "description": "List every Minecraft server on the panel with its running "
                       "state, loader and version.",
        "inputSchema": _obj({}),
    },
    {
        "name": "server_status",
        "description": "Detailed status for one server: running, auto-restart, "
                       "loader, version, online players, backup count and the "
                       "recent console tail.",
        "inputSchema": _obj(dict(_NAME), ["name"]),
    },
    {
        "name": "start_server",
        "description": "Start a server (installing it first if needed) and mark it "
                       "to auto-restart after crashes.",
        "inputSchema": _obj(dict(_NAME, loader={
            "type": "string", "enum": ["fabric", "forge", "paper"],
            "description": "Loader to install if the server has no jar yet. "
                           "Ignored when .loader already exists.",
        }), ["name"]),
    },
    {
        "name": "stop_server",
        "description": "Gracefully stop a running server (saves the world first) "
                       "and clear its auto-restart marker.",
        "inputSchema": _obj(dict(_NAME), ["name"]),
    },
    {
        "name": "send_command",
        "description": "Run a console command on a running server and return the "
                       "output it produced.",
        "inputSchema": _obj(dict(_NAME, command={
            "type": "string", "description": "Command without the leading slash, e.g. 'list' or 'say hi'.",
        }, timeout_seconds={
            "type": "number", "description": "Seconds to wait for output (0.1-15, default 4).",
        }), ["name", "command"]),
    },
    {
        "name": "read_console",
        "description": "Return the most recent console lines for a server.",
        "inputSchema": _obj(dict(_NAME, limit={
            "type": "integer", "description": "How many trailing lines (1-500, default 60).",
        }), ["name"]),
    },
    {
        "name": "list_players",
        "description": "List players known to a server, marking who is online right now.",
        "inputSchema": _obj(dict(_NAME), ["name"]),
    },
    {
        "name": "list_backups",
        "description": "List a server's backups (backup1, backup2, ... folders) "
                       "with size and creation time.",
        "inputSchema": _obj(dict(_NAME), ["name"]),
    },
    {
        "name": "create_backup",
        "description": "Create a new folder backup of a server now.",
        "inputSchema": _obj(dict(_NAME), ["name"]),
    },
    {
        "name": "list_files",
        "description": "List files and folders inside a server directory.",
        "inputSchema": _obj(dict(_NAME, path={
            "type": "string",
            "description": "Folder path inside the server, e.g. '' for the root or 'mods'.",
        }), ["name"]),
    },
    {
        "name": "read_file",
        "description": "Read a small text/config file from a server (max 2 MB, UTF-8).",
        "inputSchema": _obj(dict(_NAME, path={
            "type": "string", "description": "File path inside the server, e.g. 'server.properties'.",
        }), ["name", "path"]),
    },
    {
        "name": "list_mods",
        "description": "List the mod jars installed in a server's mods folder.",
        "inputSchema": _obj(dict(_NAME), ["name"]),
    },
    {
        "name": "list_commands",
        "description": "Every command a running server knows, including commands "
                       "added by installed mods (cached for 10 minutes).",
        "inputSchema": _obj(dict(_NAME), ["name"]),
    },
    {
        "name": "fs_list",
        "description": "List files and folders in any directory on the host PC.",
        "inputSchema": _obj({
            "path": {"type": "string", "description": "Absolute directory path, e.g. 'C:\\\\Users\\\\admin\\\\Downloads'."},
        }, ["path"]),
    },
    {
        "name": "fs_read",
        "description": "Read a text file from anywhere on the host PC (max 2 MB, UTF-8).",
        "inputSchema": _obj({
            "path": {"type": "string", "description": "Absolute file path."},
        }, ["path"]),
    },
    {
        "name": "fs_write",
        "description": "Write (or append to) a text file anywhere on the host PC.",
        "inputSchema": _obj({
            "path": {"type": "string", "description": "Absolute file path."},
            "content": {"type": "string", "description": "Text to write."},
            "append": {"type": "boolean", "description": "Append instead of overwriting (default false)."},
        }, ["path", "content"]),
    },
    {
        "name": "fs_mkdir",
        "description": "Create a new directory (and any missing parents) on the host PC.",
        "inputSchema": _obj({
            "path": {"type": "string", "description": "Absolute directory path to create."},
        }, ["path"]),
    },
    {
        "name": "fs_delete",
        "description": "Delete a file or directory on the host PC. Directories need recursive: true.",
        "inputSchema": _obj({
            "path": {"type": "string", "description": "Absolute path to delete."},
            "recursive": {"type": "boolean", "description": "Required to delete non-empty directories (default false)."},
        }, ["path"]),
    },
    {
        "name": "fs_move",
        "description": "Move or rename a file or directory on the host PC.",
        "inputSchema": _obj({
            "source": {"type": "string", "description": "Absolute source path."},
            "destination": {"type": "string", "description": "Absolute destination path (or an existing folder to move into)."},
        }, ["source", "destination"]),
    },
    {
        "name": "fs_copy",
        "description": "Copy a file or directory on the host PC. Directories need recursive: true.",
        "inputSchema": _obj({
            "source": {"type": "string", "description": "Absolute source path."},
            "destination": {"type": "string", "description": "Absolute destination path."},
            "recursive": {"type": "boolean", "description": "Required to copy directories (default false)."},
        }, ["source", "destination"]),
    },
    {
        "name": "fs_info",
        "description": "Stat a path on the host PC: type, size, created/modified times.",
        "inputSchema": _obj({
            "path": {"type": "string", "description": "Absolute path."},
        }, ["path"]),
    },
    {
        "name": "fs_drives",
        "description": "List the host PC's drives with used and free space.",
        "inputSchema": _obj({}),
    },
    {
        "name": "fs_search",
        "description": "Search a directory tree on the host PC for files/folders matching "
                       "a name pattern (e.g. '*.log').",
        "inputSchema": _obj({
            "root": {"type": "string", "description": "Absolute directory to search under."},
            "pattern": {"type": "string", "description": "Case-insensitive glob pattern, e.g. '*.jar' (default '*')."},
            "max_results": {"type": "integer", "description": "Cap on results, 1-500 (default 50)."},
        }, ["root"]),
    },
    {
        "name": "fs_run",
        "description": "Run a shell command on the host PC and return its output. "
                       "Use for anything the file tools can't express.",
        "inputSchema": _obj({
            "command": {"type": "string", "description": "Shell command line to execute."},
            "cwd": {"type": "string", "description": "Absolute working directory (default: user home)."},
            "timeout_seconds": {"type": "number", "description": "Max runtime, 1-300 (default 30)."},
        }, ["command"]),
    },
]
