"""Private WSGI dashboard. No lookup endpoint, no raw message input."""
import base64
import binascii
import csv
from email.parser import BytesParser
from email.policy import default as email_policy
import hmac
import html
import io
from itertools import chain, islice
import json
import os
from pathlib import Path
import secrets
import re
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
DASHBOARD_REFRESH_MS = 4000
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_IMPORTED = 100_000
PAGE_SIZE = 100
LABELS = {"registered":"Registered","unregistered":"Unregistered","unknown":"Unknown","pending":"Pending","detected":"Detected (not checked)"}

REFRESH_SCRIPT = """
(() => {
  let edited = false;
  document.addEventListener("input", event => {
    if (event.target.closest("form")) edited = true;
  });
  document.addEventListener("change", event => {
    if (event.target.closest("form")) edited = true;
  });
  window.setInterval(() => {
    if (document.visibilityState !== "visible" || edited || document.activeElement?.closest("form")) return;
    window.location.reload();
  }, REFRESH_INTERVAL);
})();
""".replace("REFRESH_INTERVAL", str(DASHBOARD_REFRESH_MS))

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

def normalize_number(value):
    value = value.strip()
    if not re.fullmatch(r"\+[0-9 ()-]+", value):
        return None
    digits = "".join(c for c in value if c.isascii() and c.isdigit())
    return digits if 8 <= len(digits) <= 15 and not digits.startswith("0") else None

def import_numbers(filename, payload):
    if len(payload) > MAX_UPLOAD_BYTES:
        raise ValueError("File exceeds 8 MiB.")
    content = payload.decode("utf-8-sig")
    stream = io.StringIO(content, newline="")
    if filename.lower().endswith(".txt"):
        values = stream
    elif filename.lower().endswith(".csv"):
        records = csv.reader(stream, strict=True)
        first = next(records, None)
        if first is None:
            return []
        headers = [cell.strip().lower().replace(" ", "_") for cell in first]
        columns = [i for i, h in enumerate(headers) if h in ("phone", "number", "phone_number", "mobile", "mobile_number")]
        if len(columns) == 1:
            idx = columns[0]
            values = (row[idx] for row in records if len(row) > idx)
        elif len(first) <= 1:
            def single_column():
                for row in chain((first,), records):
                    if len(row) > 1:
                        raise ValueError("CSV needs one phone_number column.")
                    if row:
                        yield row[0]
            values = single_column()
        else:
            raise ValueError("CSV needs one phone_number column.")
    else:
        raise ValueError("Choose a TXT or CSV file.")
    unique = {}
    for value in values:
        number = normalize_number(value)
        if number is not None:
            unique[number] = None
            if len(unique) > MAX_IMPORTED:
                raise ValueError("File exceeds 100,000 unique numbers.")
    return list(unique)

def upload_parts(env):
    content_type = env.get("CONTENT_TYPE", "")
    length = int(env.get("CONTENT_LENGTH", "0"))
    if not 0 < length <= MAX_UPLOAD_BYTES + 4096 or not content_type.startswith("multipart/form-data") or any(c in content_type for c in "\r\n"):
        raise ValueError("Choose a TXT or CSV file up to 8 MiB.")
    body = env["wsgi.input"].read(length)
    msg = BytesParser(policy=email_policy).parsebytes(("Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n").encode("ascii") + body)
    if not msg.is_multipart() or msg.defects:
        raise ValueError("Invalid upload.")
    fields = {}
    upload = None
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        data = part.get_payload(decode=True)
        if part.get_content_disposition() != "form-data" or not isinstance(data, bytes):
            raise ValueError("Invalid upload.")
        if name == "file" and upload is None and part.get_filename():
            upload = (part.get_filename(), data)
        elif name in ("csrf", "consent") and name not in fields and len(data) <= 200:
            fields[name] = data.decode("utf-8")
        else:
            raise ValueError("Invalid upload.")
    if upload is None:
        raise ValueError("Choose a TXT or CSV file.")
    return fields, upload

def imported_rows(imports, selection):
    if not selection.get("chat") or imports.get("chat") != selection.get("chat") or imports.get("enabled_at") != selection.get("enabled_at"):
        return {}
    rows = imports.get("numbers", {})
    if not isinstance(rows, dict):
        return {}
    # The private runtime file is populated only by the validated import route.
    return rows

def result_page(state, selection, imports, show, page):
    live = rows_for(state, selection)
    imported = imported_rows(imports, selection)
    seen = {row["number"] for row in live}
    counts = {key: sum(row["status"] == key for row in live) for key in LABELS}
    unmatched = len(imported) - sum(number in imported for number in seen)
    counts["detected"] += unmatched
    total = sum(counts.values()) if show == "all" else counts.get(show, 0)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1,page),pages)
    # Keep confirmed results first. Build only the rows on the requested page.
    visible_live = (row for row in reversed(live) if show == "all" or row["status"] == show)
    visible_imported = (
        {"number":number,"status":"detected","checked_at":imported[number]}
        for number in reversed(imported) if number not in seen
    ) if show in ("all","detected") else ()
    rows = list(islice(chain(visible_live, visible_imported), (page-1)*PAGE_SIZE, page*PAGE_SIZE))
    return counts, rows, total, page, pages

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

def document(state, selection, show, csrf, aliases=None, imports=None, page=1):
    aliases = aliases or {}
    conn = str(state.get("connection", "Starting"))
    imports = imports or {}
    counts, visible, total, page, pages = result_page(state, selection, imports, show, page)
    tabs = "".join(f'<a class="{"active" if key == show else ""}" href="/?filter={key}">{safe(LABELS.get(key, "All"))}</a>' for key in FILTERS)
    table = ""
    for row in visible:
        color = {"registered":"green","unregistered":"red"}.get(row["status"],"amber")
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(row.get("checked_at",0))))
        except (ValueError, OverflowError, TypeError):
            stamp = "—"
        table += f'<tr><td>+{safe(row["number"])}</td><td class="{color}">{LABELS[row["status"]]}</td><td>{safe(stamp)}</td></tr>'
    if not table:
        table = '<tr><td colspan="3" class="empty">No matching numbers yet.</td></tr>'
    pager = ""
    if total:
        first = (page-1)*PAGE_SIZE+1
        last = min(page*PAGE_SIZE,total)
        pager = f'<p>Showing {first:,}–{last:,} of {total:,} · Page {page:,} of {pages:,}</p><nav aria-label="Result pages">'
        if page > 1:
            pager += f'<a href="/?filter={safe(show)}&amp;page=1">First</a><a href="/?filter={safe(show)}&amp;page={page-1}">Previous</a>'
        if page < pages:
            pager += f'<a href="/?filter={safe(show)}&amp;page={page+1}">Next</a><a href="/?filter={safe(show)}&amp;page={pages}">Last</a>'
        pager += "</nav>"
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
    if selected and conn == "Linked":
        imported_count = len(imported_rows(imports, selection))
        upload_form = f'<p><a href="/upload">Choose TXT or CSV file</a></p><p>{imported_count:,} of {MAX_IMPORTED:,} imported numbers · duplicates merged with existing results.</p>'
        if imported_count:
            upload_form += f'<form method="post" action="/clear-upload"><input type="hidden" name="csrf" value="{safe(csrf)}"><button type="submit">Clear uploaded list</button></form>'
    else:
        upload_form = '<p>Link WhatsApp and select a conversation to import numbers into this private session.</p>'
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><script src="/refresh.js" defer></script><title>Personal number dashboard</title><style>{STYLES}</style></head><body><main>
<header><div><h1>Number dashboard</h1><small>Your linked account</small></div><span class="status">{safe(conn)}</span></header>
<section><h2>WhatsApp connection</h2>{qr}{connection_controls}<p>Pair your own account. To disconnect permanently, remove the companion from Linked devices on your phone.</p></section>
<section><h2>Conversation</h2><p>Your own WhatsApp conversation (Message yourself) is selected automatically after linking. Send multiple international-format numbers on separate lines to detect them and remove duplicates. To check registration for a contact you have permission to verify, send that number alone in a separate message. To switch to another conversation, send a message there first, then select it here.</p>{chat_form}<p>New outgoing messages only. Multiline detection is local, not a registration check. Six individual checks per hour; uncertain responses remain Unknown.</p></section>
<section><h2>Upload numbers</h2><p>TXT: one international-format number per line. CSV: a phone_number column. Imported numbers are detected locally; existing individual verification results are matched automatically. No WhatsApp messages are sent or deleted.</p>{upload_form}</section>
<div class="grid"><div class="stat">Registered<strong class="green">{counts["registered"]}</strong></div><div class="stat">Unregistered<strong class="red">{counts["unregistered"]}</strong></div><div class="stat">Unknown / pending<strong class="amber">{counts["unknown"]+counts["pending"]}</strong></div><div class="stat">Detected<strong>{counts["detected"]}</strong></div></div>
<section><h2>Numbers</h2><nav>{tabs}</nav><table><thead><tr><th>Phone number</th><th>Status</th><th>Updated</th></tr></thead><tbody>{table}</tbody></table>{pager}</section>
<footer>Private session · No raw message archive · Refreshes every 4 seconds while active. <a href="/?filter={safe(show)}&amp;page={page}">Refresh now</a></footer></main></body></html>'''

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
    imports_lock = threading.Lock()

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
                         ("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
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
        if path == "/refresh.js" and method == "GET":
            return response("200 OK",REFRESH_SCRIPT,"application/javascript; charset=utf-8")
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
        if path == "/upload" and method == "GET":
            if state.get("connection") != "Linked" or not selection.get("chat"):
                return response("409 Conflict","Link WhatsApp and select a conversation first.")
            page = f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Upload numbers</title><style>{STYLES}</style></head><body><main><p><a href="/">Back to dashboard</a></p><section><h1>Upload numbers</h1><p>TXT: one international-format number per line. CSV: phone_number column. Up to 100,000 unique imported numbers, 8 MiB. Imports do not trigger registration checks.</p><form method="post" action="/upload" enctype="multipart/form-data"><input type="hidden" name="csrf" value="{safe(csrf)}"><input type="file" name="file" accept=".txt,.csv,text/plain,text/csv" required aria-label="Phone number file"><label><input type="checkbox" name="consent" value="yes" required> I have permission to store these contacts.</label><button type="submit">Upload numbers</button></form></section></main></body></html>'''
            return response("200 OK",page,"text/html; charset=utf-8")
        if path == "/upload" and method == "POST":
            try:
                fields, (filename, payload) = upload_parts(env)
                if not hmac.compare_digest(fields.get("csrf","").encode(), csrf.encode()):
                    return response("403 Forbidden","Invalid request")
                if fields.get("consent") != "yes":
                    return response("400 Bad Request","Confirm permission to store the contacts.")
                numbers = import_numbers(filename, payload)
                if not numbers:
                    return response("400 Bad Request","No valid international-format phone numbers found.")
            except (ValueError, UnicodeError, csv.Error):
                return response("400 Bad Request","Invalid TXT or CSV upload. Use international-format numbers with +, at most 100,000 unique numbers and 8 MiB.")
            with imports_lock:
                current = read_json(runtime/"selection.json", {})
                if state.get("connection") != "Linked" or not current.get("chat") or current != selection:
                    return response("409 Conflict","Link WhatsApp and select a conversation first.")
                active = imported_rows(read_json(runtime/"imports.json", {}), current)
                additional = sum(number not in active for number in numbers)
                if len(active) + additional > MAX_IMPORTED:
                    return response("400 Bad Request","The session would exceed 100,000 unique imported numbers. Clear the uploaded list first.")
                stamp = int(time.time())
                for number in numbers:
                    active.setdefault(number, stamp)
                write_selection(runtime/"imports.json", {**current, "numbers":active})
            return response("303 See Other",extra=[("Location","/")])
        if path in ("/select","/stop","/rename","/reconnect","/clear-upload") and method == "POST":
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
            if path == "/clear-upload":
                with imports_lock:
                    (runtime/"imports.json").unlink(missing_ok=True)
            elif path == "/reconnect":
                if state.get("connection") != "Bridge stopped":
                    return response("409 Conflict", "Reconnect is available only when the bridge has stopped.")
                write_selection(runtime/"restart-request.json", {"requested_at":int(time.time())})
            elif path == "/select":
                chat = fields.get("chat", [""])[0]
                if state.get("connection") != "Linked" or not chat or chat not in state.get("chats", []):
                    return response("400 Bad Request","Select an available linked conversation")
                if selection.get("chat") != chat:
                    with imports_lock:
                        write_selection(runtime/"selection.json", {"chat":chat,"enabled_at":int(time.time())})
                        (runtime/"imports.json").unlink(missing_ok=True)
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
                with imports_lock:
                    write_selection(runtime/"selection.json",{})
                    (runtime/"imports.json").unlink(missing_ok=True)
            return response("303 See Other",extra=[("Location","/")])
        if path == "/" and method == "GET":
            query = parse_qs(env.get("QUERY_STRING",""))
            show = query.get("filter",["all"])[0]
            try:
                page = int(query.get("page",["1"])[0])
            except ValueError:
                page = 1
            if show not in FILTERS:
                show = "all"
            imports = read_json(runtime/"imports.json", {})
            return response("200 OK",document(state,selection,show,csrf,aliases,imports,page),"text/html; charset=utf-8")
        return response("404 Not Found","Not found")
    return app
