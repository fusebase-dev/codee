"""Sign users in to Codee UI with Microsoft Entra ID."""
import base64
import hashlib
import json
import re
import time
from urllib.parse import urlencode

import requests

from codee_plugin_abstract.plugin import (
    AbstractCodeePlugin, PluginField, SignInError, SignInSetupError)

AUTHORITY = "https://login.microsoftonline.com"
_GUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)

OTHER_ORGANIZATION = ("This account is from a different organization. Use your "
                      "work account of this organization.")
GUEST = ("Guest accounts cannot open this Codee. Use your work account of this "
         "organization.")
NO_EMAIL = ("Your Microsoft account has no email address. Ask your Microsoft "
            "admin.")
UNREACHABLE = "Codee cannot reach Microsoft. Try again in some minutes."
# What an admin of this Codee can correct.
_SETUP = {
    "AADSTS7000215": "Microsoft did not accept the client secret of Codee. Copy "
                     "its Value, not the Secret ID.",
    "AADSTS7000222": "The client secret of Codee has expired. Make a new one in "
                     "Microsoft Entra and save it in the plugin settings.",
}
# What the user can do. Every other answer is shown as Microsoft wrote it.
_REFUSED = {
    "AADSTS65004": "Codee needs your name and email to sign you in. Sign in "
                   "again and select Accept.",
    "AADSTS90094": "Your organization must approve this app first. Ask your "
                   "Microsoft admin.",
}

DESCRIPTION = """\
Off until you turn it on. Then only people of your Microsoft organization can
open this Codee.

1. Open the [Microsoft Entra admin center](https://entra.microsoft.com) and go
   to **App registrations** → **New registration**.
2. **Supported account types:** *Accounts in this organizational directory only
   (Single tenant)*.
3. **Redirect URI:** platform **Web**, value `{REDIRECT_URI}`
4. From the app's **Overview**, copy the tenant ID and the client ID into the
   fields below.
5. **Certificates & secrets** → **New client secret**. Copy its **Value**.
6. Turn the plugin on. Codee sends you to Microsoft one time and turns on only
   if you can sign in. Guest accounts cannot sign in.

**HTTPS is necessary.** Microsoft accepts an address without HTTPS only for
`localhost`. Put Caddy or another HTTPS server in front of Codee and set
`CODEE_ADMIN_BASE_URL`.

**Locked out?** On the Codee host run `uv run codee-agent sign-in-link` in the
project folder and open the link that it prints.
"""


class MicrosoftPlugin(AbstractCodeePlugin):
    NAME = "microsoft"
    DISPLAY_NAME = "Microsoft sign-in"
    ENABLED_BY_DEFAULT = False
    SIGNS_IN_USERS = True
    DESCRIPTION = DESCRIPTION
    SETTINGS_FIELDS = [
        PluginField("tenant_id", "Directory (tenant) ID"),
        PluginField("client_id", "Application (client) ID"),
        PluginField("client_secret", "Client secret", secret=True,
                    hint="The Value, not the Secret ID."),
    ]

    def sign_in_url(self, settings: dict[str, str], redirect_uri: str,
                    state: str, code_verifier: str) -> str:
        tenant, client, _ = _values(settings)
        digest = hashlib.sha256(code_verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        return f"{AUTHORITY}/{tenant}/oauth2/v2.0/authorize?" + urlencode({
            "client_id": client, "response_type": "code",
            "redirect_uri": redirect_uri, "response_mode": "query",
            "scope": "openid profile email", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256"})

    def complete_sign_in(self, settings: dict[str, str], redirect_uri: str,
                         code: str, code_verifier: str) -> str:
        tenant, client, secret = _values(settings)
        try:
            body = requests.post(
                f"{AUTHORITY}/{tenant}/oauth2/v2.0/token", timeout=30, data={
                    "grant_type": "authorization_code", "code": code,
                    "redirect_uri": redirect_uri, "code_verifier": code_verifier,
                    "client_id": client, "client_secret": secret}).json()
        except requests.RequestException:  # no answer, or one that is not JSON
            raise SignInError(UNREACHABLE) from None
        if "id_token" not in body:
            answer = body.get("error_description") or UNREACHABLE
            if _code(answer) in _SETUP:
                raise SignInSetupError(_SETUP[_code(answer)])
            raise SignInError(self.refusal(answer))
        return _member_email(_claims(body["id_token"]), tenant, client)

    def refusal(self, answer: str) -> str:
        # Microsoft adds "Trace ID: ..." on the same line or on the next one.
        text = answer.partition(" Trace ID:")[0]
        return _REFUSED.get(_code(answer)) or super().refusal(text)


def _values(settings: dict[str, str]) -> tuple[str, str, str]:
    """Tenant ID, client ID and client secret. Raises SignInError."""
    tenant, client, secret = [
        settings.get(key, "").strip()
        for key in ("tenant_id", "client_id", "client_secret")]
    if not (tenant and client and secret):
        raise SignInError("Fill in the tenant ID, client ID and client secret "
                          "first.")
    if not _GUID.fullmatch(tenant):
        raise SignInError("The tenant ID is not correct. Copy Directory (tenant) "
                          "ID from the app's Overview.")
    if not _GUID.fullmatch(client):
        raise SignInError("The client ID is not correct. Copy Application "
                          "(client) ID from the app's Overview.")
    return tenant.lower(), client.lower(), secret


def _code(answer: str) -> str:
    """``AADSTS65004`` of "AADSTS65004: User declined to consent"."""
    return answer.partition(":")[0]


def _claims(id_token: str) -> dict:
    # No check of the signature: the token comes directly from Microsoft over
    # HTTPS (OpenID Connect Core 3.1.3.7).
    payload = id_token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=="))


def _member_email(claims: dict, tenant: str, client: str) -> str:
    """The email of a member of ``tenant``. Raises SignInError for all others."""
    # Not AUTHORITY: this is the name of the issuer, not an address that we open.
    issuer = f"https://login.microsoftonline.com/{tenant}/v2.0"
    if (claims.get("aud") != client or claims.get("iss") != issuer
            or claims.get("tid") != tenant
            or claims.get("exp", 0) <= time.time()):
        raise SignInError(OTHER_ORGANIZATION)
    # idp: who authenticated the user. A member has no idp, or our own tenant,
    # also as https://sts.windows.net/<tenant>/. So do not compare it with iss.
    # acct: only there if the admin adds this optional claim. 1 is a guest.
    own_idp = "idp" not in claims or tenant in str(claims["idp"]).lower()
    if not own_idp or str(claims.get("acct")) == "1":
        raise SignInError(GUEST)
    email = claims.get("email") or claims.get("preferred_username")
    if not email:
        raise SignInError(NO_EMAIL)
    return email.lower()
