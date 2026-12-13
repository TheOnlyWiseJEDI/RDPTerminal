"""Bounded Guacamole instruction framing and guacd 1.6 handshake."""

import codecs
from collections import deque
from select import select
import socket
from time import monotonic

MAX_INSTRUCTION = 2 * 1024 * 1024
VERSIONS = ("VERSION_1_0_0", "VERSION_1_1_0", "VERSION_1_3_0", "VERSION_1_5_0")
HANDSHAKE_TIMEOUT = 10
MIN_DESKTOP_SIZE = 200
MAX_DESKTOP_SIZE = 4096
DEFAULT_DPI = 96
MAX_DESKTOP_DPI = 768


class ProtocolError(Exception):
    pass


class HandshakeTimeout(ProtocolError):
    pass


class DaemonUnavailable(Exception):
    pass


def instruction(*elements):
    return (",".join(f"{len(element)}.{element}" for element in map(str, elements)) + ";").encode()


def desktop_update(opcode, args):
    return ((opcode == "img" and len(args) == 6 and args[2] == "0")
            or (opcode == "cfill" and len(args) == 6 and args[1] == "0")
            or (opcode in {"copy", "transfer"} and len(args) == 9 and args[6] == "0"))


def guacd_status(args):
    status = args[-1] if args else ""
    if len(status) <= 5 and status.isascii() and status.isdecimal():
        code = int(status)
        if code <= 65535:
            return code
    return None


def traffic_age(now, timestamp):
    return "-" if timestamp is None else f"{now - timestamp:.1f}"


def close_socket(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


class Parser:
    """Lengths count Unicode code points. Decode before consuming elements."""

    def __init__(self, limit=MAX_INSTRUCTION):
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.parts = []
        self.buffer = ""
        self.length = None
        self.total = 0
        self.limit = limit

    def feed(self, chunk):
        self.buffer += self.decoder.decode(chunk)
        position = 0
        result = []
        while position < len(self.buffer):
            if self.length is None:
                dot = self.buffer.find(".", position, position + 9)
                if dot < 0:
                    pending = self.buffer[position:]
                    if len(pending) > 7 or not pending.isascii() or not pending.isdecimal():
                        raise ProtocolError("Invalid instruction length.")
                    break
                prefix = self.buffer[position:dot]
                if not prefix.isascii() or not prefix.isdecimal():
                    raise ProtocolError("Invalid instruction length.")
                self.length = int(prefix)
                self.total += self.length + len(prefix) + 2
                if self.total > self.limit or len(self.parts) >= 256:
                    raise ProtocolError("Instruction exceeds limits.")
                position = dot + 1
            end = position + self.length
            if end >= len(self.buffer):
                break
            delimiter = self.buffer[end]
            if delimiter not in ",;":
                raise ProtocolError("Invalid instruction delimiter.")
            self.parts.append(self.buffer[position:end])
            self.length = None
            position = end + 1
            if delimiter == ";":
                result.append(tuple(self.parts))
                self.parts.clear()
                self.total = 0
        self.buffer = self.buffer[position:]
        return result

    def complete(self):
        return not (self.buffer or self.parts or self.length is not None or self.decoder.getstate()[0])


class GuacdStream:
    def __init__(self, address):
        try:
            self.socket = socket.create_connection(address, timeout=3)
        except OSError:
            raise DaemonUnavailable("guacd is unavailable. Check the configured host and port.") from None
        self.socket.settimeout(2)
        self.parser = Parser()
        self.pending = deque()
        self.last_received = None
        self.last_sent = None
        self.handshake_phase = "select"
        self.peer_status = None

    def receive(self):
        chunk = self.socket.recv(65536)
        if not chunk:
            raise EOFError
        self.last_received = monotonic()
        self.pending.extend(self.parser.feed(chunk))

    def send(self, *elements):
        self.socket.sendall(instruction(*elements))
        self.last_sent = monotonic()

    def expect(self, opcode, deadline):
        while not self.pending:
            remaining = deadline - monotonic()
            if remaining <= 0 or not select([self.socket], [], [], remaining)[0]:
                raise HandshakeTimeout("guacd handshake timed out.")
            self.receive()
        received, *values = self.pending.popleft()
        if received != opcode:
            if received == "error":
                self.peer_status = guacd_status(values)
            raise ProtocolError("guacd rejected the handshake.")
        return values

    def handshake(self, selection, dimensions, options):
        deadline = monotonic() + HANDSHAKE_TIMEOUT
        self.send("select", selection)
        self.handshake_phase = "args"
        version, *names = self.expect("args", deadline)
        if version not in VERSIONS:
            raise ProtocolError("Unsupported guacd protocol version.")
        self.handshake_phase = "connect"
        self.send("size", *dimensions)
        self.send("audio")
        self.send("video")
        self.send("image", "image/png", "image/jpeg", "image/webp")
        if VERSIONS.index(version) >= VERSIONS.index("VERSION_1_3_0"):
            self.send("timezone", "UTC")
        self.send("connect", version, *(options.get(name, "") for name in names))
        self.handshake_phase = "ready"
        ready = self.expect("ready", deadline)
        if len(ready) != 1 or not ready[0].startswith("$") or len(ready[0]) > 128:
            raise ProtocolError("Invalid guacd connection identifier.")
        self.handshake_phase = "complete"
        return ready[0]

    def close(self):
        close_socket(self.socket)
