"""URL validation and normalization for article identity."""

import ipaddress
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_URL_LENGTH = 2048
# Only parameters that are known to track visits are removed. Other query
# parameters can identify content and are preserved in their original order.
TRACKING_PARAMETERS = frozenset({
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "cmp", "__twitter_impression",
})
TRACKING_PREFIXES = ("utm_",)


class InvalidUrl(ValueError):
    """A URL that the application will not store or request."""


def normalize_url(url: str, allowed_hosts: frozenset[str] | set[str]) -> str:
    """Return the normalized form used for article identity, or raise InvalidUrl."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        raise InvalidUrl("Enter a complete web address.")
    if url != url.strip() or any(ord(character) < 33 or ord(character) == 127 for character in url):
        raise InvalidUrl("The address contains spaces or control characters.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as error:
        raise InvalidUrl("The address could not be read.") from error
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise InvalidUrl("Only web addresses that start with http or https are supported.")
    if parts.username is not None or parts.password is not None:
        raise InvalidUrl("Addresses that contain sign-in details are not accepted.")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise InvalidUrl("The address has no website name.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise InvalidUrl("Addresses that use a numeric IP address are not accepted.")
    if port is not None and port != {"http": 80, "https": 443}[scheme]:
        raise InvalidUrl("Addresses with a custom port are not accepted.")
    if host not in allowed_hosts:
        raise InvalidUrl("The address is not on a website for the selected source.")

    path = parts.path or "/"
    query = urlencode(
        [
            (name, value)
            for name, value in parse_qsl(parts.query, keep_blank_values=True)
            if name.lower() not in TRACKING_PARAMETERS
            and not name.lower().startswith(TRACKING_PREFIXES)
        ],
        doseq=True,
    )
    # Scheme and a leading "www." are treated as the same article location.
    # Path case and trailing slashes are kept because publishers may treat
    # them as distinct; equivalence there needs redirect or canonical evidence.
    return urlunsplit(("https", host.removeprefix("www."), path, query, ""))
