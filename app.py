"""Hosted payments sandbox with isolated workspaces."""
from contextlib import closing
import csv
from io import StringIO
from datetime import timedelta
from html import escape
import os
from pathlib import Path
import re
import secrets
import sqlite3
from time import time
from uuid import uuid4

from flask import Flask, Response, abort, redirect, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import dwolla
import ledger
import sila
import wallet

DATA = Path(os.environ["DATA_DIR"])
DATA.mkdir(parents=True, exist_ok=True)
USERS = DATA / "users.sqlite3"
with closing(ledger.connect(USERS)) as db:
    db.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL
        )
    """)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS peer_transfers (
            id TEXT NOT NULL,
            sender TEXT NOT NULL REFERENCES users(id),
            recipient TEXT NOT NULL REFERENCES users(id),
            cents INTEGER NOT NULL CHECK(cents > 0),
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (sender, id),
            CHECK(sender <> recipient)
        );
        CREATE INDEX IF NOT EXISTS peer_transfer_recipient ON peer_transfers(recipient);
    """)

with closing(ledger.connect(USERS)) as db, db:
    db.execute("BEGIN IMMEDIATE")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
    for column in ("hide_balances", "session_version"):
        if column not in columns:
            db.execute(f"ALTER TABLE users ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")


with closing(ledger.connect(USERS)) as db:
    db.execute(dwolla.SCHEMA)
    db.executescript(wallet.SCHEMA)
    db.execute("""
        CREATE TABLE IF NOT EXISTS sila_test_customers (
            user_id TEXT PRIMARY KEY REFERENCES users(id),
            handle TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL,
            flow TEXT NOT NULL,
            last_checked INTEGER NOT NULL DEFAULT 0
        )
    """)


def load_secret():
    configured = os.environ.get("SECRET_KEY")
    if configured:
        return configured
    with closing(ledger.connect(USERS)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS app_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        row = db.execute("SELECT value FROM app_settings WHERE name = 'session_secret'").fetchone()
        if row:
            return row["value"]
        secret = secrets.token_urlsafe(48)
        db.execute("INSERT INTO app_settings VALUES ('session_secret', ?)", (secret,))
        return secret


app = Flask(__name__)
app.config.update(
    SECRET_KEY=load_secret(),
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "1") == "1",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    MAX_CONTENT_LENGTH=4096,
)
if len(app.secret_key) < 32:
    raise RuntimeError("SECRET_KEY must contain at least 32 characters.")



@app.after_request
def secure_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'self'; script-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    )
    return response


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def verify_form():
    submitted = request.form.get("token", "")
    if not secrets.compare_digest(submitted.encode(), csrf_token().encode()):
        abort(403)


@app.get("/health")
def health():
    with closing(ledger.connect(USERS)) as db:
        db.execute("SELECT id FROM users LIMIT 1").fetchone()
    return "OK\n"


def auth_form(mode, error=""):
    title = "Create account" if mode == "register" else "Sign in"
    other = '<a href="/login">Sign in</a>' if mode == "register" else '<a href="/register">Create account</a>'
    autocomplete = "new-password" if mode == "register" else "current-password"
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Relay Wallet</title>
<link rel="stylesheet" href="/static/app.css">
<body class="auth-page"><main class="panel auth-box">
{ledger.brand()}<h1>{title}</h1><p class="mode">Simulation</p>
{'<p class="notice" role="status">Password changed. Sign in with your new password.</p>' if mode == "login" and request.args.get("password_changed") == "1" else ""}
{f'<p role="alert">{escape(error)}</p>' if error else ''}
<form class="form" method="post"><input type="hidden" name="token" value="{csrf_token()}">
<label>Email <input name="email" type="email" required autocomplete="username" maxlength="254"></label>
<label>Password <input name="password" type="password" required autocomplete="{autocomplete}" maxlength="128"></label>
<button>{title}</button></form><p class="auth-link">{other}</p></main></body></html>"""


@app.route("/register", methods=["GET", "POST"])
@app.route("/login", methods=["GET", "POST"])
def authenticate():
    mode = request.path[1:]
    if request.method == "GET":
        return auth_form(mode)
    verify_form()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or not 12 <= len(password) <= 128:
        return auth_form(mode, "Enter a valid email and a password of 12 to 128 characters."), 400
    with closing(ledger.connect(USERS)) as db, db:
        if mode == "register":
            user_id = uuid4().hex
            version = 0
            try:
                db.execute("INSERT INTO users (id, email, password_hash) VALUES (?, ?, ?)",
                           (user_id, email, generate_password_hash(password)))
            except sqlite3.IntegrityError:
                return auth_form(mode, "Could not create this account."), 409
        else:
            user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if user is None or not check_password_hash(user["password_hash"], password):
                return auth_form(mode, "Email or password is incorrect."), 401
            user_id = user["id"]
            version = user["session_version"]
    session.clear()
    session["user_id"] = user_id
    session["version"] = version
    session.permanent = True
    return redirect("/", code=303)


@app.post("/logout")
def logout():
    verify_form()
    session.clear()
    return redirect("/login", code=303)


def peer_transfers(db, user_id):
    return db.execute("""
        SELECT * FROM accounts.peer_transfers WHERE sender = ? OR recipient = ?
        ORDER BY rowid DESC
    """, (user_id, user_id)).fetchall()


def peer_balance(rows, user_id):
    return sum(row["cents"] if row["recipient"] == user_id else -row["cents"] for row in rows)


def send_test_funds(db, user_id, data, adjustment):
    transfer_id = data.get("id", "")
    if not re.fullmatch(r"[a-f0-9]{32}", transfer_id):
        raise ValueError("Invalid transaction reference.")
    cents = ledger.amount_cents(data.get("amount", ""))
    email = data.get("recipient", "").strip().lower()
    recipient = db.execute("SELECT id FROM accounts.users WHERE email = ?", (email,)).fetchone()
    if not recipient or recipient["id"] == user_id:
        raise ValueError("Enter the email of another registered user.")
    recipient_id = recipient["id"]
    existing = db.execute("""
        SELECT recipient, cents FROM accounts.peer_transfers WHERE sender = ? AND id = ?
    """, (user_id, transfer_id)).fetchone()
    if existing:
        if (existing["recipient"], existing["cents"]) == (recipient_id, cents):
            return
        raise ValueError("This transfer reference has already been used.")
    available, _, _ = ledger.balances(db.execute("SELECT * FROM transfers"))
    if cents > available + adjustment:
        raise ValueError("Insufficient available funds. Pending funds cannot be sent.")
    db.execute("""
        INSERT INTO accounts.peer_transfers (id, sender, recipient, cents) VALUES (?, ?, ?, ?)
    """, (transfer_id, user_id, recipient_id, cents))


def update_settings(user, data):
    with closing(ledger.connect(USERS)) as db, db:
        if data.get("action") == "privacy":
            db.execute("UPDATE users SET hide_balances = ? WHERE id = ?",
                       (int(data.get("hide") == "yes"), user["id"]))
            return redirect("/?view=settings&saved=1", code=303)
        current, new = data.get("current", ""), data.get("new", "")
        if not check_password_hash(user["password_hash"], current):
            raise ValueError("The current password is incorrect.")
        if not 12 <= len(new) <= 128 or new != data.get("confirm"):
            raise ValueError("Use 12 to 128 characters and make sure the new passwords match.")
        changed = db.execute("""
            UPDATE users SET password_hash = ?, session_version = session_version + 1
            WHERE id = ? AND session_version = ?
        """, (generate_password_hash(new), user["id"], user["session_version"]))
        if not changed.rowcount:
            raise ValueError("Your password changed in another session. Sign in again.")
    session.clear()
    return redirect("/login?password_changed=1", code=303)


def transaction_export(rows, peers, user_id):
    entries = [
        (row["created"], row["id"], ledger.RAILS[row["rail"]][0],
         row["cents"] * ledger.RAILS[row["rail"]][1], row["status"])
        for row in rows
    ]
    for row in peers:
        sent = row["sender"] == user_id
        entries.append((row["created"], row["id"], "Wallet transfer sent" if sent else "Wallet transfer received",
                        -row["cents"] if sent else row["cents"], "settled"))
    return csv_export(entries, "Simulation", "relay-wallet-test-activity.csv")


def csv_export(entries, environment, filename):
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(("Date (UTC)", "Reference", "Type", "Amount (USD)", "Status", "Environment"))
    for date, reference, kind, cents, status in sorted(entries, reverse=True):
        value = ledger.money(abs(cents)).replace("$", "").replace(",", "")
        writer.writerow((date, reference, kind, ("-" if cents < 0 else "") + value, status, environment))
    return Response(output.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def sandbox_export(user_id, key):
    owner = wallet.wallet_id(user_id, key)
    entries = []
    for row in wallet.activity(USERS, owner):
        received = owner == row["recipient"]
        incoming = received or row["kind"] == "deposit"
        reference = row["path"].rsplit("/", 1)[-1] if row["path"] else row["id"]
        entries.append((row["created"], reference, wallet.label(row, received),
                        row["cents"] if incoming else -row["cents"], row["status"]))
    return csv_export(entries, "Dwolla Sandbox", "relay-wallet-sandbox-activity.csv")


def sila_operator(user):
    return user["email"] == os.getenv("SILA_TEST_OPERATOR_EMAIL", "").strip().lower()


def sila_customer(user_id):
    with closing(ledger.connect(USERS)) as db:
        return db.execute("SELECT * FROM sila_test_customers WHERE user_id = ?", (user_id,)).fetchone()


def advance_sila_customer(user_id, action):
    flow = sila.flow_uuid()
    token = sila.access_token()
    with closing(ledger.connect(USERS)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        customer = db.execute("SELECT * FROM sila_test_customers WHERE user_id = ?", (user_id,)).fetchone()
        state = customer["state"] if customer else "new"
        handle = customer["handle"] if customer else f"relay{user_id[:20]}"
        if action == "sila_sample" and state != "new":
            raise ValueError("Use the Sila sample only before starting registration for this test customer.")
        if action == "sila_check":
            if state not in {"verification_submitting", "verification_requested", "pending", "documents_required", "review"}:
                raise ValueError("Start sandbox verification before checking its status.")
            if time() - customer["last_checked"] < 60:
                raise ValueError("Wait at least 60 seconds before checking again.")
            db.execute("UPDATE sila_test_customers SET last_checked = ? WHERE user_id = ?",
                       (int(time()), user_id))
        elif state == "new":
            db.execute("INSERT INTO sila_test_customers (user_id, handle, state, flow) VALUES (?, ?, ?, ?)",
                       (user_id, handle, "registration_submitting", flow))
        elif state == "registered":
            db.execute("UPDATE sila_test_customers SET state = ?, flow = ? WHERE user_id = ?",
                       ("verification_submitting", flow, user_id))
        else:
            raise ValueError("This test customer's onboarding has already started.")
    if action == "sila_check":
        status = sila.verification_status(token, handle, customer["flow"])
        if status not in {"passed", "pending", "review", "failed", "documents_required"}:
            raise ValueError("Sila has not returned a matching verification status yet.")
        prior, next_state = state, status
    elif state == "new":
        prior, next_state = "registration_submitting", "registered"
        try:
            sila.register_test_customer(token, handle, use_sila_sample=action == "sila_sample")
        except sila.SilaError as exc:
            if exc.before_registration or exc.status in {400, 401, 403, 422, 429}:
                with closing(ledger.connect(USERS)) as db, db:
                    db.execute("DELETE FROM sila_test_customers WHERE user_id = ? AND state = ?",
                               (user_id, prior))
            raise
    else:
        prior, next_state = "verification_submitting", "verification_requested"
        try:
            sila.start_verification(token, handle, flow)
        except sila.SilaError as exc:
            if exc.status in {400, 401, 404, 422, 429}:
                with closing(ledger.connect(USERS)) as db, db:
                    db.execute("UPDATE sila_test_customers SET state = 'registered' WHERE user_id = ? AND state = ?",
                               (user_id, prior))
            raise
    with closing(ledger.connect(USERS)) as db, db:
        db.execute("UPDATE sila_test_customers SET state = ? WHERE user_id = ? AND state = ?",
                   (next_state, user_id, prior))


@app.route("/", methods=["GET", "POST"])
def workspace():
    user_id = session.get("user_id", "")
    if not re.fullmatch(r"[a-f0-9]{32}", user_id):
        return redirect("/login", code=303)
    if request.method == "POST":
        verify_form()
    view = request.args.get("view", "overview")
    with closing(ledger.connect(USERS)) as db:
        user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None or user["session_version"] != session.get("version", 0):
        session.clear()
        return redirect("/login", code=303)
    if view not in {*ledger.VIEWS, "export"}:
        abort(404)
    use_dwolla = dwolla.configured()
    wallet_keys = wallet.credentials()
    use_wallet = any(wallet_keys)
    local_history = view in {"activity", "export"} and request.args.get("engine") == "local"
    use_sila = not use_dwolla and sila.configured()
    can_test_sila = use_sila and sila_operator(user)
    dwolla_config = dwolla.configuration(user) if use_dwolla else None
    error = ""
    if request.method == "POST" and request.form.get("action") in {"privacy", "password"}:
        try:
            return update_settings(user, request.form)
        except ValueError as exc:
            view, error = "settings", str(exc)
    elif request.method == "POST" and request.form.get("action") in {"sila_advance", "sila_check", "sila_sample"}:
        if not can_test_sila:
            abort(403)
        try:
            advance_sila_customer(user_id, request.form["action"])
            return redirect("/?view=settings", code=303)
        except ValueError as exc:
            prefix = "Sila sample registration. " if request.form["action"] == "sila_sample" else ""
            view, error = "settings", prefix + str(exc)
    elif request.method == "POST" and request.form.get("action") in {"dwolla_test", *dwolla.ACH_ACTIONS}:
        if not dwolla_config:
            abort(403)
        try:
            action = request.form["action"]
            if action == "dwolla_test":
                dwolla.run_test(USERS, dwolla_config)
            else:
                dwolla.run_ach_test(USERS, dwolla_config, action, request.form)
            return redirect("/?view=settings", code=303)
        except ValueError as exc:
            view, error = "settings", str(exc)
    elif request.method == "POST" and request.form.get("action") in wallet.ACTIONS:
        if not use_wallet or local_history or view not in wallet.VIEWS:
            abort(405)
        action = request.form["action"]
        try:
            wallet.perform(USERS, user, action, request.form, wallet_keys)
            destination = view if action in {"wallet_open", "wallet_link", "wallet_verify"} else "activity"
            return redirect(f"/?view={destination}", code=303)
        except ValueError as exc:
            error = str(exc)
            kind = action.removeprefix("wallet_")
            if kind in wallet.TRANSFER_VIEWS:
                owner = wallet.wallet_id(user_id, wallet_keys[0])
                saved_transfer = wallet.transfer_row(USERS, owner, request.form.get("id", ""))
                view = "activity" if saved_transfer else wallet.TRANSFER_VIEWS[kind]
    elif request.method == "POST" and view == "export":
        abort(405)
    if use_wallet and not local_history:
        if view == "export":
            return sandbox_export(user_id, wallet_keys[0])
        if view in wallet.VIEWS:
            if request.method == "POST" and not error:
                abort(405)
            content, error = wallet.page(USERS, user, view, wallet_keys, csrf_token(), error)
            status = 400 if error and request.method == "POST" else 200
            return ledger.layout(view, csrf_token(), error, content, "Dwolla Sandbox", provider=True), status
    with closing(ledger.connect(DATA / f"{user_id}.sqlite3")) as db:
        if not db.execute("PRAGMA user_version").fetchone()[0]:
            ledger.initialize(db)
            with db:
                db.execute("PRAGMA user_version = 1")
        db.execute("ATTACH DATABASE ? AS accounts", (str(USERS),))
        if request.method == "POST" and not error:
            action = request.form.get("action")
            try:
                with db:
                    # Lock both databases before checking the shared available balance.
                    db.execute("BEGIN IMMEDIATE")
                    adjustment = peer_balance(peer_transfers(db, user_id), user_id)
                    if action == "send":
                        send_test_funds(db, user_id, request.form, adjustment)
                    else:
                        ledger.mutate(db, request.form, adjustment)
            except ValueError as exc:
                error = str(exc)
                view = {"send": "send", "add": "payments", "create": "withdraw"}.get(action, "activity")
            else:
                destination = "send" if action == "send" else "activity"
                archive_query = "&engine=local" if local_history else ""
                return redirect(f"/?view={destination}{archive_query}", code=303)
        with db:
            db.execute("BEGIN")
            peers = peer_transfers(db, user_id)
            rows = db.execute("SELECT * FROM transfers ORDER BY rowid DESC").fetchall()
            events = db.execute("SELECT * FROM events ORDER BY seq DESC").fetchall()
    if view == "export":
        return transaction_export(rows, peers, user_id)
    return ledger.dashboard(
        rows, events, peers, peer_balance(peers, user_id), user, error, csrf_token(), view,
        request.args.get("saved") == "1",
        sila.connection_status() if view == "settings" and use_sila else "",
        sila_customer(user_id) if view == "settings" and can_test_sila else None,
        can_test_sila,
        dwolla.panel(USERS, dwolla_config, csrf_token()) if view == "settings" and use_dwolla else "",
        local_history=local_history and use_wallet,
        provider=use_wallet and view == "settings",
    ), 400 if error else 200
