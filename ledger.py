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


def dashboard(rows, events, peer_rows, peer_balance, user_id, error, token):
    available, incoming, reserved = balances(rows)
    available += peer_balance
    peer_history = []
    for row in peer_rows:
        sent = row["sender"] == user_id
        direction = "Sent" if sent else "Received"
        sign = "−" if sent else "+"
        peer_history.append(f'<li>{direction} {sign}{money(row["cents"])} · '
                            f'{row["created"]} UTC · {row["id"][:12]}</li>')
    peers = f'<ul>{"".join(peer_history)}</ul>' if peer_history else '<p>No transfers yet.</p>'
    options = "".join(f'<option value="{rail}">{name}</option>' for rail, (name, _) in RAILS.items())
    activity = []
    for row in rows:
        actions = {
            "review": [("approve", "Approve"), ("reject", "Reject")],
            "pending": [("settle", "Simulate settlement"), ("fail", "Simulate failure")],
        }.get(row["status"], [])
        buttons = "".join(f'<button name="action" value="{action}">{label}</button>'
                          for action, label in actions)
        controls = f'<form method="post">{fields(row["id"], token)}{buttons}</form>' if buttons else ""
        account = f'<small>Test account ending {escape(row["account_last4"])}</small>' if row["account_last4"] else ""
        activity.append(f'<tr><td>{RAILS[row["rail"]][0]}<small>{row["id"][:12]}</small>{account}</td>'
                        f'<td>{money(row["cents"])}</td><td>{row["status"].title()}</td>'
                        f'<td>{controls}</td></tr>')
    history = "".join(f'<li>{event["created"]} UTC · {event["transfer"][:12]} · '
                      f'{event["status"].title()}</li>' for event in events)
    alert = f'<p role="alert">{escape(error)}</p>' if error else ""
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Payments operations sandbox</title>
<style>
* {{ box-sizing:border-box }} body {{ margin:0;background:#edf3f3;color:#142e34;
font:16px system-ui,sans-serif }} header {{ background:#123239;color:white;padding:2rem max(5vw,1rem) }}
header p {{ color:#c0e3de }} h1,h2,p {{ margin:0 0 .65rem }} main {{ max-width:72rem;margin:auto;padding:1.5rem }}
section,article {{ background:white;border:1px solid #cddcde;border-radius:1rem;padding:1.25rem;margin-bottom:1rem }}
.balances {{ display:grid;gap:1rem;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr)) }}
strong {{ display:block;font-size:2rem;margin-top:.25rem }} label {{ display:block;margin:.65rem 0 }}
input,select,button {{ font:inherit;padding:.45rem .65rem;border:1px solid #708d92;border-radius:.45rem }}
button {{ background:#14665a;color:white;cursor:pointer;margin:.15rem .3rem .15rem 0 }}
table {{ border-collapse:collapse;width:100%;min-width:34rem }} th,td {{ text-align:left;padding:.75rem;border-bottom:1px solid #d8e4e5 }}
small {{ display:block;color:#476168 }} .scroll {{ overflow-x:auto }} [role=alert] {{ color:#912f22;font-weight:700 }}
fieldset {{ border:1px solid #cddcde;border-radius:.5rem;margin:.75rem 0 }}
form:has(select[name=rail]):not(:has(option[value^=ach_]:checked)) fieldset {{ display:none }}
</style>
<header><p>USD · Simulation</p><h1>Payments operations</h1>
<p>Test card and ACH funding, approvals, and payouts with simulated funds.</p></header>
<main><form method="post" action="/logout"><input type="hidden" name="token" value="{escape(token)}"><button>Sign out</button></form>{alert}
<div class="balances"><article>Available to send<strong>{money(available)}</strong></article>
<article>Incoming pending<strong>{money(incoming)}</strong></article>
<article>Reserved for payouts<strong>{money(reserved)}</strong></article></div>
<section><h2>Send money</h2><p>Send available test funds to another registered user.</p>
<form method="post">{fields(uuid4().hex, token)}
<label>Recipient email <input type="email" name="recipient" required maxlength="254"></label>
<label>Amount (USD) <input name="amount" required inputmode="decimal" placeholder="0.00" maxlength="10"></label>
<button name="action" value="send">Send test funds</button></form>
<h3>Transfers between users</h3>{peers}</section>
<section><h2>New transaction</h2><form method="post">{fields(uuid4().hex, token)}
<label>Transaction type <select name="rail">{options}</select></label>
<fieldset><legend>Manual ACH</legend>
<p>Use test numbers only. Sample routing number 110000000 and account number 000123456789.</p>
<label>Routing number <input name="routing" inputmode="numeric" maxlength="9" autocomplete="off"></label>
<label>Account number <input name="account" inputmode="numeric" maxlength="17" autocomplete="off"></label>
</fieldset>
<label>Amount (USD) <input name="amount" required inputmode="decimal" placeholder="0.00" maxlength="10"></label>
<label><input type="checkbox" name="authorized" value="yes"> Confirm simulated customer authorization for incoming funds</label>
<button name="action" value="create">Submit for review</button></form></section>
<section><h2>Transactions</h2><div class="scroll"><table><thead>
<tr><th>Type</th><th>Amount</th><th>Status</th><th>Actions</th></tr></thead>
<tbody>{''.join(activity) or '<tr><td colspan="4">No transactions yet.</td></tr>'}</tbody></table></div></section>
<section><h2>Activity log</h2>{f'<ol>{history}</ol>' if history else '<p>No activity yet.</p>'}</section>
</main></html>"""
