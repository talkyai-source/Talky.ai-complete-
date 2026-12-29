"""The two-step sign-in QR picture is drawn without an image package."""
import base64
import struct
import sys
import zlib
from pathlib import Path

import pytest
import qrcode

from app.core.security.totp import generate_qr_code_data_uri

URI = "otpauth://totp/Talk-Lee:sam%40example.com?secret=JBSWY3DPEHPK3PXP&issuer=Talk-Lee"
BACKEND = Path(__file__).resolve().parents[2]


def _pixels(png: bytes) -> list[bytes]:
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    at, parts = 8, {}
    while at < len(png):
        size, kind = struct.unpack(">I4s", png[at:at + 8])
        body = png[at + 8:at + 8 + size]
        assert struct.unpack(">I", png[at + 8 + size:at + 12 + size])[0] == zlib.crc32(kind + body)
        parts[kind], at = body, at + 12 + size
    assert list(parts) == [b"IHDR", b"IDAT", b"IEND"]
    width, height, *settings = struct.unpack(">IIBBBBB", parts[b"IHDR"])
    assert width == height and settings == [8, 0, 0, 0, 0]
    raw = zlib.decompress(parts[b"IDAT"])
    assert len(raw) == height * (width + 1)
    rows = [raw[row * (width + 1):(row + 1) * (width + 1)] for row in range(height)]
    assert all(row[0] == 0 for row in rows)
    return [row[1:] for row in rows]


@pytest.mark.parametrize("uri", [URI, URI + "&algorithm=SHA1&digits=6&period=30" + "x" * 200])
def test_the_picture_shows_the_code_with_a_white_edge(monkeypatch, uri):
    for name in [name for name in sys.modules if name.split(".")[0] == "PIL"] + ["PIL", "PIL.Image"]:
        monkeypatch.setitem(sys.modules, name, None)
    kind, data = generate_qr_code_data_uri(uri).split(",", 1)
    assert kind == "data:image/png;base64"
    rows = _pixels(base64.b64decode(data, validate=True))
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, box_size=10, border=4)
    code.add_data(uri)
    code.make(fit=True)
    matrix = code.get_matrix()
    assert len(rows) == len(matrix) * 10
    for y, row in enumerate(rows):
        assert row == b"".join((b"\x00" if dark else b"\xff") * 10 for dark in matrix[y // 10])
    assert set(b"".join(rows[:40])) == {255}


@pytest.mark.parametrize("name", ["requirements.txt", "requirements.in", "requirements.lock"])
def test_the_image_package_is_not_installed(name):
    lines = (BACKEND / name).read_text(encoding="utf-8").splitlines()
    assert not [line for line in lines if line.strip().lower().startswith("pillow")]
