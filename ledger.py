"""Local, simulated US payments operations console."""
from html import escape
import re
import sqlite3
from uuid import uuid4

RAILS = {
    "debit_card": ("Debit card funding", 1),
    "credit_card": ("Credit card funding", 1),
    "ach_debit": ("ACH debit funding", 1),
    "ach_credit": ("ACH credit payout", -1),
    "card_payout": ("Eligible card payout", -1),
}
ACH_RAILS = {"ach_debit", "ach_credit"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS transfers (
    id TEXT PRIMARY KEY, rail TEXT NOT NULL, cents INTEGER NOT NULL CHECK(cents > 0),
    status TEXT NOT NULL CHECK(status IN ('review','pending','settled','failed','rejected')),
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, transfer TEXT NOT NULL REFERENCES transfers(id),
    status TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def initialize(db):
    db.executescript(SCHEMA)
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {column["name"] for column in db.execute("PRAGMA table_info(transfers)")}
        if "account_last4" not in columns:
            db.execute("ALTER TABLE transfers ADD COLUMN account_last4 TEXT")


def manual_ach_last4(data):
    routing = data.get("routing", "").strip()
    account = data.get("account", "").strip()
    if not re.fullmatch(r"[0-9]{9}", routing) or routing == "000000000":
        raise ValueError("Enter a nine-digit test routing number.")
    if sum(int(digit) * weight for digit, weight in zip(routing, (3, 7, 1) * 3)) % 10:
        raise ValueError("Check the test routing number. Its checksum is invalid.")
    if not re.fullmatch(r"[0-9]{4,17}", account):
        raise ValueError("Enter a test account number with 4 to 17 digits.")
    return account[-4:]


def balances(rows):
    available = incoming = reserved = 0
    for row in rows:
        direction = RAILS[row["rail"]][1]
        cents = row["cents"]
        if row["status"] == "settled":
            available += direction * cents
        elif row["status"] == "pending":
            if direction > 0:
                incoming += cents
            else:
                reserved += cents
    return available - reserved, incoming, reserved


def amount_cents(raw):
    if not re.fullmatch(r"[0-9]{1,7}(\.[0-9]{1,2})?", raw):
        raise ValueError("Enter a valid USD amount.")
    dollars, _, fraction = raw.partition(".")
    cents = int(dollars) * 100 + int(fraction.ljust(2, "0"))
    if cents <= 0:
        raise ValueError("Enter an amount greater than zero.")
    return cents


def mutate(db, data, peer_balance):
    transfer_id = data.get("id", "")
    if not re.fullmatch(r"[a-f0-9]{32}", transfer_id):
        raise ValueError("Invalid transaction reference.")
    row = db.execute("SELECT * FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
    action = data.get("action")
    if action == "create":
        rail = data.get("rail")
        if rail not in RAILS:
            raise ValueError("Choose a transaction type.")
        cents = amount_cents(data.get("amount", ""))
        if RAILS[rail][1] > 0 and data.get("authorized") != "yes":
            raise ValueError("Confirm simulated customer authorization.")
        last4 = manual_ach_last4(data) if rail in ACH_RAILS else None
        if row:
            if (row["rail"], row["cents"], row["account_last4"]) == (rail, cents, last4):
                return
            raise ValueError("This transaction reference has already been used.")
        status = "review"
        db.execute("INSERT INTO transfers (id, rail, cents, status, account_last4) VALUES (?, ?, ?, ?, ?)",
                   (transfer_id, rail, cents, status, last4))
    else:
        if not row:
            raise ValueError("Transaction not found.")
        transitions = {
            "review": {"approve": "pending", "reject": "rejected"},
            "pending": {"settle": "settled", "fail": "failed"},
        }
        status = transitions.get(row["status"], {}).get(action)
        if status is None:
            raise ValueError("This action is unavailable for the current status.")
        if action == "approve" and RAILS[row["rail"]][1] < 0:
            available, _, _ = balances(db.execute("SELECT * FROM transfers"))
            if row["cents"] > available + peer_balance:
                raise ValueError("Insufficient available funds. Pending funds cannot be paid out.")
        db.execute("UPDATE transfers SET status = ? WHERE id = ?", (status, transfer_id))
    db.execute("INSERT INTO events (transfer, status) VALUES (?, ?)", (transfer_id, status))


def money(cents):
    return f"${cents // 100:,}.{cents % 100:02d}"


def fields(transfer_id, token):
    return (f'<input type="hidden" name="token" value="{escape(token)}">'
            f'<input type="hidden" name="id" value="{transfer_id}">')


ICONS = {
    "wallet": '<path d="M20 8V6a2 2 0 0 0-2-2H6a3 3 0 0 0 0 6h14a1 1 0 0 1 1 1v7a2 2 0 0 1-2 2H6a3 3 0 0 1-3-3V7"/><path d="M21 13h-4a2 2 0 0 0 0 4h4"/>',
    "overview": '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
    "send": '<path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/>',
    "bank": '<path d="m3 9 9-5 9 5H3Zm0 11h18M6 10v7m6-7v7m6-7v7"/>',
    "activity": '<path d="M3 12h4l3-7 4 14 3-7h4"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "lock": '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/>',
    "exit": '<path d="M10 17l5-5-5-5m5 5H3m13-8h4v16h-4"/>',
}
VIEWS = {
    "overview": ("Overview", "overview"),
    "send": ("Send money", "send"),
    "payments": ("ACH & cards", "bank"),
    "activity": ("Activity", "activity"),
}


def icon(name):
    return ('<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" '
            f'aria-hidden="true" focusable="false">{ICONS[name]}</svg>')


def brand():
    return f'<div class="brand"><span class="brand-mark">{icon("wallet")}</span>Payments Operations</div>'


def dashboard(rows, events, peer_rows, peer_balance, user_id, error, token, view):
    available, incoming, reserved = balances(rows)
    available += peer_balance
    peer_history = []
    for row in peer_rows:
        sent = row["sender"] == user_id
        direction = "Sent" if sent else "Received"
        sign = "−" if sent else "+"
        peer_history.append(f'<li>{direction} {sign}{money(row["cents"])} · '
                            f'{row["created"]} UTC · {row["id"][:12]}</li>')
    peers = f'<ul class="entries">{"".join(peer_history)}</ul>' if peer_history else '<p>No transfers yet.</p>'
    options = "".join(f'<option value="{rail}">{name}</option>' for rail, (name, _) in RAILS.items())
    activity = []
    for row in rows:
        actions = {
            "review": [("approve", "Approve"), ("reject", "Reject")],
            "pending": [("settle", "Simulate settlement"), ("fail", "Simulate failure")],
        }.get(row["status"], [])
        buttons = "".join(f'<button class="{"secondary" if action in {"reject", "fail"} else ""}" name="action" value="{action}">{label}</button>'
                          for action, label in actions)
        controls = f'<form class="row-actions" method="post">{fields(row["id"], token)}{buttons}</form>' if buttons else ""
        account = f'<small>Test account ending {escape(row["account_last4"])}</small>' if row["account_last4"] else ""
        activity.append(f'<tr><td>{RAILS[row["rail"]][0]}<small>{row["id"][:12]}</small>{account}</td>'
                        f'<td>{money(row["cents"])}</td><td><span class="status {row["status"]}">{row["status"].title()}</span></td>'
                        f'<td>{controls}</td></tr>')
    history = "".join(f'<li>{event["created"]} UTC · {event["transfer"][:12]} · '
                      f'{event["status"].title()}</li>' for event in events)
    alert = f'<p role="alert">{escape(error)}</p>' if error else ""
    overview = f"""<section class="panel"><h2>Move money</h2>
<p>Fund your balance, send to another user, or create a payout.</p>
<div class="quick-actions">
<a class="button" href="/?view=send">{icon("send")} Send money</a>
<a class="button secondary" href="/?view=payments">{icon("bank")} New ACH or card transaction</a>
<a class="button secondary" href="/?view=activity">{icon("activity")} View activity</a>
</div></section>"""
    send = f"""<section class="panel"><h2>To another user</h2><p>Send available test funds to another registered user.</p>
<form class="form" method="post">{fields(uuid4().hex, token)}
<label>Recipient email <input type="email" name="recipient" required maxlength="254"></label>
<label>Amount (USD) <input name="amount" required inputmode="decimal" placeholder="0.00" maxlength="10"></label>
<button name="action" value="send">Send test funds</button></form>
</section><section class="panel"><h2>Transfers between users</h2>{peers}</section>
"""
    payments = f"""<section class="panel"><h2>New transaction</h2><form class="form" method="post">{fields(uuid4().hex, token)}
<label>Transaction type <select name="rail">{options}</select></label>
<fieldset><legend>Manual ACH</legend>
<p>Use test numbers only. Sample routing number 110000000 and account number 000123456789.</p>
<label>Routing number <input name="routing" inputmode="numeric" maxlength="9" autocomplete="off"></label>
<label>Account number <input name="account" inputmode="numeric" maxlength="17" autocomplete="off"></label>
</fieldset>
<label>Amount (USD) <input name="amount" required inputmode="decimal" placeholder="0.00" maxlength="10"></label>
<label class="checkbox"><input type="checkbox" name="authorized" value="yes"> Confirm simulated customer authorization for incoming funds</label>
<button name="action" value="create">Submit for review</button></form></section>
"""
    activity = f"""<section class="panel"><h2>Transactions</h2><div class="scroll"><table><thead>
<tr><th>Type</th><th>Amount</th><th>Status</th><th>Actions</th></tr></thead>
<tbody>{''.join(activity) or '<tr><td colspan="4">No transactions yet.</td></tr>'}</tbody></table></div></section>
<section class="panel"><h2>Activity log</h2>{f'<ol class="entries">{history}</ol>' if history else '<p>No activity yet.</p>'}</section>
<section class="panel"><h2>Transfers between users</h2>{peers}</section>"""
    title = VIEWS[view][0]
    content = {"overview": overview, "send": send, "payments": payments, "activity": activity}[view]
    links = []
    for name, (label, glyph) in VIEWS.items():
        current = ' aria-current="page"' if view == name else ""
        href = "/" if name == "overview" else f"/?view={name}"
        links.append(f'<a href="{href}"{current}>{icon(glyph)}{escape(label)}</a>')
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · Payments Operations</title>
<link rel="stylesheet" href="/static/app.css"></head>
<body class="shell">
<aside class="sidebar">{brand()}<nav aria-label="Main navigation">{''.join(links)}</nav>
<form class="logout" method="post" action="/logout">
<input type="hidden" name="token" value="{escape(token)}">
<button class="sign-out">{icon("exit")} Sign out</button></form></aside>
<main class="workspace">
<header class="page-top"><h1>{escape(title)}</h1><span class="mode">Test mode</span></header>
{alert}
<div class="balances" aria-label="USD balances">
<article class="balance primary"><span>{icon("wallet")} Available to send</span><strong>{money(available)}</strong></article>
<article class="balance"><span>{icon("clock")} Incoming pending</span><strong>{money(incoming)}</strong></article>
<article class="balance"><span>{icon("lock")} Reserved for payouts</span><strong>{money(reserved)}</strong></article>
</div>{content}
</main></body></html>"""
