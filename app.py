import hashlib
import hmac
import html
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from contextlib import closing
from email.message import EmailMessage
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs
from wsgiref.simple_server import make_server

ROOT = Path(__file__).resolve().parent
DB = Path(os.getenv("SANTA_DB", ROOT / "data" / "santa.sqlite3"))
PASSWORD = os.getenv("ADMIN_PASSWORD", "")
SECRET = os.getenv("SESSION_SECRET", "")
INVITE = os.getenv("INVITE_CODE", "")
PRODUCTION = os.getenv("HTTPS_ONLY") == "1"
SHARE_ON_WIFI = os.getenv("SHARE_ON_WIFI") == "1"
BUDGET = os.getenv("GIFT_BUDGET", "To be confirmed")
EXCHANGE = os.getenv("EXCHANGE_DATE", "To be confirmed")
STYLE = (ROOT / "style.css").read_bytes()
RANDOM = secrets.SystemRandom()
CAPACITY = 44

if len(PASSWORD) < 12 or len(SECRET) < 32:
    raise RuntimeError("Set ADMIN_PASSWORD (12+ characters) and SESSION_SECRET (32+ characters).")
if (PRODUCTION or SHARE_ON_WIFI) and len(INVITE) < 12:
    raise RuntimeError("Set INVITE_CODE (12+ characters) for shared registration.")

DB.parent.mkdir(parents=True, exist_ok=True)


def connect():
    db = sqlite3.connect(DB, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


with closing(connect()) as db, db:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS event (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL CHECK (state IN ('open', 'closed', 'drawn'))
        );
        INSERT OR IGNORE INTO event (id, state) VALUES (1, 'open');
        CREATE TABLE IF NOT EXISTS participant (
            number INTEGER PRIMARY KEY CHECK (number BETWEEN 1 AND 50),
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            recipient INTEGER UNIQUE REFERENCES participant(number)
                CHECK (recipient != number),
            delivery TEXT NOT NULL DEFAULT 'Pending'
                CHECK (delivery IN ('Pending', 'Sending', 'Accepted', 'Retry'))
        );
    """)
    db.execute("BEGIN IMMEDIATE")
    if not any(row['name'] == 'draw_revision' for row in db.execute("PRAGMA table_info(event)")):
        db.execute("ALTER TABLE event ADD COLUMN draw_revision INTEGER NOT NULL DEFAULT 0")


def esc(value):
    return html.escape(str(value), quote=True)


def sign(value):
    return hmac.new(SECRET.encode(), value.encode(), hashlib.sha256).hexdigest()


def equal(left, right):
    return secrets.compare_digest(left.encode(), right.encode())


def session(env):
    try:
        cookie = SimpleCookie(env.get("HTTP_COOKIE", "")).get("santa_admin")
        if cookie:
            value, signature = cookie.value.split(".")
            stamp, _ = value.split("-", 1)
            if int(stamp) > time.time() and equal(signature, sign(value)):
                return value
    except (ValueError, TypeError):
        pass
    return ""


def session_header(value="", age=0):
    secure = "; Secure" if PRODUCTION else ""
    signed = f"{value}.{sign(value)}" if value else ""
    return ("Set-Cookie", f"santa_admin={signed}; Max-Age={age}; Path=/admin; HttpOnly; SameSite=Strict{secure}")


def response(start, markup="", status="200 OK", headers=(), mime="text/html; charset=utf-8"):
    content = markup.encode() if isinstance(markup, str) else markup
    start(status, [
        ("Content-Type", mime), ("Content-Length", str(len(content))),
        ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "same-origin"),
        ("Content-Security-Policy", "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"),
        *headers,
    ])
    return [content]


def page(start, title, body, status="200 OK"):
    return response(start, f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} | Secret Santa 2026</title><link rel="stylesheet" href="/style.css"></head>
<body><header><a class="brand" href="/"><span aria-hidden="true">✦</span> Secret Santa <small>2026</small></a>
<a href="/admin">Organizer</a></header><main>{body}</main><footer>Secret Santa 2026</footer></body></html>""", status)


def redirect(start, target, headers=()):
    return response(start, status="303 See Other", headers=[("Location", target), *headers])


def event_state(db):
    return db.execute("SELECT state FROM event WHERE id = 1").fetchone()["state"]


def join_page(start, db, error="", form=None, status="200 OK"):
    form = form or {}
    taken = {row["number"] for row in db.execute("SELECT number FROM participant")}
    state = event_state(db)
    details = f'<dl><div><dt>Gift budget</dt><dd>{esc(BUDGET)}</dd></div><div><dt>Exchange date</dt><dd>{esc(EXCHANGE)}</dd></div></dl>'
    hero = f"""<section class="hero"><div class="ornament" aria-hidden="true">✦</div>
<h1>Secret Santa<br>Gift Exchange</h1><p>Pick a number and join the draw. After registration closes, your gift recipient will arrive by private email.</p>{details}</section>"""
    if state != "open" or len(taken) >= CAPACITY:
        message = "Registration is full." if state == "open" else "Registration is closed."
        return page(start, "Registration", hero + f'<section class="card"><h2>{message}</h2></section>', status)
    tiles = []
    for number in range(1, CAPACITY + 1):
        if number in taken:
            tiles.append(f'<span class="taken" aria-label="Number {number} taken">{number}</span>')
        else:
            checked = " checked" if form.get("number") == str(number) else ""
            tiles.append(f'<label class="tile"><input required type="radio" name="number" value="{number}"{checked}><span>{number}</span></label>')
    invite_field = '<label>Invite code<input name="invite" required maxlength="200" autocomplete="off"></label>' if INVITE else ""
    error_block = f'<p class="alert" role="alert">{esc(error)}</p>' if error else ""
    return page(start, "Join the exchange", hero + f"""<section class="card"><h2>Join the exchange</h2>{error_block}
<form method="post" action="/join"><div class="fields">
<label>Full name<input name="name" required maxlength="100" autocomplete="name" value="{esc(form.get('name', ''))}"></label>
<label>Email address<input name="email" required type="email" maxlength="254" autocomplete="email" value="{esc(form.get('email', ''))}"></label>
{invite_field}</div><fieldset><legend>Choose your number</legend>
<p class="muted">{CAPACITY-len(taken)} of {CAPACITY} participant spots available</p><div class="numbers">{''.join(tiles)}</div></fieldset>
<button>Reserve my number</button></form></section>""", status)


def reserve(db, form):
    name = form.get("name", "").strip()
    email = form.get("email", "").strip().lower()
    number = form.get("number", "")
    if INVITE and not equal(form.get("invite", ""), INVITE):
        return "Enter the invite code from your organizer."
    if not name or len(name) > 100 or not name.isprintable():
        return "Enter a valid name."
    if len(email) > 254 or not re.fullmatch(r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+", email, re.I | re.ASCII):
        return "Enter a valid email address."
    if not re.fullmatch(r"[1-9][0-9]?", number) or int(number) > CAPACITY:
        return "Choose an available number."
    with db:
        db.execute("BEGIN IMMEDIATE")
        if event_state(db) != "open":
            return "Registration is closed."
        if db.execute("SELECT COUNT(*) FROM participant").fetchone()[0] >= CAPACITY:
            return "Registration is full."
        if db.execute("SELECT 1 FROM participant WHERE number = ?", (number,)).fetchone():
            return "That number was just taken. Choose another."
        if db.execute("SELECT 1 FROM participant WHERE email = ?", (email,)).fetchone():
            return "This email already has a reservation. Contact the organizer for changes."
        db.execute("INSERT INTO participant (number, name, email) VALUES (?, ?, ?)", (number, name, email))
    return ""


def draw(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if event_state(db) != "closed":
            return "Close registration before running the draw."
        numbers = [row["number"] for row in db.execute("SELECT number FROM participant")]
        if len(numbers) < 2:
            return "The draw needs at least two participants."
        if len(numbers) > CAPACITY:
            return f"Reduce the participant list to {CAPACITY} before running the draw."
        RANDOM.shuffle(numbers)
        assignments = zip(numbers[1:] + numbers[:1], numbers)
        db.executemany("UPDATE participant SET recipient = ? WHERE number = ?", assignments)
        db.execute("UPDATE event SET state = 'drawn', draw_revision = draw_revision + 1 WHERE id = 1")
    return "Draw saved. Review the assignments before sending emails."


def mail_config():
    return os.getenv("SMTP_HOST"), os.getenv("SMTP_FROM")


def send_assignments(db, number=None):
    host, sender = mail_config()
    if not host or not sender:
        return "Configure SMTP_HOST and SMTP_FROM to send emails."
    if event_state(db) != "drawn":
        return "Run the draw before sending emails."
    rows = db.execute("""
        SELECT p.number, p.name, p.email, r.name AS recipient, e.draw_revision
        FROM participant p JOIN participant r ON r.number = p.recipient
        JOIN event e ON e.id = 1 AND e.state = 'drawn'
        WHERE p.delivery IN ('Pending', 'Retry') AND (? IS NULL OR p.number = ?)
        ORDER BY p.number
    """, (number, number)).fetchall()
    if not rows:
        return "There are no pending emails in this selection."
    mode = os.getenv("SMTP_SECURITY", "starttls")
    if mode not in {"starttls", "ssl", "plain"} or (mode == "plain" and PRODUCTION):
        return "Select starttls or ssl for online email delivery."
    client = None
    try:
        port = int(os.getenv("SMTP_PORT", "465" if mode == "ssl" else "587"))
        context = ssl.create_default_context()
        if mode == "ssl":
            client = smtplib.SMTP_SSL(host, port, timeout=8, context=context)
        else:
            client = smtplib.SMTP(host, port, timeout=8)
            if mode == "starttls":
                client.starttls(context=context)
        if os.getenv("SMTP_USER"):
            client.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        sent = failed = 0
        for row in rows:
            with db:
                claimed = db.execute("""
                    UPDATE participant SET delivery = 'Sending'
                    WHERE number = ? AND delivery IN ('Pending', 'Retry')
                    AND EXISTS (SELECT 1 FROM event WHERE id = 1 AND state = 'drawn' AND draw_revision = ?)
                """, (row["number"], row["draw_revision"])).rowcount
            if not claimed:
                continue
            try:
                message = EmailMessage()
                message["From"] = sender
                message["To"] = row["email"]
                message["Subject"] = "Your Secret Santa 2026 assignment"
                message.set_content(
                    f"Hi {row['name']},\n\n"
                    f"Your chosen Secret Santa code is {row['number']}.\n"
                    f"Code {row['number']} is linked to {row['recipient']}, the person you’ll give a gift to.\n\n"
                    f"Gift budget: {BUDGET}\nGift exchange: {EXCHANGE}\n\n"
                    "Please keep your recipient a secret until the exchange.\n"
                )
                client.send_message(message)
            except (OSError, smtplib.SMTPException, ValueError):
                delivery = "Retry"
                failed += 1
            else:
                delivery = "Accepted"
                sent += 1
            with db:
                db.execute("UPDATE participant SET delivery = ? WHERE number = ?", (delivery, row["number"]))
            if not client.sock:
                break
        return f"Emails accepted by mail server: {sent}. Failed or unconfirmed attempts: {failed}."
    except (OSError, smtplib.SMTPException, KeyError, ValueError):
        return "Could not connect or sign in to the mail server. Check the SMTP settings before retrying."
    finally:
        if client:
            client.close()


def action(token, name, label, number=None):
    number_field = f'<input type="hidden" name="number" value="{number}">' if number is not None else ""
    return f"""<form method="post" action="/admin/action">
<input type="hidden" name="csrf" value="{esc(sign('csrf:' + token))}">
<input type="hidden" name="action" value="{esc(name)}">{number_field}<button>{esc(label)}</button></form>"""


def admin_page(start, db, token, notice="", status="200 OK"):
    state = event_state(db)
    rows = db.execute("""
        SELECT p.*, r.name AS recipient_name
        FROM participant p LEFT JOIN participant r ON r.number = p.recipient
        ORDER BY p.number
    """).fetchall()
    controls = {
        "open": [("close", "Close registration")],
        "closed": [("reopen", "Reopen registration"), ("draw", "Run draw")],
        "drawn": [("send", "Send pending emails")],
    }[state]
    buttons = "".join(action(token, key, label) for key, label in [*controls, ("logout", "Sign out")])
    notice_block = f'<p class="alert" role="status">{esc(notice)}</p>' if notice else ""
    table = []
    for row in rows:
        retry = ""
        if state == "drawn" and row["delivery"] in ("Pending", "Retry"):
            retry = action(token, "send_one", "Send" if row["delivery"] == "Pending" else "Retry", row["number"])
        removal = action(token, "remove", "Remove", row["number"]) if state == "closed" else ""
        table.append(f"""<tr><td>{row['number']}</td><td>{esc(row['name'])}<br><small>{esc(row['email'])}</small></td>
<td>{esc(row['recipient_name'] or '—')}</td><td>{esc(row['delivery'] if state == 'drawn' else '—')}{retry}{removal}</td></tr>""")
    hint = {
        "open": "Close registration when your guest list is ready.",
        "closed": "Check the participant list before running the draw. Running the draw locks the final list.",
        "drawn": "Review the assignments below, then send one private email to each participant.",
    }[state]
    if state == "drawn" and not all(mail_config()):
        hint += " Configure the mail server before sending."
    records = "".join(table) or '<tr><td colspan="4">No registrations yet.</td></tr>'
    reset_controls = ""
    if rows:
        redraw = '<option value="redraw">Reset assignments and keep registrations and numbers</option>' if state == "drawn" else ""
        reset_controls = f"""<details><summary>Start a new draw or number selection</summary>
<p>Resetting assignments lets you run a new draw. Starting fresh removes all current registrations and lets participants choose again. If emails were already sent, tell participants that the previous assignments are cancelled.</p>
<form method="post" action="/admin/action">
<input type="hidden" name="csrf" value="{esc(sign('csrf:' + token))}">
<input type="hidden" name="action" value="reset">
<label>Choose an option <select name="mode" required><option value="">Select an option</option>
{redraw}<option value="fresh">Clear registrations and reopen number selection</option></select></label>
<p><label><input type="checkbox" name="confirm" value="yes" required> I confirm this reset.</label></p>
<button>Reset</button></form></details>"""
    return page(start, "Organizer", f"""<section class="card dashboard"><h1>Organizer dashboard</h1>
<p><strong>{len(rows)} / {CAPACITY} registered</strong> · {esc(state.capitalize())}</p><p>{esc(hint)}</p>
{notice_block}<div class="actions">{buttons}</div><h2>Participants</h2><div class="table-scroll">
<table><thead><tr><th>Number</th><th>Participant</th><th>Recipient</th><th>Email / actions</th></tr></thead>
<tbody>{records}</tbody></table></div>{reset_controls}</section>""", status)


def login_page(start, error="", status="200 OK"):
    alert = f'<p class="alert" role="alert">{esc(error)}</p>' if error else ""
    return page(start, "Organizer sign-in", f"""<section class="card login"><h1>Organizer sign-in</h1>{alert}
<form method="post"><label>Password<input type="password" name="password" required autocomplete="current-password"></label>
<button>Sign in</button></form></section>""", status)


def admin_action(db, form):
    operation = form.get("action")
    if operation == "draw":
        return draw(db)
    if operation == "send":
        return send_assignments(db)
    if operation == "send_one" and form.get("number", "").isdigit():
        return send_assignments(db, form["number"])
    with db:
        db.execute("BEGIN IMMEDIATE")
        state = event_state(db)
        if operation == "reset":
            mode = form.get("mode")
            if form.get("confirm") != "yes" or mode not in {"redraw", "fresh"}:
                return "Choose a reset option and confirm it."
            if mode == "redraw" and state != "drawn":
                return "Run a draw before resetting assignments."
            if db.execute("SELECT 1 FROM participant WHERE delivery = 'Sending'").fetchone():
                return "An email is in progress. Resolve any emails marked Sending before resetting."
            db.execute("UPDATE participant SET recipient = NULL, delivery = 'Pending'")
            if mode == "fresh":
                db.execute("DELETE FROM participant")
                db.execute("UPDATE event SET state = 'open' WHERE id = 1")
                return "Registrations cleared. Participants can choose new numbers."
            db.execute("UPDATE event SET state = 'closed' WHERE id = 1")
            return "Assignments cleared. Click Run draw to create new assignments."
        if operation == "close" and state == "open":
            db.execute("UPDATE event SET state = 'closed' WHERE id = 1")
            return "Registration closed."
        if operation == "reopen" and state == "closed":
            db.execute("UPDATE event SET state = 'open' WHERE id = 1")
            return "Registration reopened."
        if operation == "remove" and state == "closed":
            db.execute("DELETE FROM participant WHERE number = ?", (form.get("number"),))
            return "Participant removed."
    return "This action is unavailable in the current event state."


def app(env, start):
    method, path = env["REQUEST_METHOD"], env["PATH_INFO"]
    if SHARE_ON_WIFI and not PRODUCTION and path.startswith("/admin") and env.get("REMOTE_ADDR") != "127.0.0.1":
        return page(start, "Organizer access", "<h1>Open the organizer dashboard on the computer running the app.</h1>", "403 Forbidden")
    if method == "GET" and path == "/style.css":
        return response(start, STYLE, mime="text/css; charset=utf-8")
    form = {}
    if method == "POST":
        try:
            length = int(env.get("CONTENT_LENGTH") or 0)
            if not 0 < length <= 16384:
                raise ValueError()
            raw = env["wsgi.input"].read(length).decode("utf-8")
            form = {key: values[0] for key, values in parse_qs(raw, keep_blank_values=True, max_num_fields=12).items()}
        except ValueError:
            return page(start, "Invalid submission", "<h1>Invalid submission</h1>", "400 Bad Request")
    with closing(connect()) as db:
        if method == "GET" and path == "/":
            return join_page(start, db)
        if method == "POST" and path == "/join":
            error = reserve(db, form)
            if error:
                return join_page(start, db, error, form, "400 Bad Request")
            return page(start, "Number reserved", f"""<section class="card login"><h1>Number {esc(form['number'])} is yours!</h1>
<p>You're registered. Your private assignment will be emailed after the draw.</p><a href="/">Back to the exchange</a></section>""")
        token = session(env)
        if path == "/admin" and method == "GET":
            return admin_page(start, db, token, flash_message(env, token)) if token else login_page(start)
        if path == "/admin" and method == "POST":
            if not equal(form.get("password", ""), PASSWORD):
                time.sleep(1)
                return login_page(start, "Incorrect password.", "401 Unauthorized")
            value = f"{int(time.time()) + 14400}-{secrets.token_hex(24)}"
            return redirect(start, "/admin", [session_header(value, 14400)])
        if path == "/admin/action" and method == "POST":
            if not token or not equal(form.get("csrf", ""), sign("csrf:" + token)):
                return page(start, "Access denied", '<h1>Access denied</h1><a href="/admin">Organizer sign-in</a>', "403 Forbidden")
            if form.get("action") == "logout":
                return redirect(start, "/admin", [session_header()])
            notice = admin_action(db, form)
            # Post/redirect/get prevents a browser refresh from resubmitting an action.
            nonce = f"{int(time.time()) + 30}-{secrets.token_hex(12)}"
            return redirect(start, "/admin?result=" + nonce, [flash_header(token, nonce, notice)])
    return page(start, "Page missing", '<h1>Page missing</h1><a href="/">Return to registration</a>', "404 Not Found")


def flash_header(token, nonce, notice):
    payload = notice.encode().hex()
    value = f"{nonce}.{payload}.{sign(token + nonce + payload)}"
    secure = "; Secure" if PRODUCTION else ""
    return ("Set-Cookie", f"santa_notice={value}; Path=/admin; Max-Age=30; HttpOnly; SameSite=Strict{secure}")


def flash_message(env, token):
    try:
        query = parse_qs(env.get("QUERY_STRING", ""), max_num_fields=8)
        key = query.get("result", [""])[0]
        cookie = SimpleCookie(env.get("HTTP_COOKIE", "")).get("santa_notice")
        if cookie and key:
            nonce, payload, signature = cookie.value.split(".")
            if nonce == key and int(nonce.split("-")[0]) > time.time():
                if equal(signature, sign(token + nonce + payload)):
                    return bytes.fromhex(payload).decode()
    except ValueError:
        pass
    return ""


if __name__ == "__main__":
    host = "0.0.0.0" if SHARE_ON_WIFI else "127.0.0.1"
    port = int(os.getenv("PORT", "8000"))
    with make_server(host, port, app) as server:
        print(f"Secret Santa is running at http://127.0.0.1:{server.server_port}", flush=True)
        if SHARE_ON_WIFI:
            print(f"Registration also listens on your Wi-Fi IPv4 address on port {server.server_port}.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("Secret Santa stopped.", flush=True)
