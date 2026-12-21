"""2단계 인증 도구: TOTP(RFC 6238, 인증 앱 6자리)와 복구 코드.

- 비밀 키는 20바이트 무작위, base32로 인증 앱(구글 OTP·Authy·1Password 등)에 넣는다.
- 30초 단위, 앞뒤 한 칸(±30초)까지 받는다. 한 번 쓴 칸과 그 이전 칸은 다시 받지 않는다(재사용 방지).
- 복구 코드는 휴대폰을 잃었을 때 한 번씩 쓰는 코드. sha256 해시로만 저장한다.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import struct
import time
from urllib.parse import quote

STEP = 30
DIGITS = 6
RECOVERY_COUNT = 10
ISSUER = "NeuroNote"
_ALPHA = "abcdefghjkmnpqrstuvwxyz23456789"  # 헷갈리는 글자(i l o 0 1) 뺌


def new_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode().rstrip("=")


def _key(secret: str) -> bytes:
    s = secret.strip().replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def code_at(secret: str, step: int) -> str:
    mac = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    n = struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF
    return str(n % 10**DIGITS).zfill(DIGITS)


def match_step(secret: str, code: str, last_step: int = 0, now: float | None = None) -> int | None:
    """맞으면 그 시간 칸 번호, 아니면 None. last_step 이하 칸(이미 쓴 코드)은 받지 않는다."""
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(r"\d{6}", code):
        return None
    cur = int((time.time() if now is None else now) // STEP)
    for step in (cur - 1, cur, cur + 1):
        if step > last_step and hmac.compare_digest(code_at(secret, step), code):
            return step
    return None


def otpauth_uri(secret: str, username: str) -> str:
    label = quote(f"{ISSUER}:{username}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(ISSUER)}&algorithm=SHA1&digits={DIGITS}&period={STEP}"


def group(secret: str) -> str:
    """손으로 칠 때 보기 좋게 4글자씩 띄운다."""
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


def new_recovery_codes() -> list[str]:
    return ["".join(secrets.choice(_ALPHA) for _ in range(5)) + "-" + "".join(secrets.choice(_ALPHA) for _ in range(5))
            for _ in range(RECOVERY_COUNT)]


def norm_recovery(code: str) -> str:
    return re.sub(r"[\s-]", "", (code or "").lower())


def hash_recovery(code: str) -> str:
    return hashlib.sha256(("recovery:" + norm_recovery(code)).encode()).hexdigest()


def qr_svg(text: str) -> str:
    """QR 코드 SVG(화면에 바로 넣는 조각)."""
    import segno

    return segno.make(text, error="m").svg_inline(border=4, dark="#000", light="#fff", omitsize=True)
