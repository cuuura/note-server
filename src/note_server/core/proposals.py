"""검증된(verified) 노트의 수정 제안.

에이전트는 검증된 노트를 직접 고치지 못한다. 대신 바꾼 뒤의 노트 전체를 제안으로 남기고,
사람이 승인 화면에서 비교해 보고 반영하거나 반려한다.
제안은 볼트의 .note-server/proposals/<id>.json 에 둔다(git·WebDAV·색인 밖).
반려된 제안은 남겨 두어 에이전트가 read_note에서 이유를 본다. 같은 에이전트가 같은 노트에 다시 제안하면 지운다.
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

PROPOSAL_DIR = ".note-server/proposals"
STATES = ("pending", "rejected", "stale")


@dataclass
class Proposal:
    id: str
    path: str
    author: str
    reason: str
    base_version: str
    text: str
    created: str
    state: str = "pending"
    decided_by: str = ""
    decided: str = ""
    comment: str = ""
    via: str = ""  # 제안한 AI 앱 이름(사람 계정으로 연결한 경우)
    inbox: list[str] = field(default_factory=list)  # 이 제안에 내용을 옮긴 수집함 노트 이름. 승인하면 정리됨이 된다
    base_text: str = ""  # 제안할 때의 노트 원문. 그 뒤 노트가 바뀌면 이것을 기준으로 바뀐 점만 다시 얹는다

    @classmethod
    def new(cls, **kw) -> Proposal:
        return cls(id=secrets.token_hex(8), **kw)

    @property
    def title(self) -> str:
        return self.path.rsplit("/", 1)[-1].removesuffix(".md")

    def summary(self) -> dict:
        out = {"id": self.id, "state": self.state, "author": self.author, "via": self.via, "created": self.created,
               "reason": self.reason}
        if self.state != "pending":
            out.update({"decided_by": self.decided_by, "decided": self.decided, "comment": self.comment})
        return out


class ProposalStore:
    def __init__(self, folder: Path):
        self.folder = folder

    def _file(self, pid: str) -> Path:
        if not pid or not all(c in "0123456789abcdef" for c in pid):
            raise ValueError("bad id")
        return self.folder / f"{pid}.json"

    def get(self, pid: str) -> Proposal | None:
        try:
            data = json.loads(self._file(pid).read_text(encoding="utf-8"))
            known = Proposal.__dataclass_fields__
            return Proposal(**{k: v for k, v in data.items() if k in known})
        except (ValueError, OSError, TypeError):
            return None

    def all(self) -> list[Proposal]:
        if not self.folder.is_dir():
            return []
        out = []
        for f in self.folder.glob("*.json"):
            p = self.get(f.stem)
            if p is not None:
                out.append(p)
        return sorted(out, key=lambda p: p.created, reverse=True)

    def for_note(self, rel: str) -> list[Proposal]:
        return [p for p in self.all() if p.path == rel]

    def save(self, p: Proposal) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.folder, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(asdict(p), fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self._file(p.id))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def add(self, p: Proposal) -> Proposal:
        """같은 에이전트가 같은 노트에 남긴 이전 제안(대기·반려 모두)은 새 제안으로 바꾼다."""
        for old in self.for_note(p.path):
            if old.author == p.author:
                self.remove(old.id)
        self.save(p)
        return p

    def remove(self, pid: str) -> None:
        self._file(pid).unlink(missing_ok=True)
