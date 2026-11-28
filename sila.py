"""Sila sandbox authentication check for Relay Wallet."""
from base64 import b64encode
from functools import lru_cache
import json
import os
from time import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@lru_cache(maxsize=1)
def connection_status():
    client_id = os.getenv("SILA_CLIENT_ID", "").strip()
    secret = os.getenv("SILA_CLIENT_SECRET", "").strip()
    handle = os.getenv("SILA_APP_HANDLE", "").strip()
    if not (client_id and secret and handle):
        return "Set the Sila sandbox client ID, client secret, and app handle in Railway."
    credentials = b64encode(f"{client_id}:{secret}".encode()).decode("ascii")
    body = {"header": {
        "created": int(time()),
        "app_handle": handle,
        "version": "0.2",
        "reference": str(uuid4()),
    }}
    request = Request("https://sandbox.silamoney.com/0.2/auth_token",
                      data=json.dumps(body).encode(), headers={
        "Authorization": f"Basic {credentials}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            payload = json.loads(response.read(16384))
            if isinstance(payload, dict) and payload.get("success") is True:
                token = payload.get("access_token")
                if isinstance(token, dict) and isinstance(token.get("token"), str) and token["token"]:
                    return "Connected. Sila Sandbox accepted your credentials."
        return "Sila Sandbox did not return a valid test token."
    except HTTPError as exc:
        status = exc.code
        exc.close()
        if status in {400, 401, 403, 422}:
            return f"Sila Sandbox rejected authentication (HTTP {status}). Check that all three values came from the same sandbox app."
        return f"Sila Sandbox returned HTTP {status}. Redeploy to retry the check."
    except (URLError, TimeoutError, ValueError):
        return "Could not verify the Sila Sandbox connection. Redeploy to try again."
