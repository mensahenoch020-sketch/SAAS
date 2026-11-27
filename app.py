"""Hosted payments sandbox with isolated workspaces."""
from contextlib import closing
from datetime import timedelta
from html import escape
import os
from pathlib import Path
import re
import secrets
import sqlite3
from uuid import uuid4

from flask import Flask, abort, redirect, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import ledger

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
        "default-src 'none'; style-src 'self'; form-action 'self'; "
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
<title>{title} · Payments operations</title>
<link rel="stylesheet" href="/static/app.css">
<body class="auth-page"><main class="panel auth-box">
{ledger.brand()}<h1>{title}</h1><p class="mode">Test mode</p>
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
            try:
                db.execute("INSERT INTO users VALUES (?, ?, ?)",
                           (user_id, email, generate_password_hash(password)))
            except sqlite3.IntegrityError:
                return auth_form(mode, "Could not create this account."), 409
        else:
            user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if user is None or not check_password_hash(user["password_hash"], password):
                return auth_form(mode, "Email or password is incorrect."), 401
            user_id = user["id"]
    session.clear()
    session["user_id"] = user_id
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


@app.route("/", methods=["GET", "POST"])
def workspace():
    user_id = session.get("user_id", "")
    if not re.fullmatch(r"[a-f0-9]{32}", user_id):
        return redirect("/login", code=303)
    if request.method == "POST":
        verify_form()
    view = request.args.get("view", "overview")
    if view not in ledger.VIEWS:
        abort(404)
    error = ""
    with closing(ledger.connect(DATA / f"{user_id}.sqlite3")) as db:
        if not db.execute("PRAGMA user_version").fetchone()[0]:
            ledger.initialize(db)
            with db:
                db.execute("PRAGMA user_version = 1")
        db.execute("ATTACH DATABASE ? AS accounts", (str(USERS),))
        if request.method == "POST":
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
                view = {"send": "send", "create": "payments"}.get(action, "activity")
            else:
                destination = "send" if action == "send" else "activity"
                return redirect(f"/?view={destination}", code=303)
        with db:
            db.execute("BEGIN")
            peers = peer_transfers(db, user_id)
            rows = db.execute("SELECT * FROM transfers ORDER BY rowid DESC").fetchall()
            events = db.execute("SELECT * FROM events ORDER BY seq DESC").fetchall()
    return ledger.dashboard(
        rows, events, peers, peer_balance(peers, user_id), user_id, error, csrf_token(), view
    ), 400 if error else 200
