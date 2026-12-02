"""Customer workspaces backed by Dwolla Sandbox."""

from contextlib import closing
from hashlib import sha256
from html import escape
import os
import re
from time import time
from uuid import NAMESPACE_URL, uuid4, uuid5

import dwolla
import ledger

SCHEMA = """
CREATE TABLE IF NOT EXISTS sandbox_wallet_transfers (
    owner TEXT NOT NULL,
    id TEXT NOT NULL,
    recipient TEXT,
    kind TEXT NOT NULL CHECK(kind IN ('deposit', 'withdraw', 'send')),
    cents INTEGER NOT NULL CHECK(cents > 0),
    source TEXT NOT NULL,
    destination TEXT NOT NULL,
    started INTEGER NOT NULL,
    path TEXT,
    status TEXT NOT NULL DEFAULT 'submitting',
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (owner, id)
);
CREATE INDEX IF NOT EXISTS sandbox_wallet_recipient ON sandbox_wallet_transfers(recipient, created);
"""
VIEWS = {"overview", "payments", "withdraw", "send", "activity"}
TRANSFER_VIEWS = {"deposit": "payments", "withdraw": "withdraw", "send": "send"}
ACTIONS = {
    "wallet_open", "wallet_link", "wallet_verify", "wallet_deposit", "wallet_withdraw",
    "wallet_send", "wallet_status", "wallet_retry",
}
DASHBOARD = "https://dashboard-sandbox.dwolla.com/"
STATUS_LABELS = {
    "submitting": "Awaiting confirmation", "pending": "Pending", "processed": "Processed",
    "failed": "Failed", "cancelled": "Cancelled",
}


def credentials():
    return os.getenv("DWOLLA_SANDBOX_KEY", "").strip(), os.getenv("DWOLLA_SANDBOX_SECRET", "").strip()


def wallet_id(user_id, key):
    return sha256(f"wallet:{user_id}:{key}".encode()).hexdigest()


def profile(database, owner):
    with closing(ledger.connect(database)) as db:
        return {row["step"]: row for row in db.execute(
            "SELECT step, path, status FROM dwolla_test_steps WHERE run = ? AND path IS NOT NULL", (owner,)
        )}


def configure_bank(database, owner, api, customer, bank, action, form):
    if action == "wallet_verify":
        if not bank:
            raise ValueError("Link your test bank first.")
        api.verify_test_bank(bank["path"])
        dwolla.save_status(database, owner, "bank", "verified")
        return
    account = dwolla.test_account_number(owner)
    if (form.get("routing", "").strip(), form.get("account", "").strip()) != (dwolla.TEST_ROUTING, account):
        raise ValueError("Use the sample routing and account numbers shown on this page.")
    dwolla.create_once(database, owner, api, "bank", "link your test bank", "funding-sources", {
        "routingNumber": dwolla.TEST_ROUTING, "accountNumber": account,
        "bankAccountType": "checking", "name": f"Relay Sandbox {owner[:16]}", "verified": False,
    }, bank_owner=customer["path"])


def transfer_row(database, owner, reference):
    with closing(ledger.connect(database)) as db:
        return db.execute("SELECT * FROM sandbox_wallet_transfers WHERE owner = ? AND id = ?",
                          (owner, reference)).fetchone()


def update_status(database, api, row, path=None):
    path = path or row["path"]
    status = api.transfer_status(path, "wallet")
    with closing(ledger.connect(database)) as db, db:
        db.execute("""
            UPDATE sandbox_wallet_transfers SET status = ?
            WHERE owner = ? AND id = ? AND (status IN ('submitting', 'pending') OR ? <> 'pending')
        """, (status, row["owner"], row["id"], status))


def submit_transfer(database, api, row):
    if row["path"]:
        update_status(database, api, row)
        return
    if row["status"] == "failed":
        raise ValueError("Dwolla declined this request. Start a new transfer with updated details.")
    if time() - row["started"] >= 23 * 3600:
        raise ValueError("This request is too old to retry safely. Check for it in Dwolla Sandbox activity.")
    request_id = str(uuid5(NAMESPACE_URL, f"relay-wallet:{row['owner']}:{row['id']}"))
    payload = {
        "_links": {
            "source": {"href": dwolla.ORIGIN + row["source"]},
            "destination": {"href": dwolla.ORIGIN + row["destination"]},
        },
        "amount": {"currency": "USD", "value": f"{row['cents'] // 100}.{row['cents'] % 100:02d}"},
        "correlationId": request_id,
    }
    try:
        path = api.create("submit the transfer", "transfers", payload, request_id)
    except dwolla.SandboxHTTPError as exc:
        if exc.status in {400, 402, 422}:
            with closing(ledger.connect(database)) as db, db:
                db.execute("UPDATE sandbox_wallet_transfers SET status = 'failed' WHERE owner = ? AND id = ? AND path IS NULL",
                           (row["owner"], row["id"]))
        raise
    with closing(ledger.connect(database)) as db, db:
        db.execute("""
            UPDATE sandbox_wallet_transfers
            SET path = ?, status = CASE WHEN status = 'submitting' THEN 'pending' ELSE status END
            WHERE owner = ? AND id = ?
        """, (path, row["owner"], row["id"]))
    update_status(database, api, row, path)


def find_recipient(database, user, key, email):
    with closing(ledger.connect(database)) as db:
        match = db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
    if not match or match["id"] == user["id"]:
        raise ValueError("Enter the email of another Relay Wallet user with an active sandbox wallet.")
    recipient = wallet_id(match["id"], key)
    customer = profile(database, recipient).get("customer")
    if not customer:
        raise ValueError("Enter the email of another Relay Wallet user with an active sandbox wallet.")
    return recipient, customer["path"]


def create_transfer(database, api, owner, user, key, customer, bank, reference, kind, form):
    cents = ledger.amount_cents(form.get("amount", "").strip())
    recipient, recipient_customer = None, None
    if kind == "send":
        recipient, recipient_customer = find_recipient(database, user, key, form.get("recipient", "").strip().lower())
    else:
        if not bank or bank["status"] != "verified":
            raise ValueError("Link and verify your test bank first.")

    existing = transfer_row(database, owner, reference)
    if not existing:
        balance = api.balance(customer["path"], "wallet")
        if kind == "send":
            source, destination = balance, api.balance(recipient_customer, "recipient wallet")
        elif api.bank_details(bank["path"]).get("status") != "verified":
            dwolla.save_status(database, owner, "bank", "unverified")
            raise ValueError("Verify your test bank again before transferring.")
        elif kind == "deposit":
            source, destination = bank["path"], balance
        else:
            source, destination = balance, bank["path"]
        with closing(ledger.connect(database)) as db, db:
            db.execute("""
                INSERT OR IGNORE INTO sandbox_wallet_transfers
                    (owner, id, recipient, kind, cents, source, destination, started)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (owner, reference, recipient, kind, cents, source, destination, int(time())))
        existing = transfer_row(database, owner, reference)
    if (existing["kind"], existing["recipient"], existing["cents"]) != (kind, recipient, cents):
        raise ValueError("This transfer reference already has different details.")
    submit_transfer(database, api, existing)


def perform(database, user, action, form, keys):
    key, secret = keys
    if not key or not secret:
        raise ValueError("Dwolla Sandbox needs its Key and Secret in Railway.")
    owner = wallet_id(user["id"], key)
    api = dwolla.Sandbox(key, secret)
    setup = profile(database, owner)
    customer = setup.get("customer")
    bank = setup.get("bank")
    if action == "wallet_open":
        dwolla.create_once(database, owner, api, "customer", "activate your sandbox wallet", "customers",
                           dwolla.fixture(owner, "wallet"))
        return
    if not customer:
        raise ValueError("Activate your sandbox wallet first.")
    if action in {"wallet_link", "wallet_verify"}:
        configure_bank(database, owner, api, customer, bank, action, form)
        return
    reference = form.get("id", "")
    if not re.fullmatch(r"[a-f0-9]{32}", reference):
        raise ValueError("Invalid transfer reference.")
    if action in {"wallet_status", "wallet_retry"}:
        transfer_owner = form.get("owner", "")
        if not re.fullmatch(r"[a-f0-9]{64}", transfer_owner):
            raise ValueError("Invalid transfer reference.")
        row = transfer_row(database, transfer_owner, reference)
        if not row or owner not in (row["owner"], row["recipient"]):
            raise ValueError("Transfer unavailable.")
        if action == "wallet_retry" and row["owner"] == owner:
            submit_transfer(database, api, row)
        elif row["path"]:
            update_status(database, api, row)
        else:
            raise ValueError("Dwolla has yet to confirm this transfer.")
        return
    create_transfer(database, api, owner, user, key, customer, bank, reference, action.removeprefix("wallet_"), form)


def activity(database, owner, limit=None):
    query = """
        SELECT * FROM sandbox_wallet_transfers
        WHERE owner = ? OR (recipient = ? AND path IS NOT NULL)
        ORDER BY created DESC, rowid DESC
    """
    with closing(ledger.connect(database)) as db:
        if limit:
            return db.execute(query + " LIMIT ?", (owner, owner, limit)).fetchall()
        return db.execute(query, (owner, owner)).fetchall()


def label(row, incoming):
    if row["kind"] == "send":
        return "Wallet transfer received" if incoming else "Wallet transfer sent"
    return "ACH deposit" if row["kind"] == "deposit" else "ACH withdrawal"


def available_balance(keys, customer):
    api = dwolla.Sandbox(*keys)
    balance = api.balance(customer["path"], "wallet")
    body, _ = api.request("read your available balance", balance + "/balance")
    amount = body.get("balance", {})
    value = amount.get("value", "")
    if amount.get("currency") != "USD" or not isinstance(value, str) or not re.fullmatch(r"-?[0-9]{1,12}(\.[0-9]{1,2})?", value):
        raise ValueError("Dwolla returned an unreadable wallet balance.")
    dollars, _, fraction = value.lstrip("-").partition(".")
    cents = int(dollars) * 100 + int(fraction.ljust(2, "0"))
    return -cents if value.startswith("-") else cents


def form(action, token, button, body="", reference=None):
    return f'''<form class="form wallet-form" method="post">{ledger.fields(reference or uuid4().hex, token)}
{body}<button name="action" value="{action}">{button}</button></form>'''


def setup_panel(owner, bank, token):
    if bank and bank["status"] == "verified":
        return ""
    if bank:
        return f'''<section class="panel wallet-card"><h2>Verify your test bank</h2>
<p>Relay Wallet will send and confirm sample micro-deposits through Dwolla Sandbox.</p>
{form("wallet_verify", token, "Verify test bank")}</section>'''
    account = dwolla.test_account_number(owner)
    fields = f'''<p class="test-details">Sample routing <code>{dwolla.TEST_ROUTING}</code>
<span>Sample account <code>{account}</code></span></p>
<div class="field-pair">
<label>Routing number <input name="routing" inputmode="numeric" autocomplete="off" maxlength="9" required></label>
<label>Account number <input name="account" inputmode="numeric" autocomplete="off" maxlength="13" required></label>
</div>'''
    return f'''<section class="panel wallet-card"><h2>Link a test bank</h2>
<p>Enter the two sample numbers below to link a checking account.</p>
{form("wallet_link", token, "Link test bank", fields)}</section>'''


def activity_panel(rows, owner, token, full=False):
    entries = []
    pending_ach = False
    for row in rows:
        received = row["recipient"] == owner
        incoming = received or row["kind"] == "deposit"
        glyph = "bank" if row["kind"] != "send" else "send"
        direction = "+" if incoming else "−"
        reference = row["path"].rsplit("/", 1)[-1] if row["path"] else row["id"]
        controls = ""
        if full and (row["path"] or row["status"] != "failed"):
            action, button = ("wallet_status", "Check status") if row["path"] else ("wallet_retry", "Retry submission")
            controls = form(action, token, button, f'<input type="hidden" name="owner" value="{row["owner"]}">', row["id"])
        pending_ach |= row["kind"] != "send" and row["status"] == "pending"
        entries.append(f'''<li class="wallet-entry"><span class="wallet-glyph">{ledger.icon(glyph)}</span>
<div class="entry-details"><strong>{label(row, received)}</strong>
<small>{escape(row["created"])} UTC</small>{f"<code>{escape(reference)}</code>" if full else ""}</div>
<div class="entry-value"><strong class="{'credit' if incoming else ''}">{direction}{ledger.money(row["cents"])}</strong>
<span class="status {row["status"]}">{STATUS_LABELS[row["status"]]}</span></div>{controls}</li>''')
    content = f'<ul class="wallet-entries">{"".join(entries)}</ul>' if entries else '<p class="wallet-empty">Your transfers will appear here.</p>'
    more = '<a href="/?view=activity">View all</a>'
    if full:
        more = '<a href="/?view=export">Download CSV</a>'
    help_text = ""
    if full and pending_ach:
        help_text = f'''<p class="notice">In the <a href="{DASHBOARD}">Dwolla Sandbox dashboard</a>,
choose <strong>Process Bank Transfers</strong>, then use <strong>Check status</strong> on your transfer.</p>'''
    return f'''<section class="panel wallet-card">
<div class="section-header"><h2>{"Transactions" if full else "Recent activity"}</h2>{more}</div>
{help_text}{content}</section>'''


def balance_card(balance, hidden):
    if hidden:
        value = "••••"
    elif balance is None:
        value = "—"
    else:
        value = ("−" if balance < 0 else "") + ledger.money(abs(balance))
    return f'''<section class="wallet-hero">
<div class="wallet-hero-top"><span>{ledger.icon("wallet")} Available balance</span><span>USD</span></div>
<strong>{value}</strong>
<div class="wallet-hero-actions">
<a href="/?view=payments">{ledger.icon("bank")} Add money</a>
<a href="/?view=send">{ledger.icon("send")} Send</a>
<a href="/?view=withdraw">{ledger.icon("out")} Withdraw</a>
</div></section>'''


def bank_card(owner, bank):
    if bank and bank["status"] == "verified":
        heading = "Test checking"
        detail = f"Ending in {dwolla.test_account_number(owner)[-4:]}"
        badge = '<span class="status processed">Verified</span>'
        link = ""
    else:
        heading = "Bank setup"
        detail = "Verify your test bank to move money by ACH."
        badge = ""
        link = '<a href="/?view=payments">Set up bank</a>'
    return f'''<section class="panel wallet-card">
<div class="section-header"><span class="wallet-glyph">{ledger.icon("bank")}</span>{badge}</div>
<h2>{heading}</h2><p>{detail}</p>{link}</section>'''


def payment_panel(view, owner, token):
    amount = '''<label>Amount <span class="amount-field"><span>$</span>
<input name="amount" required inputmode="decimal" placeholder="0.00" maxlength="10"></span></label>'''
    if view == "send":
        recipient = '<label>Recipient email <input name="recipient" type="email" required maxlength="254"></label>'
        return f'''<section class="panel wallet-card"><h2>Send to a Relay Wallet user</h2>
<p>The recipient needs an active sandbox wallet.</p>{form("wallet_send", token, "Send test funds", recipient + amount)}</section>'''
    funding = view == "payments"
    heading, route, action, button = (
        ("Add from your bank", "Test checking to Relay Wallet", "wallet_deposit", "Submit test deposit") if funding else
        ("Withdraw to your bank", "Relay Wallet to test checking", "wallet_withdraw", "Submit test withdrawal")
    )
    account = f'<div class="wallet-account"><span class="wallet-glyph">{ledger.icon("bank")}</span><div><strong>{route}</strong><small>Account ending {dwolla.test_account_number(owner)[-4:]}</small></div></div>'
    terms = '<p class="terms">By submitting, you authorize a one-time debit of the amount shown from your test bank.</p>' if funding else ""
    return f'<section class="panel wallet-card"><h2>{heading}</h2>{account}{form(action, token, button, amount + terms)}</section>'


def page(database, user, view, keys, token, error=""):
    if not all(keys):
        content = '<section class="panel wallet-card"><h2>Sandbox setup</h2><p>Set the Dwolla Sandbox Key and Secret in Railway to activate customer wallets.</p></section>'
        return content, error
    owner = wallet_id(user["id"], keys[0])
    setup = profile(database, owner)
    customer, bank = setup.get("customer"), setup.get("bank")
    if view == "activity":
        content = activity_panel(activity(database, owner), owner, token, full=True)
        return content + '<p class="wallet-archive"><a href="/?view=activity&amp;engine=local">View simulator history</a></p>', error
    if not customer:
        content = f'''<section class="panel wallet-card wallet-start">
<span class="wallet-glyph">{ledger.icon("wallet")}</span>
<h2>Activate your sandbox wallet</h2><p>Relay Wallet creates a verified test customer using sample details.</p>
{form("wallet_open", token, "Activate sandbox wallet")}</section>'''
        return content, error

    balance = None
    if not error and not user["hide_balances"]:
        try:
            balance = available_balance(keys, customer)
        except ValueError:
            error = "Your balance is temporarily unavailable. Refresh to check again."
    hero = balance_card(balance, user["hide_balances"])
    if view == "overview":
        recent = activity_panel(activity(database, owner, limit=5), owner, token)
        return f'{hero}<div class="wallet-grid">{recent}{bank_card(owner, bank)}</div>', error

    if view != "send" and not (bank and bank["status"] == "verified"):
        panel = setup_panel(owner, bank, token)
    else:
        panel = payment_panel(view, owner, token)
    return f'<div class="wallet-grid wallet-money">{panel}{hero}</div>', error
