"""Whose grant it is: the signed-in address, from Google's userinfo endpoint.

`import auth`, never `from auth import ...`: auth imports this module too, and
the `from` form fails as a circular import.
"""

import json
import urllib.request

import auth

USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def account_email(access_token: str, *, timeout: float = 15.0) -> str:
    """The verified address the access token was granted by, stripped and
    lower-cased; "" when the answer carries no address or Google does not call
    it verified.

    Every failure to get an answer, a 401 or 403 included, raises
    `auth.RefreshRetryable`: the access token has just been minted, so a
    refusal here says nothing about the refresh token behind it.
    """
    request = urllib.request.Request(
        USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read())
        email = body.get("email")
        verified = body.get("email_verified")
    except Exception as exc:
        raise auth.RefreshRetryable(str(exc)) from exc
    if not isinstance(email, str) or verified is not True:
        return ""
    return email.strip().lower()
