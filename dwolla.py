"""Operator-only Dwolla Sandbox balance and ACH transfer tests."""

import base64
from contextlib import closing
from hashlib import sha256
from html import escape
import json
import os
import re
from time import monotonic, time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from ledger import connect

ORIGIN = "https://api-sandbox.dwolla.com"
MEDIA_TYPE = "application/vnd.dwolla.v1.hal+json"
UUID_PATTERN = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
TEST_ROUTING = "222222226"
ACH_ACTIONS = {"dwolla_ach_link", "dwolla_ach_verify", "dwolla_ach_deposit", "dwolla_ach_payout", "dwolla_ach_check"}
ERROR_GUIDANCE = {
    "InvalidAccountStatus": "Confirm your email in the Dwolla Sandbox dashboard.",
    "InsufficientFunds": "Check the available test balance in Dwolla Sandbox.",
    "InvalidFundingSource": "Dwolla rejected one of the Sandbox balances as a funding source.",
    "NotAllowed": "Dwolla does not allow this operation for the selected Sandbox account or funding source.",
    "Duplicate": "Dwolla already has a matching test record.",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS dwolla_test_steps (
    run TEXT NOT NULL,
    step TEXT NOT NULL,
    request_id TEXT NOT NULL,
    started INTEGER NOT NULL,
    path TEXT,
    status TEXT,
    PRIMARY KEY (run, step)
)
"""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class SandboxHTTPError(ValueError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def configured():
    return any(os.getenv(name, "").strip() for name in (
        "DWOLLA_SANDBOX_KEY", "DWOLLA_SANDBOX_SECRET", "DWOLLA_TEST_OPERATOR_EMAIL",
    ))


def configuration(user):
    if user["email"] != os.getenv("DWOLLA_TEST_OPERATOR_EMAIL", "").strip().lower():
        return None
    key = os.getenv("DWOLLA_SANDBOX_KEY", "").strip()
    secret = os.getenv("DWOLLA_SANDBOX_SECRET", "").strip()
    run = sha256(f"{user['id']}:{key}".encode()).hexdigest()
    return key, secret, run


def sandbox_path(url, collection):
    if not isinstance(url, str) or not re.fullmatch(rf"{re.escape(ORIGIN)}/{collection}/{UUID_PATTERN}", url, re.I):
        raise ValueError(f"Dwolla did not return a valid Sandbox link for {collection}.")
    return url[len(ORIGIN):]


def read_json(response):
    limit = 128 * 1024
    raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Unexpected Dwolla response size.")
    result = json.loads(raw) if raw else {}
    if not isinstance(result, dict):
        raise ValueError("Unexpected Dwolla response.")
    return result


class Sandbox:
    def __init__(self, key, secret):
        self.opener = build_opener(NoRedirect())
        self.deadline = monotonic() + 18
        basic = base64.b64encode(f"{key}:{secret}".encode()).decode("ascii")
        body, _ = self.request("sign in to Sandbox", "/token", b"grant_type=client_credentials",
                               {"Authorization": f"Basic {basic}",
                                "Content-Type": "application/x-www-form-urlencoded",
                                "Accept": "application/json"})
        token = body.get("access_token")
        if not isinstance(token, str) or not re.fullmatch(r"[\x21-\x7e]+", token):
            raise ValueError("Dwolla did not return a Sandbox access token.")
        self.authorization = f"Bearer {token}"

    def request(self, step, path, data=None, headers=None):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise ValueError("The test paused at Dwolla. Run it again to resume from its saved progress.")
        request_headers = {"Accept": MEDIA_TYPE}
        request_headers.update(headers or {"Authorization": self.authorization})
        request = Request(ORIGIN + path, data=data, headers=request_headers)
        try:
            with self.opener.open(request, timeout=min(5, remaining)) as response:
                return read_json(response), response.headers.get("Location", "")
        except HTTPError as exc:
            with exc:
                try:
                    error = read_json(exc)
                except (ValueError, OSError):
                    error = {}
            codes = [error.get("code")]
            if error.get("code") == "ValidationError":
                codes.extend(item.get("code") for item in error.get("_embedded", {}).get("errors", [])
                             if isinstance(item, dict))
            guidance = next((ERROR_GUIDANCE[code] for code in codes
                             if isinstance(code, str) and code in ERROR_GUIDANCE), "")
            if not guidance and path == "/token" and exc.code in (400, 401, 403):
                guidance = "Check that the Key and Secret came from the same Sandbox application."
            elif exc.code == 409:
                guidance = "Wait a moment, then run the test again to check the existing request."
            raise SandboxHTTPError(f"Dwolla could not {step} (HTTP {exc.code}). {guidance}".strip(), exc.code) from None
        except (URLError, OSError):
            raise ValueError(f"Dwolla did not respond while trying to {step}. Run the test again to resume.") from None
        except ValueError:
            raise ValueError(f"Dwolla returned an unreadable response while trying to {step}.") from None

    def post(self, step, path, payload=None, request_id=None):
        headers = {"Authorization": self.authorization, "Content-Type": MEDIA_TYPE}
        if request_id:
            headers["Idempotency-Key"] = request_id
        data = json.dumps(payload).encode() if payload is not None else b""
        return self.request(step, path, data, headers)

    def create(self, step, collection, payload, request_id, parent=""):
        _, location = self.post(step, parent + "/" + collection, payload, request_id)
        return sandbox_path(location, collection)

    def funding_sources(self, owner, step):
        body, _ = self.request(step, owner + "/funding-sources?removed=false")
        return body.get("_embedded", {}).get("funding-sources", [])

    def balance(self, owner, label):
        for source in self.funding_sources(owner, f"find the {label} balance"):
            if source.get("type") == "balance" and source.get("status") == "verified":
                return sandbox_path(source.get("_links", {}).get("self", {}).get("href"), "funding-sources")
        raise ValueError(f"Dwolla did not provide a verified Sandbox balance for the {label}.")

    def test_bank(self, owner, name):
        sources = self.funding_sources(owner, "look for the linked test bank")
        matches = [source for source in sources if source.get("type") == "bank" and source.get("name") == name]
        if len(matches) > 1:
            raise ValueError("Dwolla returned multiple matching test banks.")
        if matches:
            return sandbox_path(matches[0].get("_links", {}).get("self", {}).get("href"), "funding-sources")
        return None

    def bank_details(self, path):
        body, _ = self.request("check the linked test bank", path)
        if body.get("type") != "bank" or body.get("removed") is True:
            raise ValueError("Dwolla could not find an active linked test bank.")
        return body

    def verify_test_bank(self, path):
        bank = self.bank_details(path)
        if bank.get("status") == "verified":
            return
        links = bank.get("_links", {})
        micro_deposits = path + "/micro-deposits"
        if "failed-verification-micro-deposits" in links:
            raise ValueError("Dwolla marked micro-deposit verification as failed for this test bank.")
        if "initiate-micro-deposits" in links:
            self.post("send the test micro-deposits", micro_deposits)
        elif "verify-micro-deposits" not in links:
            micro, _ = self.request("find the test micro-deposits", micro_deposits)
            if micro.get("status") not in {"pending", "processed"}:
                raise ValueError("Dwolla has no test micro-deposits ready for verification.")
        self.post("verify the test micro-deposits", micro_deposits, {
            "amount1": {"value": "0.02", "currency": "USD"},
            "amount2": {"value": "0.03", "currency": "USD"},
        })
        if self.bank_details(path).get("status") != "verified":
            raise ValueError("Dwolla has not marked the test bank as verified yet. Check again in a moment.")

    def transfer_status(self, path, label):
        body, _ = self.request(f"check the {label} transfer", path)
        status = body.get("status")
        if status not in ("processed", "pending", "failed", "cancelled"):
            raise ValueError(f"Dwolla did not return a recognized status for the {label} transfer.")
        return status


def fixture(run, role):
    return {
        "firstName": "verified", "lastName": f"Relay {role.title()}",
        "email": f"relay-{role}-{run[:24]}@example.com",
        "type": "personal", "address1": "99-99 33rd St", "city": "Long Island City",
        "state": "NY", "postalCode": "11101", "dateOfBirth": "1980-09-12", "ssn": "1234",
    }


def create_once(database, run, api, step, description, collection, payload, *, bank_owner=""):
    with closing(connect(database)) as db, db:
        db.execute("INSERT OR IGNORE INTO dwolla_test_steps (run, step, request_id, started) VALUES (?, ?, ?, ?)",
                   (run, step, str(uuid4()), int(time())))
        row = db.execute("SELECT * FROM dwolla_test_steps WHERE run = ? AND step = ?", (run, step)).fetchone()
    if row["path"]:
        return row["path"]
    path = api.test_bank(bank_owner, payload["name"]) if bank_owner else None
    if not path:
        # Dwolla keeps idempotency keys for 24 hours. Leave a margin for request timing.
        if time() - row["started"] >= 23 * 60 * 60:
            raise ValueError(f"The earlier attempt to {description} has no saved result. "
                             "Check Dwolla Sandbox activity for the original request.")
        if not bank_owner:
            payload = {**payload, "correlationId": row["request_id"]}
        path = api.create(description, collection, payload, row["request_id"], bank_owner)
    with closing(connect(database)) as db, db:
        db.execute("UPDATE dwolla_test_steps SET path = ? WHERE run = ? AND step = ?", (path, run, step))
    return path


def test_step(database, run, step):
    with closing(connect(database)) as db:
        return db.execute("SELECT path, status FROM dwolla_test_steps WHERE run = ? AND step = ?", (run, step)).fetchone()


def save_status(database, run, step, status):
    with closing(connect(database)) as db, db:
        db.execute("UPDATE dwolla_test_steps SET status = ? WHERE run = ? AND step = ?", (status, run, step))


def transfer(database, run, api, step, label, source, target):
    return create_once(database, run, api, step, f"send the {label} transfer", "transfers", {
        "_links": {"source": {"href": ORIGIN + source}, "destination": {"href": ORIGIN + target}},
        "amount": {"currency": "USD", "value": "1.00"},
    })


def run_test(database, config):
    key, secret, run = config
    if not key or not secret:
        raise ValueError("Set DWOLLA_SANDBOX_KEY and DWOLLA_SANDBOX_SECRET in Railway, then deploy.")
    api = Sandbox(key, secret)
    peer = test_step(database, run, "peer")
    path = peer["path"] if peer else None
    if not path:
        root, _ = api.request("find your Sandbox account", "/")
        account = sandbox_path(root.get("_links", {}).get("account", {}).get("href"), "accounts")
        main_balance = api.balance(account, "Sandbox account")
        sender = create_once(database, run, api, "sender", "create the test sender", "customers", fixture(run, "sender"))
        recipient = create_once(database, run, api, "recipient", "create the test recipient", "customers",
                                fixture(run, "recipient"))
        sender_balance = api.balance(sender, "test sender")
        recipient_balance = api.balance(recipient, "test recipient")
        seed = transfer(database, run, api, "seed", "test funding", main_balance, sender_balance)
        status = api.transfer_status(seed, "test funding")
        if status != "processed":
            raise ValueError(f"Dwolla reports the test funding transfer as {status}. "
                             f"Dwolla transfer ID {seed.rsplit('/', 1)[-1]}.")
        path = transfer(database, run, api, "peer", "customer-to-customer", sender_balance, recipient_balance)
    status = api.transfer_status(path, "customer-to-customer")
    save_status(database, run, "peer", status)


def test_account_number(run):
    return f"918{int(run[:8], 16):010d}"


def refresh_transfer(database, run, api, step, path, label):
    status = api.transfer_status(path, label)
    save_status(database, run, step, status)
    return status


def run_ach_test(database, config, action, form):
    key, secret, run = config
    if not key or not secret:
        raise ValueError("Set your Dwolla Sandbox Key and Secret in Railway, then deploy.")
    peer = test_step(database, run, "peer")
    sender = test_step(database, run, "sender")
    if not peer or peer["status"] != "processed" or not sender or not sender["path"]:
        raise ValueError("Complete the Dwolla balance transfer test before starting the manual ACH test.")
    bank = test_step(database, run, "ach_bank")
    if action == "dwolla_ach_link":
        if (form.get("routing", "").strip(), form.get("account", "").strip()) != (TEST_ROUTING, test_account_number(run)):
            raise ValueError("Enter the sample routing and account numbers shown under Manual ACH test.")
        api = Sandbox(key, secret)
        create_once(database, run, api, "ach_bank", "link the test bank", "funding-sources", {
            "routingNumber": TEST_ROUTING, "accountNumber": test_account_number(run),
            "bankAccountType": "checking", "name": f"Relay ACH Test {run[:16]}", "verified": False,
        }, bank_owner=sender["path"])
        return

    if not bank or not bank["path"]:
        raise ValueError("Link the test bank first.")
    if action == "dwolla_ach_verify":
        Sandbox(key, secret).verify_test_bank(bank["path"])
        save_status(database, run, "ach_bank", "verified")
        return

    if bank["status"] != "verified":
        raise ValueError("Verify the test bank first.")
    deposit = test_step(database, run, "ach_deposit")
    payout = test_step(database, run, "ach_payout")
    api = Sandbox(key, secret)
    if action == "dwolla_ach_check":
        for step, record, label in (("ach_deposit", deposit, "ACH deposit"), ("ach_payout", payout, "ACH payout")):
            if record and record["path"]:
                refresh_transfer(database, run, api, step, record["path"], label)
        return

    if action == "dwolla_ach_payout" and payout and payout["path"]:
        refresh_transfer(database, run, api, "ach_payout", payout["path"], "ACH payout")
        return
    if action == "dwolla_ach_deposit" and deposit and deposit["path"]:
        refresh_transfer(database, run, api, "ach_deposit", deposit["path"], "ACH deposit")
        return

    if action == "dwolla_ach_payout":
        if not deposit or not deposit["path"]:
            raise ValueError("Submit the test deposit before starting the payout.")
        if refresh_transfer(database, run, api, "ach_deposit", deposit["path"], "ACH deposit") != "processed":
            raise ValueError("Wait for Dwolla to process the ACH deposit before starting the payout.")

    if api.bank_details(bank["path"]).get("status") != "verified":
        raise ValueError("Dwolla no longer shows the linked test bank as verified.")
    balance = api.balance(sender["path"], "test sender")
    if action == "dwolla_ach_deposit":
        step, label, source, target = "ach_deposit", "ACH deposit", bank["path"], balance
    else:
        step, label, source, target = "ach_payout", "ACH payout", balance, bank["path"]
    path = transfer(database, run, api, step, label, source, target)
    refresh_transfer(database, run, api, step, path, label)


def ach_panel(database, run, token):
    bank = test_step(database, run, "ach_bank")
    deposit = test_step(database, run, "ach_deposit")
    payout = test_step(database, run, "ach_payout")
    fields = ""
    stages = []
    check = ""
    if not bank or not bank["path"]:
        fields = f"""<p>Use sample details. Routing <code>{TEST_ROUTING}</code> · Account <code>{test_account_number(run)}</code></p>
<label>Routing number <input name="routing" required inputmode="numeric" maxlength="9" autocomplete="off"></label>
<label>Account number <input name="account" required inputmode="numeric" maxlength="13" autocomplete="off"></label>"""
        action, label = "link", "Link test bank"
    elif bank["status"] != "verified":
        stages.append("Test bank linked. Verify it with Dwolla’s sample micro-deposits.")
        action, label = "verify", "Verify test bank"
    elif not deposit or not deposit["path"]:
        stages.append("Test bank verified by Dwolla.")
        action, label = "deposit", "Start $1 ACH deposit"
    elif deposit["status"] == "processed" and (not payout or not payout["path"]):
        action, label = "payout", "Start $1 ACH payout"
    else:
        action, label = "check", "Check ACH status"

    for record, kind in ((deposit, "Deposit"), (payout, "Payout")):
        if record and record["path"]:
            transfer_id = record["path"].rsplit("/", 1)[-1]
            stages.append(f"{kind} $1.00 · {record['status'] or 'awaiting check'} · {transfer_id}")
            if record["status"] == "pending":
                check = ('<p>Click <strong>Process bank transfers</strong> in your '
                         '<a href="https://dashboard-sandbox.dwolla.com/" target="_blank" rel="noopener noreferrer">'
                         'Dwolla Sandbox dashboard</a>, then return here and click <strong>Check ACH status</strong>. '
                         'The dashboard action can process other pending transfers in this sandbox.</p>')
    if deposit and payout and deposit["status"] == payout["status"] == "processed":
        stages.append("Manual ACH test complete.")
    status = "".join(f'<p role="status">{escape(stage)}</p>' for stage in stages)
    return f'''<section class="panel"><h2>Manual ACH test</h2>{status}{check}
<form class="form" method="post" action="/?view=settings"><input type="hidden" name="token" value="{escape(token)}">
{fields}<button name="action" value="dwolla_ach_{action}">{label}</button></form></section>'''


def panel(database, config, token):
    if not config:
        return ('<section class="panel"><h2>Dwolla Sandbox</h2>'
                '<p>To run the test, sign in with the Relay Wallet email set in Railway as '
                '<code>DWOLLA_TEST_OPERATOR_EMAIL</code>.</p></section>')
    key, secret, run = config
    if not key or not secret:
        return ('<section class="panel"><h2>Dwolla Sandbox</h2>'
                '<p>Add the Sandbox Key and Secret in Railway to run the transfer test.</p></section>')
    peer = test_step(database, run, "peer")
    summary = "Create two test customers and send $1.00 between their Dwolla Sandbox balances."
    button = "Run Dwolla sandbox test"
    if peer and peer["path"]:
        transfer_id = peer["path"].rsplit("/", 1)[-1]
        summary = f"Dwolla transfer ID {transfer_id}. Status {peer['status'] or 'awaiting check'}."
        button = "Check transfer status"
    ach = ach_panel(database, run, token) if peer and peer["status"] == "processed" else ""
    return f'''<section class="panel"><h2>Dwolla Sandbox</h2><p role="status">{escape(summary)}</p>
<form class="form" method="post" action="/?view=settings"><input type="hidden" name="token" value="{escape(token)}">
<button name="action" value="dwolla_test">{button}</button></form></section>{ach}'''
