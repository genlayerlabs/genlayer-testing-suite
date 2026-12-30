"""Keep arbitrary websites from driving glsim through the developer's browser.

glsim runs contract source in its own process, so any page able to POST to it could run code as the developer. CORS
alone does not stop that: it hides the response, but a cross-site form submit still reaches the server
"""

import re
from collections.abc import Collection

from fastapi import Request

# Pages served from this machine, and extensions such as wallets, whose origin a website cannot forge
TRUSTED_ORIGIN_REGEX = (
    r"https?://(localhost|([a-z0-9-]+\.)+localhost|127(\.\d{1,3}){3}|\[::1\])(:\d+)?"
    r"|(chrome|moz|safari-web)-extension://[A-Za-z0-9-]+"
)
_TRUSTED_ORIGIN = re.compile(TRUSTED_ORIGIN_REGEX)


def rejection_reason(
    request: Request, allowed_origins: Collection[str] = ()
) -> tuple[int, str] | None:
    """Return the HTTP status and message to reject ``request`` with, or None to serve it.

    Browsers send ``Origin`` on every cross-origin POST and on same-origin ones too, which also covers DNS rebinding.
    A request without it comes from a non-browser client, or from a browser that omits it on form submits: a form
    cannot send JSON, so the content type stops those
    """
    origin = request.headers.get("origin")
    if (
        origin is not None
        and origin not in allowed_origins
        and not _TRUSTED_ORIGIN.fullmatch(origin)
    ):
        return 403, f"Origin not allowed: {origin}. Start glsim with --allow-origin"

    content_type = request.headers.get("content-type", "")
    if content_type.partition(";")[0].strip().lower() != "application/json":
        return 415, "Content-Type must be application/json"

    return None
