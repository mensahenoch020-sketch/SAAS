"""Operator-only Dwolla Sandbox balance-transfer test."""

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
            raise ValueError(f"Dwolla could not {step} (HTTP {exc.code}). {guidance}".strip()) from None
        except (URLError, OSError):
            raise ValueError(f"Dwolla did not respond while trying to {step}. Run the test again to resume.") from None
        except ValueError:
            raise ValueError(f"Dwolla returned an unreadable response while trying to {step}.") from None

    def create(self, step, collection, payload, request_id):
        _, location = self.request(step, "/" + collection, json.dumps(payload).encode(),
                                   {"Authorization": self.authorization, "Content-Type": MEDIA_TYPE,
                                    "Idempotency-Key": request_id})
        return sandbox_path(location, collection)

    def balance(self, owner, label):
        body, _ = self.request(f"find the {label} balance", owner + "/funding-sources?removed=false")
        for source in body.get("_embedded", {}).get("funding-sources", []):
            if source.get("type") == "balance" and source.get("status") == "verified":
                return sandbox_path(source.get("_links", {}).get("self", {}).get("href"), "funding-sources")
        raise ValueError(f"Dwolla did not provide a verified Sandbox balance for the {label}.")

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


def create_once(database, run, api, step, description, collection, payload):
    with closing(connect(database)) as db, db:
        db.execute("INSERT OR IGNORE INTO dwolla_test_steps (run, step, request_id, started) VALUES (?, ?, ?, ?)",
                   (run, step, str(uuid4()), int(time())))
        row = db.execute("SELECT * FROM dwolla_test_steps WHERE run = ? AND step = ?", (run, step)).fetchone()
    if row["path"]:
        return row["path"]
    # Dwolla keeps idempotency keys for 24 hours. Leave a margin for request timing.
    if time() - row["started"] >= 23 * 60 * 60:
        raise ValueError(f"The earlier attempt to {description} has no saved result. "
                         "Check Dwolla Sandbox activity for the original request.")
    path = api.create(description, collection, {**payload, "correlationId": row["request_id"]}, row["request_id"])
    with closing(connect(database)) as db, db:
        db.execute("UPDATE dwolla_test_steps SET path = ? WHERE run = ? AND step = ?", (path, run, step))
    return path


def peer_step(database, run):
    with closing(connect(database)) as db:
        return db.execute("SELECT path, status FROM dwolla_test_steps WHERE run = ? AND step = 'peer'", (run,)).fetchone()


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
    peer = peer_step(database, run)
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
    with closing(connect(database)) as db, db:
        db.execute("UPDATE dwolla_test_steps SET status = ? WHERE run = ? AND step = 'peer'", (status, run))


def panel(database, config, token):
    if not config:
        return ('<section class="panel"><h2>Dwolla Sandbox</h2>'
                '<p>To run the test, sign in with the Relay Wallet email set in Railway as '
                '<code>DWOLLA_TEST_OPERATOR_EMAIL</code>.</p></section>')
    key, secret, run = config
    if not key or not secret:
        return ('<section class="panel"><h2>Dwolla Sandbox</h2>'
                '<p>Add the Sandbox Key and Secret in Railway to run the transfer test.</p></section>')
    peer = peer_step(database, run)
    summary = "Create two test customers and send $1.00 between their Dwolla Sandbox balances."
    button = "Run Dwolla sandbox test"
    if peer and peer["path"]:
        transfer_id = peer["path"].rsplit("/", 1)[-1]
        summary = f"Dwolla transfer ID {transfer_id}. Status {peer['status'] or 'awaiting check'}."
        button = "Check transfer status"
    return f'''<section class="panel"><h2>Dwolla Sandbox</h2><p role="status">{escape(summary)}</p>
<form class="form" method="post" action="/?view=settings"><input type="hidden" name="token" value="{escape(token)}">
<button name="action" value="dwolla_test">{button}</button></form></section>'''
