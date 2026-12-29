"""A name server for the test containers that knows only httpbin.org. Usage: names.py ADDRESS"""
import contextlib
import socket
import struct
import sys

KNOWN = {"httpbin.org", "www.httpbin.org", "www.google.co.uk"}  # One test asks httpbin to redirect to the last one.
ADDRESS = sys.argv[1]


def answer(query: bytes) -> bytes:
    position, labels = 12, []
    while size := query[position]:
        labels.append(query[position + 1:position + 1 + size].decode().lower())
        position += size + 1
    end = position + 5
    kind = struct.unpack(">H", query[position + 1:position + 3])[0]
    known = ".".join(labels) in KNOWN
    record = b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_aton(ADDRESS) if known and kind == 1 else b""
    header = query[:2] + struct.pack(">HHHHH", 0x8180 if known else 0x8183, 1, 1 if record else 0, 0, 0)
    return header + query[12:end] + record


with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
    server.bind((ADDRESS, 53))
    while True:
        query, client = server.recvfrom(512)
        with contextlib.suppress(IndexError, UnicodeDecodeError, struct.error):  # Not a name query.
            server.sendto(answer(query), client)
