"""로컬 AI 보강 검사. 규칙 마스킹을 거친 텍스트를 로컬 모델(Ollama 호환 API)에 보내
규칙이 놓친 비밀번호·인프라 정보를 찾아 한 번 더 가린다.

- 원본이 아니라 이미 가린 텍스트만 보낸다. 모델은 집 안(NAS나 PC)에서 돈다.
- 모델이 찾은 값이 텍스트에 글자 그대로 있을 때만 가린다(모델이 지어낸 값은 버린다).
- 모델이 응답하지 않으면 CheckFailed를 낸다. 이관은 이때 볼트에 넣지 않고 보류한다.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .mask import LABEL

KINDS = ("password", "ip", "host", "account", "path", "key", "other")
_LABEL = {**LABEL, "key": "KEY", "other": "SECRET"}
_PLACEHOLDER = re.compile(r"<[A-Z]+-\d+>")
_CHUNK = 3000

PROMPT = """너는 사내 기술 노트에서 외부로 나가면 안 되는 값을 찾는 검사기다.
아래 텍스트에서 다음에 해당하는 값을 글자 그대로 뽑아라.
- password: 비밀번호, 암호, 토큰, API 키, 시크릿 값
- ip: IP 주소
- host: 내부 서버 호스트명, 도메인, DB 이름(SID 포함)
- account: 시스템 계정명, DB 사용자명
- path: 서버의 설치·데이터 경로
- key: 개인키, 인증서 내용
- other: 그 밖에 접속에 쓰이는 값(포트와 함께 쓴 접속 주소 등)
<IP-1> 같은 꺾쇠 자리표시자는 이미 가린 값이니 뽑지 마라.
일반 단어, 제품 이름(Oracle, Tomcat 등), 명령어, 설명 문장은 뽑지 마라.
없으면 빈 목록을 돌려라.

텍스트:
"""

SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"value": {"type": "string"}, "kind": {"type": "string", "enum": list(KINDS)}},
        "required": ["value", "kind"]}}},
    "required": ["items"],
}


class CheckFailed(Exception):
    pass


@dataclass
class CheckResult:
    text: str
    found: list[tuple[str, str]] = field(default_factory=list)  # (종류, 값) 비밀번호 제외
    passwords: list[int] = field(default_factory=list)  # 비밀번호가 나온 줄 번호
    count: int = 0


def _chunks(text: str) -> list[str]:
    out, cur = [], ""
    for line in text.splitlines(keepends=True):
        if cur and len(cur) + len(line) > _CHUNK:
            out.append(cur)
            cur = ""
        cur += line
    if cur:
        out.append(cur)
    return out


class LocalChecker:
    def __init__(self, url: str, model: str, timeout: float = 120.0, opener=None):
        self.url = url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._open = opener or urllib.request.urlopen

    def _ask(self, chunk: str) -> list[tuple[str, str]]:
        body = json.dumps({
            "model": self.model, "stream": False, "think": False, "format": SCHEMA,
            "options": {"temperature": 0},
            "messages": [{"role": "user", "content": PROMPT + chunk}],
        }).encode()
        req = urllib.request.Request(self.url + "/api/chat", data=body, headers={"Content-Type": "application/json"})
        try:
            with self._open(req, timeout=self.timeout) as r:
                data = json.loads(r.read().decode())
            items = json.loads(data["message"]["content"]).get("items", [])
        except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError) as e:
            raise CheckFailed(f"로컬 AI 응답 없음: {e}") from e
        out = []
        for it in items if isinstance(items, list) else []:
            if isinstance(it, dict) and isinstance(it.get("value"), str) and it.get("kind") in KINDS:
                out.append((it["kind"], it["value"].strip()))
        return out

    def ping(self) -> bool:
        try:
            with self._open(urllib.request.Request(self.url + "/api/tags"), timeout=5) as r:
                return r.status == 200
        except (urllib.error.URLError, TimeoutError, OSError):
            return False

    def check(self, text: str, allow: set[str] | frozenset[str] = frozenset()) -> CheckResult:
        found: dict[str, str] = {}
        for chunk in _chunks(text):
            for kind, value in self._ask(chunk):
                if (len(value) < 4 or value in allow or _PLACEHOLDER.search(value)
                        or value not in text or "\n" in value and kind != "key"):
                    continue
                found.setdefault(value, kind)
        return apply(text, found)


def apply(text: str, found: dict[str, str]) -> CheckResult:
    """찾은 값을 긴 것부터 자리표시자로 바꾼다. 이미 쓰인 번호 다음부터 매긴다."""
    res = CheckResult(text)
    used: dict[str, int] = {}
    for m in re.finditer(r"<([A-Z]+)-(\d+)>", text):
        used[m.group(1)] = max(used.get(m.group(1), 0), int(m.group(2)))
    for value in sorted(found, key=len, reverse=True):
        kind = found[value]
        if value not in res.text:
            continue
        label = _LABEL[kind]
        used[label] = used.get(label, 0) + 1
        ph = f"<{label}-{used[label]}>"
        if kind == "password":
            pos = res.text.find(value)
            res.passwords.append(res.text.count("\n", 0, pos) + 1)
        elif kind in ("ip", "host", "account", "path"):
            res.found.append((kind, value))
        res.count += res.text.count(value)
        res.text = res.text.replace(value, ph)
    return res
