"""Small subprocess entry point so libc DNS and network I/O have a hard deadline."""

import http.client
import json
import socket
import ssl
import sys
from urllib.parse import urlsplit

MAX_INVENTORY_BYTES = 8 * 1024 * 1024
IO_ERRORS = {
    2: "The host could not be resolved.",
    3: "The NetAlertX TLS connection could not be verified.",
    4: "The NetAlertX request timed out.",
    5: "NetAlertX returned an invalid or incomplete HTTP response.",
    6: "Could not reach the NetAlertX API listener.",
    7: "NetAlertX rejected the bearer token.",
    8: "NetAlertX returned a redirect. Use the API listener's direct URL.",
    9: "NetAlertX returned an unexpected HTTP status.",
    10: "The NetAlertX inventory exceeds 8 MiB.",
    11: "NetAlertX did not find the devices endpoint. Check the API listener and base path.",
    12: "The NetAlertX API listener reported a server error.",
}


class InventoryResponseError(Exception):
    pass


def resolve(host):
    if not host or host.startswith("-"):
        return []
    return list(dict.fromkeys(
        address[0] + (f"%{address[3]}" if family == socket.AF_INET6 and address[3] else "")
        for family, _, _, _, address in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    ))


def fetch(url, token):
    parts = urlsplit(url)
    connection_type = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    with_connection = connection_type(parts.hostname, parts.port, timeout=2)
    try:
        # A direct connection with normal certificate verification. No proxy or redirect handling.
        with_connection.request("GET", parts.path.rstrip("/") + "/devices", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json",
        })
        response = with_connection.getresponse()
        if response.status in (401, 403):
            raise InventoryResponseError(7)
        if 300 <= response.status < 400:
            raise InventoryResponseError(8)
        if response.status == 404:
            raise InventoryResponseError(11)
        if response.status >= 500:
            raise InventoryResponseError(12)
        if response.status != 200:
            raise InventoryResponseError(9)
        if response.length is not None and response.length > MAX_INVENTORY_BYTES:
            raise InventoryResponseError(10)
        body = response.read(MAX_INVENTORY_BYTES + 1)
        if len(body) > MAX_INVENTORY_BYTES:
            raise InventoryResponseError(10)
        if response.length:
            raise http.client.IncompleteRead(body)
        return body
    finally:
        with_connection.close()


def main():
    action = sys.argv[1]
    try:
        if action == "resolve":
            print(json.dumps(resolve(sys.argv[2])))
        else:
            sys.stdout.buffer.write(fetch(sys.argv[2], sys.stdin.read()))
    except socket.gaierror:
        sys.exit(2)
    except ssl.SSLError:
        sys.exit(3)
    except TimeoutError:
        sys.exit(4)
    except http.client.HTTPException:
        sys.exit(5)
    except OSError:
        sys.exit(6)
    except InventoryResponseError as error:
        sys.exit(error.args[0])


if __name__ == "__main__":
    main()
