"""올린 파일을 글로 읽기. 휴대폰 앱이 내보낸 글(UTF-16)도 읽고, 녹음·사진 같은 이진 파일은 None."""

from __future__ import annotations

import codecs
import re

# 녹음 파일(휴대폰 통화·음성 녹음 앱이 만드는 형식)
AUDIO_EXT = {".m4a", ".mp3", ".wav", ".aac", ".amr", ".3ga", ".ogg", ".oga", ".opus", ".flac"}
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f\x7f-\x9f\ufffe\uffff]")


def read_text(data: bytes) -> str | None:
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encs: tuple[str, ...] = ("utf-16",)
    elif data.startswith(codecs.BOM_UTF8):
        encs = ("utf-8-sig",)
    elif b"\x00" in data[:4096]:
        # 표지(BOM) 없는 UTF-16은 줄바꿈·빈칸·숫자의 0 바이트가 한쪽 자리에만 몰린다
        head = data[:4096]
        even, odd = head[::2].count(0), head[1::2].count(0)
        if len(data) % 2 or (even and odd):
            return None
        encs = ("utf-16-le",) if odd else ("utf-16-be",)
    else:
        encs = ("utf-8", "cp949")
    for enc in encs:
        try:
            text = data.decode(enc)
        except UnicodeDecodeError:
            continue
        if enc.startswith("utf-16") and _CONTROL.search(text):  # 우연히 풀린 이진 파일
            return None
        return text
    return None
