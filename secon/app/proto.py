"""Wire format between a camera emitter (UE side) and a detector replica (edge).

Frame  (emitter -> replica): FRAME_HDR + JPEG bytes
Result (replica -> emitter): RESULT_HDR + JSON bytes

All integers are big-endian. Times are CLOCK_REALTIME nanoseconds (UTC) of the
host that wrote them; the hosts are NTP-synchronised and the offset is logged
separately for each run.
"""
import struct

MAGIC_FRAME = b'SCF1'
MAGIC_RESULT = b'SCR1'
# magic, cam (16 bytes, NUL padded), seq, frame index in the video, planned_ns, sent_ns, length
FRAME_HDR = struct.Struct('>4s16sIIqqI')
# magic, cam, seq, recv_ns, done_ns, length of JSON payload
RESULT_HDR = struct.Struct('>4s16sIqqI')
MAX_FRAME = 4 * 1024 * 1024


def cam_bytes(cam: str) -> bytes:
    b = cam.encode()[:16]
    return b + b'\0' * (16 - len(b))


def cam_str(b: bytes) -> str:
    return b.rstrip(b'\0').decode()


def recv_exact(sock, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError('peer closed')
        buf += chunk
    return bytes(buf)
