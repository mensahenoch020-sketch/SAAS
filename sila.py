"""Sila API calls pinned to the sandbox environment."""
from base64 import b64encode
from functools import lru_cache
import json
import os
import re
from time import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID, uuid4

BASE = "https://sandbox.silamoney.com/0.2"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SilaError(ValueError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


REGISTRATION_FIELDS = {
    "user_handle", "app_handle", "reference", "created", "first_name", "last_name",
    "entity_name", "birthdate", "type", "identity_alias", "identity_value",
    "street_address_1", "city", "state", "postal_code", "country", "phone", "email",
    "header", "identity", "address", "entity", "contact",
}


def registration_error_details(exc):
    try:
        data = json.loads(exc.read(16384))
    except (ValueError, OSError, TimeoutError):
        return ""
    if not isinstance(data, dict):
        return ""
    found = set()

    def collect(details):
        if isinstance(details, dict):
            for key, value in details.items():
                field = key.rsplit(".", 1)[-1]
                if field in REGISTRATION_FIELDS:
                    found.add(field)
                if key in {"field", "path", "loc"} and isinstance(value, str):
                    field = value.rsplit(".", 1)[-1]
                    if field in REGISTRATION_FIELDS:
                        found.add(field)
                if isinstance(value, (dict, list)):
                    collect(value)
        elif isinstance(details, list):
            for item in details:
                if isinstance(item, str):
                    field = item.rsplit(".", 1)[-1]
                    if field in REGISTRATION_FIELDS:
                        found.add(field)
                else:
                    collect(item)

    collect(data.get("validation_details"))
    details = f" Validation fields: {', '.join(sorted(found))}." if found else ""
    reference = data.get("sila_reference_id")
    if isinstance(reference, str) and re.fullmatch(r"req_[a-zA-Z0-9]{1,64}", reference):
        details += f" Sila reference: {reference}."
    return details


def post(path, authorization, header_fields=None, **body):
    header = {
        "created": int(time()),
        "app_handle": os.getenv("SILA_APP_HANDLE", "").strip(),
        "version": "0.2",
        "reference": str(uuid4()),
    }
    header.update(header_fields or {})
    request = Request(f"{BASE}/{path}", data=json.dumps({"header": header, **body}).encode(),
                      headers={"Authorization": authorization, "Content-Type": "application/json",
                               "Accept": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            payload = json.loads(response.read(65536))
    except HTTPError as exc:
        with exc:
            status = exc.code
            details = registration_error_details(exc) if path == "register" and status == 400 else ""
        raise SilaError(f"Sila Sandbox returned HTTP {status} for {path}.{details}", status) from None
    except (URLError, TimeoutError, ValueError):
        raise SilaError(f"Could not verify the Sila Sandbox response for {path}.") from None
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise SilaError(f"Sila Sandbox did not confirm {path}.")
    return payload


def access_token():
    client_id = os.getenv("SILA_CLIENT_ID", "").strip()
    secret = os.getenv("SILA_CLIENT_SECRET", "").strip()
    if not (client_id and secret and os.getenv("SILA_APP_HANDLE", "").strip()):
        raise SilaError("Set the Sila sandbox client ID, client secret, and app handle in Railway.")
    credentials = b64encode(f"{client_id}:{secret}".encode()).decode("ascii")
    token = post("auth_token", f"Basic {credentials}").get("access_token")
    if not isinstance(token, dict) or not isinstance(token.get("token"), str) or not token["token"]:
        raise SilaError("Sila Sandbox did not return a valid test token.")
    return token["token"]


@lru_cache(maxsize=1)
def connection_status():
    try:
        access_token()
    except SilaError as exc:
        return str(exc)
    return "Connected. Sila Sandbox accepted your credentials."


def flow_uuid():
    try:
        return str(UUID(os.getenv("SILA_KYC_FLOW_UUID", "").strip()))
    except ValueError:
        raise SilaError("Set SILA_KYC_FLOW_UUID to your approved Sandbox Flow UUID.") from None


def register_test_customer(token, handle):
    # This fixture deliberately uses a reserved phone and unassignable SSN prefix.
    test_ssn = f"000{int(handle[5:], 16) % 1000000:06d}"
    return post("register", f"Bearer {token}", {"user_handle": handle},
                address={"street_address_1": "123 Main Street", "city": "Portland",
                         "state": "OR", "country": "US", "postal_code": "97204"},
                identity={"identity_alias": "SSN", "identity_value": test_ssn},
                contact={"phone": "503-555-0100", "email": f"{handle}@example.com"},
                entity={"first_name": "IND", "last_name": "CVI 10",
                        "birthdate": "1990-01-01", "type": "individual"})


def start_verification(token, handle, flow):
    return post("kyc", f"Bearer {token}", {"user_handle": handle}, flow=flow, kyc_level="KYC-PRIORITY")


def verification_status(token, handle, flow):
    response = post("get_verifications", f"Bearer {token}", {"user_handle": handle})
    for item in response.get("verifications", []):
        if isinstance(item, dict) and item.get("flow") == flow:
            return item.get("verification_status", "unknown")
    return None
