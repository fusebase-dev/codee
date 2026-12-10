"""Who uses the admin UI, and from which address its requests can come."""
import os
from collections.abc import Mapping
from urllib.parse import urlsplit

# Lower case: the headers of a Reflex event are a plain dict with such keys.
USER_HEADER = "x-forwarded-email"
# The user when there is no sign-in proxy.
LOCAL_USER = "local"


def signed_in_user(headers: Mapping[str, str]) -> str:
    """The email from the sign-in proxy, or "" when there is none."""
    return headers.get(USER_HEADER, "").strip().lower()


def public_base_url() -> str:
    """Public origin the admin UI is reached on, or "" when it is localhost.

    Set ``CODEE_ADMIN_BASE_URL`` when the UI sits behind a reverse proxy on a
    custom domain. Both the launcher and the OAuth redirect URI read it from
    here, so a single value covers the whole deployment.
    """
    return os.environ.get("CODEE_ADMIN_BASE_URL", "").strip().rstrip("/")


def origin_of(url: str) -> str:
    """Scheme and host of ``url``, as a browser sends them in ``Origin``."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.lower()}"


def is_own_origin(origin: str | None, host: str) -> bool:
    """Whether a request comes from a page of this admin UI.

    ``host`` is the ``Host`` header: a local Codee opens on localhost, on
    127.0.0.1 or on a network address. A proxy can change this header, so the
    public address is also accepted.
    """
    # Both schemes: behind a proxy with HTTPS, Codee itself gets HTTP.
    return origin in (f"http://{host}", f"https://{host}",
                      origin_of(public_base_url()))
