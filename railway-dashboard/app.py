"""Private WSGI dashboard. No lookup endpoint, no raw message input."""
import base64
import binascii
import hmac
import html
import io
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from urllib.parse import parse_qs

STYLES = """
:root{color-scheme:dark;font-family:system-ui,sans-serif;background:#0e1726;color:#edf3fc}
*{box-sizing:border-box}body{margin:0}main{max-width:900px;margin:auto;padding:36px 20px}
header{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:24px}
h1{font-size:clamp(1.5rem,4vw,2.2rem);margin:0}h2{font-size:1.1rem;margin:0 0 12px}
small,p{color:#aabbd0;line-height:1.6}section{padding:22px;margin:16px 0;background:#152235;border:1px solid #2e4159;border-radius:16px}
.status{padding:7px 12px;border-radius:20px;background:#233650;white-space:nowrap}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:18px 0}
.stat{background:#192c43;border:1px solid #2e4159;border-radius:12px;padding:14px}
.stat strong{display:block;font-size:1.65rem;margin-top:6px}.green{color:#72e5a8}.red{color:#ff9c9c}.amber{color:#f7d68b}
form{display:flex;gap:10px;flex-wrap:wrap;align-items:center}button,select,input[type=text]{padding:11px 14px;background:#243b58;color:#fff;border:1px solid #426082;border-radius:8px;font:inherit}
button{cursor:pointer;background:#3566a5}a{color:#bfdbff;text-decoration:none}
nav{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:15px}nav a{padding:8px 13px;background:#1e324d;border-radius:8px}
nav a.active{background:#3566a5;color:white}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:13px 8px;border-bottom:1px solid #2b3e56}th{font-size:.8rem;color:#aabbd0}
.qr{background:white;padding:12px;border-radius:12px;width:220px;height:220px;display:block;margin:18px auto}
.empty{padding:25px 0;text-align:center;color:#aabbd0}footer{color:#aabbd0;font-size:.85rem;padding:8px 0}
@media(max-width:560px){main{padding:20px 12px}section{padding:15px}.grid{grid-template-columns:repeat(2,1fr);gap:6px}.stat{padding:8px}.stat strong{font-size:1.3rem}th:last-child,td:last-child{display:none}}
"""
FILTERS = ("all", "registered", "unregistered", "unknown", "pending", "detected")
LABELS = {"registered":"Registered","unregistered":"Unregistered","unknown":"Unknown","pending":"Pending","detected":"Detected (not checked)"}

def read_json(path, fallback):
    try:
        with path.open(encoding="utf-8") as f:
            value = json.load(f)
        return value if isinstance(value, dict) else fallback
    except (OSError, ValueError):
        return fallback

def write_selection(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".selection-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)

def rows_for(state, selection):
    if not selection.get("chat") or state.get("selected") != selection["chat"] or state.get("selected_at") != selection.get("enabled_at"):
        return []
    rows = state.get("entries", [])
    return [r for r in rows if isinstance(r, dict) and r.get("status") in LABELS and isinstance(r.get("number"), str)] if isinstance(rows, list) else []

def safe(text):
    return html.escape(str(text), quote=True)

def chat_label(chat, state, aliases):
    names = state.get("chat_names", {})
    alias = aliases.get(chat) if isinstance(aliases, dict) else None
    synced = names.get(chat) if isinstance(names, dict) else None
    if isinstance(alias, str) and alias.strip():
        return alias
    if isinstance(synced, str) and synced.strip():
        return synced
    suffix = chat.split("@", 1)[0][-4:]
    kind = "Group" if chat.endswith("@g.us") else "Conversation"
    return f"{kind} ending {suffix}"

def document(state, selection, show, csrf, aliases=None):
    aliases = aliases or {}
    conn = str(state.get("connection", "Starting"))
    rows = rows_for(state, selection)
    counts = {key: sum(r["status"] == key for r in rows) for key in LABELS}
    tabs = "".join(f'<a class="{"active" if key == show else ""}" href="/?filter={key}">{safe(LABELS.get(key, "All"))}</a>' for key in FILTERS)
    visible = [r for r in rows if show == "all" or r["status"] == show]
    table = ""
    for row in reversed(visible):
        color = {"registered":"green","unregistered":"red"}.get(row["status"],"amber")
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(row.get("checked_at",0))))
        except (ValueError, OverflowError, TypeError):
            stamp = "—"
        table += f'<tr><td>+{safe(row["number"])}</td><td class="{color}">{LABELS[row["status"]]}</td><td>{safe(stamp)}</td></tr>'
    if not table:
        table = '<tr><td colspan="3" class="empty">No matching numbers yet.</td></tr>'
    qr = ""
    if conn == "Pairing" and state.get("qr") and int(state.get("qr_until", 0)) > time.time():
        qr = '<img class="qr" src="/qr" alt="WhatsApp linked device QR code"><p>On your phone, open WhatsApp → Linked devices → Link a device. Scan this QR code.</p>'
    connection_controls = ""
    detail = state.get("bridge_detail")
    if conn in ("Bridge stopped", "Reconnecting") and isinstance(detail, str):
        connection_controls += f'<p>{safe(detail)}</p>'
    if conn == "Bridge stopped":
        connection_controls += f'<form method="post" action="/reconnect"><input type="hidden" name="csrf" value="{safe(csrf)}"><button type="submit">Reconnect WhatsApp</button></form><p>If this fails again, check the Railway deployment logs. Your linked session is not deleted.</p>'
    selected = selection.get("chat", "")
    chats = state.get("chats", [])
    options = "".join(f'<option value="{safe(chat)}" {"selected" if selected == chat else ""}>{safe(chat_label(chat,state,aliases))}</option>' for chat in chats if isinstance(chat, str))
    chat_form = f'<form method="post" action="/select"><input type="hidden" name="csrf" value="{safe(csrf)}"><select name="chat" required><option value="">Select a conversation</option>{options}</select><button type="submit">Start / change</button></form>'
    if selected:
        chat_form += f'<p>Active: {safe(chat_label(selected,state,aliases))}</p><form method="post" action="/stop"><input type="hidden" name="csrf" value="{safe(csrf)}"><button type="submit">Stop filtering</button></form>'
        if selected in chats:
            current_name = aliases.get(selected, "")
            chat_form += f'<form method="post" action="/rename"><input type="hidden" name="csrf" value="{safe(csrf)}"><input type="hidden" name="chat" value="{safe(selected)}"><input type="text" name="name" maxlength="80" value="{safe(current_name)}" placeholder="Custom conversation name" aria-label="Custom conversation name"><button type="submit">Save name</button></form>'
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="12"><title>Personal number dashboard</title><style>{STYLES}</style></head><body><main>
<header><div><h1>Number dashboard</h1><small>Your linked account</small></div><span class="status">{safe(conn)}</span></header>
<section><h2>WhatsApp connection</h2>{qr}{connection_controls}<p>Pair your own account. To disconnect permanently, remove the companion from Linked devices on your phone.</p></section>
<section><h2>Conversation</h2><p>Your own WhatsApp conversation (Message yourself) is selected automatically after linking. Send multiple international-format numbers on separate lines to detect them and remove duplicates. To check registration for a contact you have permission to verify, send that number alone in a separate message. To switch to another conversation, send a message there first, then select it here.</p>{chat_form}<p>New outgoing messages only. Multiline detection is local, not a registration check. Six individual checks per hour; uncertain responses remain Unknown.</p></section>
<div class="grid"><div class="stat">Registered<strong class="green">{counts["registered"]}</strong></div><div class="stat">Unregistered<strong class="red">{counts["unregistered"]}</strong></div><div class="stat">Unknown / pending<strong class="amber">{counts["unknown"]+counts["pending"]}</strong></div><div class="stat">Detected<strong>{counts["detected"]}</strong></div></div>
<section><h2>Numbers</h2><nav>{tabs}</nav><table><thead><tr><th>Phone number</th><th>Status</th><th>Updated</th></tr></thead><tbody>{table}</tbody></table></section>
<footer>Private session · No raw message archive · Results refresh automatically.</footer></main></body></html>'''

def create_app(password=None, runtime=None):
    password = os.environ.get("DASHBOARD_PASSWORD", "") if password is None else password
    if len(password) < 4:
        raise RuntimeError("Set DASHBOARD_PASSWORD to at least four characters")
    runtime = Path(runtime or os.environ.get("DASHBOARD_RUNTIME", "/run/number-dashboard"))
    csrf = secrets.token_urlsafe(32)
    expected = ("admin:" + password).encode()
    failures = 0
    locked_until = 0.0
    failure_lock = threading.Lock()

    def authenticate(authorization):
        nonlocal failures, locked_until
        if not authorization:
            return "missing", 0
        with failure_lock:
            now = time.monotonic()
            if locked_until > now:
                return "limited", max(1, int(locked_until - now) + 1)
            try:
                scheme, encoded = authorization.split(" ", 1)
                authorized = scheme.lower() == "basic" and hmac.compare_digest(
                    base64.b64decode(encoded, validate=True), expected
                )
            except (ValueError, binascii.Error):
                authorized = False
            if authorized:
                failures = 0
                locked_until = 0.0
                return "ok", 0
            failures += 1
            if failures % 5 == 0:
                locked_until = now + min(3600, 60 * 5 ** min(failures // 5 - 1, 3))
            return "invalid", 0

    def app(env, start):
        def response(code, body=b"", content_type="text/plain; charset=utf-8", extra=()):
            if isinstance(body, str):
                body = body.encode("utf-8")
            start(code, [("Content-Type",content_type),("Content-Length",str(len(body))),
                         ("Cache-Control","no-store"),("X-Content-Type-Options","nosniff"),
                         ("X-Frame-Options","DENY"),("Referrer-Policy","no-referrer"),
                         ("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
                         *extra])
            return [body]
        path, method = env.get("PATH_INFO", "/"), env.get("REQUEST_METHOD","GET")
        if path == "/health" and method == "GET":
            return response("200 OK","ok")
        outcome, retry_after = authenticate(env.get("HTTP_AUTHORIZATION", ""))
        if outcome == "limited":
            return response("429 Too Many Requests", "Too many failed sign-ins. Try again later.", extra=[("Retry-After", str(retry_after))])
        if outcome != "ok":
            return response("401 Unauthorized","Authentication required",extra=[("WWW-Authenticate",'Basic realm="Personal number dashboard", charset="UTF-8"')])
        state = read_json(runtime/"state.json", {})
        selection = read_json(runtime/"selection.json", {})
        aliases = read_json(runtime/"aliases.json", {})
        if path == "/qr" and method == "GET":
            if state.get("connection") != "Pairing" or state.get("qr_until", 0) <= time.time() or not isinstance(state.get("qr"), str):
                return response("404 Not Found","No active QR")
            import qrcode
            from qrcode.image.svg import SvgPathImage
            image = qrcode.make(state["qr"], image_factory=SvgPathImage)
            output = io.BytesIO()
            image.save(output)
            return response("200 OK",output.getvalue(),"image/svg+xml")
        if path in ("/select","/stop","/rename","/reconnect") and method == "POST":
            try:
                length = int(env.get("CONTENT_LENGTH", "0"))
                if not 0 < length <= 4096:
                    return response("400 Bad Request","Invalid request")
                fields = parse_qs(env["wsgi.input"].read(length).decode("utf-8"))
            except (ValueError, UnicodeError):
                return response("400 Bad Request","Invalid request")
            token = fields.get("csrf", [""])[0]
            if not hmac.compare_digest(token.encode(), csrf.encode()):
                return response("403 Forbidden","Invalid request")
            if path == "/reconnect":
                if state.get("connection") != "Bridge stopped":
                    return response("409 Conflict", "Reconnect is available only when the bridge has stopped.")
                write_selection(runtime/"restart-request.json", {"requested_at":int(time.time())})
            elif path == "/select":
                chat = fields.get("chat", [""])[0]
                if state.get("connection") != "Linked" or not chat or chat not in state.get("chats", []):
                    return response("400 Bad Request","Select an available linked conversation")
                if selection.get("chat") != chat:
                    write_selection(runtime/"selection.json", {"chat":chat,"enabled_at":int(time.time())})
            elif path == "/rename":
                chat = fields.get("chat", [""])[0]
                name = fields.get("name", [""])[0].strip()
                if state.get("connection") != "Linked" or chat != selection.get("chat") or chat not in state.get("chats", []):
                    return response("400 Bad Request","Select an available linked conversation")
                if len(name) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in name):
                    return response("400 Bad Request","Invalid conversation name")
                if name:
                    aliases[chat] = name
                else:
                    aliases.pop(chat, None)
                write_selection(runtime/"aliases.json",aliases)
            else:
                write_selection(runtime/"selection.json",{})
            return response("303 See Other",extra=[("Location","/")])
        if path == "/" and method == "GET":
            show = parse_qs(env.get("QUERY_STRING","")).get("filter",["all"])[0]
            if show not in FILTERS:
                show = "all"
            return response("200 OK",document(state,selection,show,csrf,aliases),"text/html; charset=utf-8")
        return response("404 Not Found","Not found")
    return app
