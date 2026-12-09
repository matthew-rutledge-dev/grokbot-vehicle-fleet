"""Redact VINs, URLs and tokens from short reasons that are logged or shown."""

from __future__ import annotations

import re
from typing import Any

# Case-insensitive: a lower-case VIN is still a VIN.
_VIN_RE = re.compile(r"(?<![A-Z0-9])[A-HJ-NPR-Z0-9]{17}(?![A-Z0-9])", re.IGNORECASE)
# With a scheme, or scheme-less "host.tld/path" (a bare host with no path is kept).
_URL_RE = re.compile(
    r"(?:https?://|(?<![\w.@-])(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?/)[^\s\"']*",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"(bearer\s+)\S+", re.IGNORECASE)
# access_token=..., "refresh_token": "...", id_token: ... : the key names a token, so
# whatever follows is redacted.
_TOKEN_KV_RE = re.compile(
    r"((?:access|refresh|id|api)[_-]?token\"?\s*[=:]\s*\"?)[^\s\"',;&}]+",
    re.IGNORECASE,
)
# A bare "token=" or "token:" : only when the value looks like a token (long, or with
# digits or token punctuation), so "Invalid token: expired" stays readable.
_BARE_TOKEN_KV_RE = re.compile(
    r"(\btoken\"?\s*[=:]\s*\"?)([^\s\"',;&}]+)",
    re.IGNORECASE,
)
_TOKENISH_RE = re.compile(r"^(?=.{12,}$)[A-Za-z0-9._~+/=-]+$|\d")
# A JWT: three base64url parts, the first starting with eyJ.
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")
# Long enough for "FleetError: HTTP 400: " plus a 200-character excerpt of Tesla's body.
MAX_REASON = 260


def _redact_bare_token(match: re.Match[str]) -> str:
    value = match.group(2)
    # "token=..." is an assignment, so always a secret; "token: expired" is prose.
    if "=" in match.group(1) or _TOKENISH_RE.search(value):
        return f"{match.group(1)}<redacted>"
    return match.group(0)


def redact(text: Any) -> str:
    """Redact URLs, VINs and tokens and collapse whitespace, without cutting the text.

    Use this before any length cap: a cap applied first can split a VIN, URL or
    token so the patterns no longer match the pieces.
    """
    out = str(text)
    out = _URL_RE.sub("<url>", out)
    out = _TOKEN_RE.sub(r"\1<redacted>", out)
    out = _TOKEN_KV_RE.sub(r"\1<redacted>", out)
    out = _BARE_TOKEN_KV_RE.sub(_redact_bare_token, out)
    out = _JWT_RE.sub("<redacted>", out)
    out = _VIN_RE.sub("<vin>", out)
    out = " ".join(out.split())
    return out[:MAX_REASON]


def sanitise_reason(text: Any) -> str:
    """A short reason safe to log or show: no URLs, VINs or bearer tokens."""
    return redact(text)[:MAX_REASON]
