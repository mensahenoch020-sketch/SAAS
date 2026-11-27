"""Read-only Moov credential check for the Relay Wallet sandbox."""
from base64 import b64encode
from functools import lru_cache
import os
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@lru_cache(maxsize=1)
def connection_status():
    public = os.getenv("MOOV_PUBLIC_KEY", "").strip()
    secret = os.getenv("MOOV_SECRET_KEY", "").strip()
    if not (public and secret):
        return "Add both Moov test API keys in Railway to check the connection."
    credentials = b64encode(f"{public}:{secret}".encode()).decode("ascii")
    request = Request("https://api.moov.io/accounts", headers={
        "Authorization": f"Basic {credentials}",
        "X-Moov-Version": "v2026.07.00",
        "Accept": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=4) as response:
            if response.status == 200:
                return "Connected. Moov accepted the API keys."
    except HTTPError as exc:
        status = exc.code
        exc.close()
        if status in {401, 403}:
            return "Moov rejected the API keys. Check the test key pair in Railway and redeploy."
    except (URLError, TimeoutError):
        pass
    return "Could not check Moov. Redeploy to try again."
