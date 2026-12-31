"""Small, length-bounded frames. No deserialization or log of frame contents."""
import select
import struct

HEADER = struct.Struct("!cI")
HELLO = b"BDCLAUDE1"
TUNNEL = b"BDTLS1"
TARGETS = (b"api.anthropic.com", b"platform.claude.com")
LIMIT = 65536


def take(sock, n):
    data = bytearray()
    while len(data) < n:
        part = sock.recv(min(n - len(data), LIMIT))
        if not part:
            raise ConnectionError("Session disconnected")
        data.extend(part)
    return data


def send(sock, tag, data=b""):
    if len(data) > LIMIT:
        raise ValueError("Frame exceeds limit")
    sock.sendall(HEADER.pack(tag, len(data)))
    if data:
        sock.sendall(data)


def receive(sock, allowed):
    tag, n = HEADER.unpack(take(sock, HEADER.size))
    if tag not in allowed or n > LIMIT:
        raise ConnectionError("Invalid session frame")
    return tag, take(sock, n)


def relay(left, right):
    left.settimeout(30)
    right.settimeout(30)
    while True:
        ready, _, _ = select.select([left, right], [], [], 180)
        if not ready:
            return
        for src in ready:
            block = src.recv(LIMIT)
            if not block:
                return
            (left if src is right else right).sendall(block)
