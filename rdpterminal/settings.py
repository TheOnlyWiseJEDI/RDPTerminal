"""Validation and defaults shared by settings and application startup."""

import ipaddress
import re
from urllib.parse import urlsplit

PING_INTERVAL = 30
NETALERTX_INTERVAL = 60
MAX_INTERVAL = 3600
DEFAULT_LISTENER = ("0.0.0.0", 3320)


def listener_address(host, port):
    """Validate the IPv4 listener syntax without resolving or binding it."""
    message = "Enter an IPv4 bind address or hostname and a TCP port between 1 and 65535."
    if not isinstance(host, str) or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError(message)
    host = host.strip()
    if re.fullmatch(r"[0-9.]+", host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            raise ValueError(message) from None
    elif (len(host) > 254 or not all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in host.removesuffix(".").split("."))
          or re.fullmatch(r"(?:[0-9]+|0[xX][0-9a-fA-F]+)", host.removesuffix(".").split(".")[-1])):
        raise ValueError(message)
    return host.lower(), port


def api_url(value):
    from .storage import website_url

    if value == "":
        return value
    try:
        url = website_url({"url": value})
        if any(char in url for char in "?#") or not url.isascii():
            raise ValueError
    except ValueError:
        raise ValueError("Enter an HTTP or HTTPS API base URL without credentials, a query or a fragment.") from None
    return url.rstrip("/")


def api_origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def api_credentials(data, saved_url, saved_token):
    url = api_url(data.get("netalertx_url", saved_url))
    token = data.get("netalertx_token", "")
    clear = data.get("clear_netalertx_token", False)
    if (not isinstance(token, str) or len(token) > 2048
            or (token and not re.fullmatch(r"[A-Za-z0-9_.~+/=-]+", token))):
        raise ValueError("Enter a valid NetAlertX bearer token without spaces.")
    if type(clear) is not bool or (clear and token):
        raise ValueError("Choose either a new NetAlertX token or removal of the stored token.")
    if clear:
        return url, ""
    if token and not url:
        raise ValueError("Enter the NetAlertX API base URL before setting a token.")
    if not token and saved_token and api_origin(url) != api_origin(saved_url):
        raise ValueError("Enter a token for the new API origin or clear the stored token.")
    return url, token or saved_token
