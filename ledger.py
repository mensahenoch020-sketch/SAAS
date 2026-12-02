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
    if action in {"create", "add"}:
        rail = data.get("rail")
        if rail not in RAILS:
            raise ValueError("Choose a transaction type.")
        cents = amount_cents(data.get("amount", ""))
        funding = RAILS[rail][1] > 0
        if funding != (action == "add"):
            raise ValueError("Choose the matching funding or withdrawal form.")
        last4 = manual_ach_last4(data) if rail in ACH_RAILS else None
        if row:
            if (row["rail"], row["cents"], row["account_last4"]) == (rail, cents, last4):
                return
            raise ValueError("This transaction reference has already been used.")
        status = "pending" if funding else "review"
        db.execute("INSERT INTO transfers (id, rail, cents, status, account_last4) VALUES (?, ?, ?, ?, ?)",
                   (transfer_id, rail, cents, status, last4))
        if funding:
            db.execute("INSERT INTO events (transfer, status) VALUES (?, ?)",
                       (transfer_id, "one-time simulation authorized"))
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
    "out": '<path d="M4 14v5a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-5M12 15V4m-5 5 5-5 5 5"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M12 3v3m0 12v3m9-9h-3M6 12H3m15.4-6.4-2.1 2.1m-8.6 8.6-2.1 2.1m12.8 0-2.1-2.1M7.7 7.7 5.6 5.6"/>',
    "exit": '<path d="M10 17l5-5-5-5m5 5H3m13-8h4v16h-4"/>',
}
VIEWS = {
    "overview": ("Overview", "overview"),
    "send": ("Send money", "send"),
    "payments": ("Add money", "bank"),
    "activity": ("Activity", "activity"),
    "withdraw": ("Withdraw", "out"),
    "settings": ("Settings", "settings"),
}


def icon(name):
    return ('<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" '
            f'aria-hidden="true" focusable="false">{ICONS[name]}</svg>')


def brand():
    return f'<div class="brand"><span class="brand-mark">{icon("wallet")}</span>Relay Wallet</div>'


def dashboard(rows, events, peer_rows, peer_balance, user, error, token, view, saved,
              sila_status, sila_customer, sila_operator, dwolla_panel="", *, local_history=False, provider=False):
    user_id = user["id"]
    display_amount = (lambda _: "••••") if user["hide_balances"] else money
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
    recent = "".join(activity[:4]) or '<tr><td colspan="4">No transactions yet.</td></tr>'
    overview = f"""<section class="panel"><h2>Move money</h2>
<p>Fund your balance, send to another user, or create a payout.</p>
<div class="quick-actions">
<a class="button" href="/?view=send">{icon("send")} Send money</a>
<a class="button secondary" href="/?view=payments">{icon("bank")} Add money</a>
<a class="button secondary" href="/?view=withdraw">{icon("out")} Withdraw</a>
</div></section>
<section class="panel"><div class="section-header"><h2>Recent ACH &amp; card activity</h2><a href="/?view=activity">All activity</a></div>
<div class="scroll"><table><thead><tr><th>Type</th><th>Amount</th><th>Status</th><th>Actions</th></tr></thead>
<tbody>{recent}</tbody></table></div></section>"""
    send = f"""<section class="panel"><h2>To another user</h2><p>Send available test funds to another registered user.</p>
<form class="form" method="post">{fields(uuid4().hex, token)}
<label>Recipient email <input type="email" name="recipient" required maxlength="254"></label>
<label>Amount (USD) <input name="amount" required inputmode="decimal" placeholder="0.00" maxlength="10"></label>
<button name="action" value="send">Send test funds</button></form>
</section><section class="panel"><h2>Transfers between users</h2>{peers}</section>
"""
    is_withdrawal = view == "withdraw"
    options = "".join(
        f'<option value="{rail}">{name}</option>'
        for rail, (name, direction) in RAILS.items() if (direction < 0) == is_withdrawal
    )
    payment_action = "create" if is_withdrawal else "add"
    button_label = "Submit withdrawal" if is_withdrawal else "Add money"
    terms = "" if is_withdrawal else (
        '<p id="funding-terms" class="terms">By selecting Add money, you authorize a one-time '
        'simulated charge or ACH debit for the amount shown using your selected method. '
        'Use test details only.</p>'
    )
    payments = f"""<section class="panel"><h2>{"Withdrawal method" if is_withdrawal else "Funding method"}</h2>
<form class="form" method="post" data-payment-form="{payment_action}">{fields(uuid4().hex, token)}
<label>Method <select name="rail">{options}</select></label>
<fieldset><legend>Manual ACH</legend>
<p>Sample routing number <code>110000000</code> and account number <code>000123456789</code>.</p>
<label>Routing number <input name="routing" inputmode="numeric" maxlength="9" autocomplete="off"></label>
<label>Account number <input name="account" inputmode="numeric" maxlength="17" autocomplete="off"></label>
</fieldset>
<label>Amount (USD) <input name="amount" required inputmode="decimal" placeholder="0.00" maxlength="10"></label>
{terms}
<input type="hidden" name="action" value="{payment_action}">
<button type="submit">{button_label}</button></form></section>"""
    checked = " checked" if user["hide_balances"] else ""
    notice = '<p class="notice" role="status">Preferences saved.</p>' if saved else ""
    sandbox_controls = ""
    if sila_operator:
        stage = sila_customer["state"] if sila_customer else "new"
        status_messages = {
            "new": "No Sila test customer registered.",
            "registered": "Test customer registered. Start identity verification.",
            "registration_submitting": "Registration was submitted. Confirm its outcome in the Sila Console before trying again.",
            "verification_submitting": "Verification was submitted. Check its result before trying again.",
        }
        stage_message = status_messages.get(stage, f"Verification status: {stage.replace('_', ' ').title()}.")
        button = {
            "new": ("sila_advance", "Register test customer"),
            "registered": ("sila_advance", "Start sandbox verification"),
            "verification_submitting": ("sila_check", "Check verification status"),
            "verification_requested": ("sila_check", "Check verification status"),
            "pending": ("sila_check", "Check verification status"),
            "review": ("sila_check", "Check verification status"),
            "documents_required": ("sila_check", "Check verification status"),
        }.get(stage)
        sandbox_controls = f'<p>{escape(stage_message)}</p>'
        if button:
            action, label = button
            sample_button = ('<button class="secondary" name="action" value="sila_sample">'
                             'Run Sila registration sample</button>') if stage == "new" else ""
            sandbox_controls += (f'<form class="form" method="post">{fields(uuid4().hex, token)}'
                                 f'<button name="action" value="{action}">{label}</button>{sample_button}</form>')
    sila_panel = ""
    if sila_status:
        sila_panel = f"""<section class="panel"><h2>Sila Sandbox connection</h2><p>{escape(sila_status)}</p>
<p>Deposits and withdrawals currently use Relay Wallet simulation.</p>{sandbox_controls}</section>"""
    settings = f"""<section class="panel"><h2>Profile</h2>
<dl class="details"><dt>Sign-in email</dt><dd>{escape(user["email"])}</dd><dt>Wallet currency</dt><dd>USD</dd></dl></section>
<section class="panel"><h2>Privacy</h2>{notice}
<form class="form" method="post">{fields(uuid4().hex, token)}
<label class="checkbox"><input type="checkbox" name="hide" value="yes"{checked}> Hide dashboard balances</label>
<button name="action" value="privacy">Save preferences</button></form></section>
<section class="panel"><h2>Security</h2><p>Changing your password signs you out on all devices.</p>
<form class="form" method="post">{fields(uuid4().hex, token)}
<label>Current password <input name="current" type="password" required maxlength="128" autocomplete="current-password"></label>
<label>New password <input name="new" type="password" required minlength="12" maxlength="128" autocomplete="new-password"></label>
<label>Confirm new password <input name="confirm" type="password" required minlength="12" maxlength="128" autocomplete="new-password"></label>
<button name="action" value="password">Change password</button></form></section>
<section class="panel"><h2>Documents</h2><a class="button secondary" href="/?view=export">Download test activity CSV</a></section>
{dwolla_panel}{sila_panel}"""
    archive = '<p class="wallet-archive"><a href="/?view=activity">Back to Dwolla activity</a></p>' if local_history else ""
    export_url = "/?view=export&amp;engine=local" if local_history else "/?view=export"
    activity = f"""{archive}<section class="panel"><div class="section-header"><h2>Transactions</h2><a href="{export_url}">Download CSV</a></div><div class="scroll"><table><thead>
<tr><th>Type</th><th>Amount</th><th>Status</th><th>Actions</th></tr></thead>
<tbody>{''.join(activity) or '<tr><td colspan="4">No transactions yet.</td></tr>'}</tbody></table></div></section>
<section class="panel"><h2>Activity log</h2>{f'<ol class="entries">{history}</ol>' if history else '<p>No activity yet.</p>'}</section>
<section class="panel"><h2>Transfers between users</h2>{peers}</section>"""
    content = {"overview": overview, "send": send, "payments": payments, "withdraw": payments, "activity": activity, "settings": settings}[view]
    cards = f'''<div class="balances" aria-label="USD balances">
<article class="balance primary"><span>{icon("wallet")} Available balance</span><strong>{display_amount(available)}</strong><small>USD wallet</small></article>
<article class="balance"><span>{icon("clock")} Incoming pending</span><strong>{display_amount(incoming)}</strong></article>
<article class="balance"><span>{icon("lock")} Reserved for payouts</span><strong>{display_amount(reserved)}</strong></article>
</div>'''
    return layout(view, token, error, (cards if view != "settings" else "") + content,
                  "Dwolla Sandbox" if provider else "Simulation · USD", provider=provider)


def layout(view, token, error, content, mode="Simulation · USD", provider=False):
    title = VIEWS[view][0]
    alert = f'<p role="alert">{escape(error)}</p>' if error else ""
    links = []
    for name, (label, glyph) in VIEWS.items():
        current = ' aria-current="page"' if view == name else ""
        href = "/" if name == "overview" else f"/?view={name}"
        links.append(f'<a href="{href}"{current}>{icon(glyph)}{escape(label)}</a>')
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · Relay Wallet</title>
<link rel="stylesheet" href="/static/app.css"><script src="/static/wallet.js" defer></script></head>
<body class="shell{' wallet-shell' if provider else ''}">
<aside class="sidebar">{brand()}<nav aria-label="Main navigation">{''.join(links)}</nav>
<form class="logout" method="post" action="/logout">
<input type="hidden" name="token" value="{escape(token)}">
<button class="sign-out">{icon("exit")} Sign out</button></form></aside>
<main class="workspace">
<header class="page-top"><h1>{escape(title)}</h1><span class="mode">{escape(mode)}</span></header>
{alert}{content}
</main></body></html>"""
