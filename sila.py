"""Sila API calls pinned to the sandbox environment."""
from base64 import b64encode
from functools import lru_cache
from hashlib import sha256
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
    def __init__(self, message, status=None, *, before_registration=False):
        super().__init__(message)
        self.status = status
        self.before_registration = before_registration


REGISTRATION_FIELDS = {
    "user_handle", "app_handle", "reference", "created", "first_name", "last_name",
    "entity_name", "birthdate", "type", "identity_alias", "identity_value",
    "street_address_1", "city", "state", "postal_code", "country", "phone", "email",
    "header", "identity", "address", "entity", "contact", "address_alias", "contact_alias",
    "crypto_address", "id_document", "version",
}

FIELD_ALIASES = {field.replace("_", ""): field for field in REGISTRATION_FIELDS}
FIELD_ALIASES.update({
    "addressline1": "street_address_1",
    "applicationhandle": "app_handle",
    "dateofbirth": "birthdate",
    "dob": "birthdate",
    "emailaddress": "email",
    "phonenumber": "phone",
    "socialsecuritynumber": "identity_value",
    "ssn": "identity_value",
    "username": "user_handle",
    "zip": "postal_code",
    "zipcode": "postal_code",
})
FIELD_WRAPPERS = "\"'`()[]{}<>.,:;!?"


def registration_field(path):
    parts = re.split(r"[./\[\]]+", path.strip(FIELD_WRAPPERS))
    return FIELD_ALIASES.get(parts[-1].strip(FIELD_WRAPPERS).lower().replace("_", ""))


def registration_echoes(header, body):
    echoes = {}
    for record in (header, *(body.get(section, {}) for section in ("address", "identity", "contact", "entity"))):
        for key, value in record.items():
            if key not in REGISTRATION_FIELDS or not isinstance(value, str) or len(value) < 4:
                continue
            echoes[value.casefold()] = key
            if key in {"identity_value", "phone"}:
                echoes[re.sub(r"\D", "", value)] = key
            elif key == "email" and "@" in value:
                echoes[value.rsplit("@", 1)[1].casefold()] = "email"
    return echoes


REGISTRATION_REASONS = (
    (r"\b(?:ssn|social security number|identity)\b.{0,120}\b(?:already|duplicate|unique)\b|"
     r"\bduplicate\b.{0,120}\b(?:ssn|identity)\b", "Sila reported a duplicate test identity."),
    (r"\b(?:user[_ ]?handle|handle)\b.{0,120}\b(?:already|taken|in use)\b",
     "Sila reported that the test customer handle is already in use."),
    (r"\b(?:ssn|social security number|identity)\b.{0,120}\b(?:invalid|pattern|format|regex)\b|"
     r"\binvalid\b.{0,120}\b(?:ssn|identity)\b", "Sila rejected the test identity format."),
    (r"\b(?:not enabled|not allowed|not configured|not authorized|not permitted)\b",
     "Sila reported that this operation may be restricted for the sandbox app."),
)

# Show useful wording from otherwise unknown API errors without reflecting
# arbitrary values, identifiers, or response bodies into the settings page.
DIAGNOSTIC_WORDS = REGISTRATION_FIELDS | set("""
    a account active address alias allowed already an and application approved are available
    banking be begin cannot check city code configuration configured contact could country
    create created customer denied digit digits disabled does duplicate either enabled
    enrolled entity exists expected failed field fields for format found have has id
    identity in inactive individual invalid is it kyc length match missing must name
    no not of on only phone postal priority processing provided register registered
    registration rejected request required requires sandbox security social ssn state
    street submitted supported test the this to type unable unique unsupported us use
    user valid validate validation value verification was with zip
""".split())


def masked_diagnostic(message, echoes):
    # Translate echoed test values into their field names before masking.
    # Long, multi-word values must be matched before their individual words.
    for value in sorted(echoes, key=len, reverse=True):
        message = re.sub(r"(?<![\w@-])" + re.escape(value) + r"(?![\w@-])",
                         echoes[value], message, flags=re.IGNORECASE)
    tokens = []
    for token in message.split()[:45]:
        word = token.strip(".,:;!?").lower()
        field = registration_field(token)
        if field:
            punctuation = token[-1] if token[-1] in ".,:;!?" else ""
            tokens.append(field + punctuation)
        elif word in DIAGNOSTIC_WORDS:
            tokens.append(token)
        elif not tokens or tokens[-1] != "[redacted]":
            tokens.append("[redacted]")
    return " ".join(tokens) if any(token != "[redacted]" for token in tokens) else ""


def invalid_field_diagnostic(message, echoes, protected_values):
    # Preserve short, plain field labels in this specific sandbox error.
    # Known request values become field names, and credential-like values
    # fall back to the usual masking.
    match = re.fullmatch(r"(.{1,64}?)\s+is invalid[.!]?", message.strip(), re.IGNORECASE)
    if not match:
        return ""
    subject = match[1].strip(FIELD_WRAPPERS)
    subject_key = subject.casefold()
    if any(value and (value in subject_key or (len(subject_key) >= 4 and subject_key in value))
           for value in protected_values):
        return "[redacted] is invalid."
    field = echoes.get(subject_key) or registration_field(subject)
    if field:
        return f"{field} is invalid."
    if re.fullmatch(r"[A-Za-z][A-Za-z_-]{0,23}(?: [A-Za-z][A-Za-z_-]{0,23}){0,5}", subject):
        return f"{subject} is invalid."
    return "[redacted] is invalid."


def registration_error_details(exc, echoes, authorization):
    try:
        data = json.loads(exc.read(16384))
    except (ValueError, OSError, TimeoutError):
        data = None
    structured = isinstance(data, dict)
    if not structured:
        data = {}
    found = set()
    messages = []

    def collect(details):
        if isinstance(details, dict):
            for key, value in details.items():
                field = registration_field(key)
                if field:
                    found.add(field)
                if key in {"field", "path", "loc"} and isinstance(value, str):
                    field = registration_field(value)
                    if field:
                        found.add(field)
                if isinstance(value, (dict, list)):
                    collect(value)
                elif isinstance(value, str) and key not in {"field", "path", "loc"}:
                    messages.append(value)
        elif isinstance(details, list):
            for item in details:
                collect(item)
        elif isinstance(details, str):
            field = registration_field(details)
            if field:
                found.add(field)
            else:
                messages.append(details)

    collect(data.get("validation_details"))
    for key in ("message", "error", "detail", "errors", "error_message", "description", "reason"):
        collect(data.get(key))
    details = f" Validation fields: {', '.join(sorted(found))}." if found else ""
    for pattern, explanation in REGISTRATION_REASONS:
        if any(re.search(pattern, message, re.IGNORECASE) for message in messages):
            details += f" {explanation}"
            break
    else:
        protected_values = (
            authorization.casefold(),
            authorization.partition(" ")[2].casefold(),
            os.getenv("SILA_CLIENT_ID", "").strip().casefold(),
            os.getenv("SILA_CLIENT_SECRET", "").strip().casefold(),
            os.getenv("SECRET_KEY", "").strip().casefold(),
        )
        diagnostics = [invalid_field_diagnostic(message, echoes, protected_values) for message in messages]
        diagnostics = [message for message in diagnostics if message]
        if diagnostics:
            diagnostic = next((message for message in diagnostics if not message.startswith("[redacted]")),
                              diagnostics[0])
            details += f" Provider validation: {diagnostic}"
        else:
            for message in messages:
                excerpt = masked_diagnostic(message, echoes)
                if excerpt:
                    details += f" Provider detail (masked): {excerpt}"
                    break
    headers = exc.headers or {}
    for reference in (data.get("sila_reference_id"), headers.get("x-sila-reference-id"), headers.get("x-request-id")):
        if isinstance(reference, str) and re.fullmatch(
            r"req_[a-zA-Z0-9_-]{1,64}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}",
            reference,
        ):
            details += f" Provider reference: {reference}."
            break
    if not structured:
        return " No structured error details were available." + details
    return details or " The provider did not return a recognized validation reason."


def post(path, authorization, header_fields=None, *, include_version=True, **body):
    header = {
        "created": int(time()),
        "app_handle": os.getenv("SILA_APP_HANDLE", "").strip(),
        "reference": str(uuid4()),
    }
    if include_version:
        header["version"] = "0.2"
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
            details = ""
            if path == "register" and status == 400:
                details = registration_error_details(exc, registration_echoes(header, body), authorization)
                details += f" Relay request reference: {header['reference']}."
        raise SilaError(f"Sila Sandbox returned HTTP {status} for {path}.{details}", status) from None
    except (URLError, TimeoutError, ValueError):
        raise SilaError(f"Could not verify the Sila Sandbox response for {path}.") from None
    if isinstance(payload, dict) and payload.get("success") is True:
        return payload
    if (
        path == "check_handle" and isinstance(payload, dict)
        and payload.get("success") is False and payload.get("status") == "FAILURE"
        and isinstance(payload.get("message"), str)
        and re.search(r"\b(?:is (?:already )?taken|already in use)\b", payload["message"], re.IGNORECASE)
    ):
        return payload
    raise SilaError(f"Sila Sandbox did not confirm {path}.")


def configured():
    return any(os.getenv(name, "").strip() for name in (
        "SILA_CLIENT_ID", "SILA_CLIENT_SECRET", "SILA_APP_HANDLE", "SILA_TEST_OPERATOR_EMAIL",
    ))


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


def register_test_customer(token, handle, *, use_sila_sample=False):
    authorization = f"Bearer {token}"
    customer_header = {"user_handle": handle}
    default_email = f"{handle}@example.com"
    test_email = os.getenv("SILA_TEST_CONTACT_EMAIL", "").strip() or default_email
    if len(test_email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", test_email):
        raise SilaError(
            "Set SILA_TEST_CONTACT_EMAIL to a valid test mailbox in Railway.",
            before_registration=True,
        )
    try:
        availability = post("check_handle", authorization, customer_header, message="header_msg")
        if availability["success"] is False:
            customer = post("get_entity", authorization, customer_header, message="header_msg")
    except SilaError as exc:
        raise SilaError(
            f"Registration was not submitted. {exc}", exc.status, before_registration=True
        ) from None
    if availability["success"] is False:
        emails = customer.get("emails")
        expected_emails = {test_email.casefold(), default_email.casefold()}
        if (
            customer.get("user_handle") == handle
            and customer.get("entity_type") == "individual"
            and isinstance(emails, list)
            and any(isinstance(entry, dict) and isinstance(entry.get("email"), str)
                    and entry["email"].casefold() in expected_emails for entry in emails)
        ):
            return
        raise SilaError("Sila Sandbox already uses this handle for a different record.", before_registration=True)
    if use_sila_sample:
        # Register (individual) from Sila's JWT Postman collection. The handle
        # and email stay unique to this test customer so we can recover retries.
        post("register", authorization, customer_header, include_version=False,
             address={"address_alias": "Home", "street_address_1": "123 NW 1st Ave.", "city": "Portland",
                      "state": "OR", "country": "US", "postal_code": "97200"},
             identity={"identity_alias": "SSN", "identity_value": "123-45-2222"},
             contact={"phone": "1231231234", "email": test_email},
             entity={"entity_name": "Postman User", "first_name": "Postman", "last_name": "User",
                     "birthdate": "1990-01-31"})
        return
    # Sila requires separate test identities. Generate a stable, valid-format value
    # from the test handle so a retry reuses the same synthetic identity.
    digits = sha256(f"relay-sila-test:{handle}".encode()).digest()
    area = 100 + int.from_bytes(digits[:4]) % 798
    if area >= 666:
        area += 1
    group = 1 + int.from_bytes(digits[4:8]) % 99
    serial = 1 + int.from_bytes(digits[8:12]) % 9999
    test_identity = f"{area:03d}-{group:02d}-{serial:04d}"
    post("register", authorization, customer_header,
         address={"address_alias": "Home", "street_address_1": "920 SW 6th Ave", "city": "Portland",
                  "state": "OR", "country": "US", "postal_code": "97204"},
         identity={"identity_alias": "SSN", "identity_value": test_identity},
         contact={"phone": "503-555-0100", "email": test_email},
         entity={"entity_name": "Relay Example", "first_name": "Relay", "last_name": "Example",
                 "birthdate": "1990-01-31"})


def start_verification(token, handle, flow):
    return post("kyc", f"Bearer {token}", {"user_handle": handle}, flow=flow, kyc_level="KYC-PRIORITY")


def verification_status(token, handle, flow):
    response = post("get_verifications", f"Bearer {token}", {"user_handle": handle})
    for item in response.get("verifications", []):
        if isinstance(item, dict) and item.get("flow") == flow:
            return item.get("verification_status", "unknown")
    return None
