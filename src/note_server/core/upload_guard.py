"""파일 업로드 방어. 올린 파일이 다른 형식인 척하거나(이름만 .png), 그림 속에 HTML·스크립트를 섞거나,
아주 큰 요청으로 디스크를 채우는 데 쓰이지 않게 한다.

- 요청 크기는 본문을 읽기 전에 Content-Length로 먼저 자른다(길이를 안 밝힌 업로드는 받지 않는다).
- 그림은 확장자가 아니라 파일 앞부분 표지와 구조로 형식을 정하고, 가로·세로 크기를 확인한다.
- SVG처럼 스크립트를 품을 수 있는 형식은 그림으로 받지 않는다.
"""

from __future__ import annotations

import re
import struct

# 그림 속에 끼워 두면 브라우저나 다른 프로그램이 문서로 읽을 수 있는 표지
_MARKUP = re.compile(rb"<\s*(?:script|html|body|svg|iframe|object|embed|\?php|!doctype)|javascript:", re.I)

EXT_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
            "bmp": "image/bmp", "avif": "image/avif"}


def request_too_big(headers, limit: int) -> bool:
    """본문을 읽기 전에 판단. 길이를 밝히지 않았거나(청크 전송) 한도를 넘으면 True."""
    try:
        n = int(headers.get("content-length", ""))
    except ValueError:
        return True
    return n < 0 or n > limit


def has_markup(data: bytes) -> bool:
    return bool(_MARKUP.search(data))


def _png(d: bytes) -> tuple[int, int] | None:
    if d[:8] != b"\x89PNG\r\n\x1a\n" or d[12:16] != b"IHDR" or len(d) < 33 or b"IEND" not in d[-16:]:
        return None
    return struct.unpack(">II", d[16:24])


def _jpeg(d: bytes) -> tuple[int, int] | None:
    if d[:3] != b"\xff\xd8\xff" or b"\xff\xd9" not in d[-32:]:
        return None
    i = 2
    while i + 9 < len(d):
        if d[i] != 0xFF:
            return None
        m = d[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        seg = struct.unpack(">H", d[i + 2:i + 4])[0]
        if seg < 2:
            return None
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h, w = struct.unpack(">HH", d[i + 5:i + 9])
            return w, h
        i += 2 + seg
    return None


def _webp(d: bytes) -> tuple[int, int] | None:
    if len(d) < 30 or d[:4] != b"RIFF" or d[8:12] != b"WEBP":
        return None
    if struct.unpack("<I", d[4:8])[0] + 8 != len(d):
        return None
    kind = d[12:16]
    if kind == b"VP8 " and d[23:26] == b"\x9d\x01\x2a":
        w, h = struct.unpack("<HH", d[26:30])
        return w & 0x3FFF, h & 0x3FFF
    if kind == b"VP8L" and d[20] == 0x2F:
        b = int.from_bytes(d[21:25], "little")
        return (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
    if kind == b"VP8X":
        return int.from_bytes(d[24:27], "little") + 1, int.from_bytes(d[27:30], "little") + 1
    return None


def _gif(d: bytes) -> tuple[int, int] | None:
    if d[:6] not in (b"GIF87a", b"GIF89a") or len(d) < 10:
        return None
    return struct.unpack("<HH", d[6:10])


def _bmp(d: bytes) -> tuple[int, int] | None:
    if d[:2] != b"BM" or len(d) < 26:
        return None
    w, h = struct.unpack("<ii", d[18:26])
    return abs(w), abs(h)


def _avif(d: bytes) -> tuple[int, int] | None:
    if d[4:8] != b"ftyp" or d[8:12] not in (b"avif", b"avis"):
        return None
    i = d.find(b"ispe")
    if i < 0 or len(d) < i + 16:
        return None
    return struct.unpack(">II", d[i + 8:i + 16])


_SNIFF = {"image/png": _png, "image/jpeg": _jpeg, "image/webp": _webp, "image/gif": _gif, "image/bmp": _bmp,
          "image/avif": _avif}


def sniff_image(data: bytes, allow: tuple[str, ...] = tuple(_SNIFF), max_side: int = 8192) -> str | None:
    """진짜 그림이면 그 MIME 형식, 아니면 None. 구조가 깨졌거나, 너무 크거나(그림 폭탄),
    HTML·스크립트 표지가 섞인 파일(다형 파일)은 받지 않는다."""
    for mime in allow:
        size = _SNIFF[mime](data)
        if size is None:
            continue
        w, h = size
        if not (0 < w <= max_side and 0 < h <= max_side) or has_markup(data):
            return None
        return mime
    return None


def magic_mime(head: bytes) -> str | None:
    """앞부분 표지만 보고 정한 그림 형식(볼트에 이미 있는 그림을 보여 줄 때). 모르면 None."""
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:2] == b"BM":
        return "image/bmp"
    if head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis"):
        return "image/avif"
    return None
