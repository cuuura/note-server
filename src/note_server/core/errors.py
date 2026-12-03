"""에이전트가 고쳐서 다시 보낼 수 있도록 무엇이 왜 틀렸는지 담는 오류."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class NoteError(Exception):
    code: str
    message: str
    fix: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "error": self.code, "message": self.message}
        if self.fix:
            out["fix"] = self.fix
        if self.details:
            out["details"] = self.details
        return out


@dataclass
class Problems(Exception):
    """검사에서 나온 문제를 한 번에 모아 돌려준다. 에이전트가 한 번에 고치게 하기 위해서다."""

    items: list[NoteError]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "validation_failed",
            "message": f"{len(self.items)}개 문제로 저장하지 않았습니다.",
            "problems": [
                {k: v for k, v in e.to_dict().items() if k != "ok"} for e in self.items
            ],
        }
