"""관리 기록: 회원과 권한을 바꾼 일을 누가 언제 했는지. 관리 화면 /admin/log에서 1년 동안 볼 수 있다.

비밀번호, 초대 주소, 필터에 적은 값은 남기지 않는다. 콘솔(note-server user·space)에서 한 일은 '서버 콘솔'로 남는다.
"""

from __future__ import annotations

import time

from .accounts import Accounts, User

KEEP_DAYS = 365
CONSOLE, AUTO = "서버 콘솔", "자동"
KINDS = {"join": "들어오기·나가기", "perm": "권한·계정", "login": "비밀번호·연결", "quota": "용량 한도", "space": "공간 설정"}
GRADE_KO = {"read": "읽기", "draft": "초안 쓰기", "full": "전체"}


def on_off(v: bool) -> str:
    return "켜짐" if v else "꺼짐"


def perm_changes(a: User, b: User) -> str:
    """바뀐 권한만 '관리자 꺼짐 → 켜짐'으로."""
    pairs = [("관리자", on_off(a.admin), on_off(b.admin)), ("검토자", on_off(a.reviewer), on_off(b.reviewer)),
             ("등급", GRADE_KO.get(a.grade, a.grade), GRADE_KO.get(b.grade, b.grade)),
             ("AI 등급", GRADE_KO.get(a.mcp_grade, a.mcp_grade), GRADE_KO.get(b.mcp_grade, b.mcp_grade)),
             ("에이전트 이름", a.agent, b.agent)]
    return ", ".join(f"{k} {x} → {y}" for k, x, y in pairs if x != y)


class AdminLog:
    def __init__(self, accounts: Accounts):
        self._x = accounts._x

    def add(self, actor: str, kind: str, text: str, target: str = "", detail: str = "") -> None:
        """text의 {}는 화면에서 target으로 바뀐다. 예: add('jun', 'quota', '{}의 용량 한도를 바꿈', 'mina', '무제한 → 5GB')"""
        self._prune()
        self._x("insert into admin_log (at, actor, kind, target, text, detail) values (?,?,?,?,?,?)",
                (time.time(), actor, kind, target, text, detail[:300]))

    def _prune(self) -> None:
        self._x("delete from admin_log where at < ?", (time.time() - KEEP_DAYS * 86400,))

    def rows(self, target: str = "", kind: str = "", before: int = 0, limit: int = 200) -> list[dict]:
        """새것부터. target은 그 회원이 한 일과 그 회원에게 한 일."""
        self._prune()
        sql, args = "select id, at, actor, kind, target, text, detail from admin_log where 1=1", []
        if target:
            sql, args = sql + " and (target=? or actor=?)", args + [target, target]
        if kind:
            sql, args = sql + " and kind=?", args + [kind]
        if before:
            sql, args = sql + " and id<?", args + [before]
        keys = ("id", "at", "actor", "kind", "target", "text", "detail")
        return [dict(zip(keys, r)) for r in self._x(sql + " order by id desc limit ?", (*args, limit))]

    def names(self) -> list[str]:
        return [r[0] for r in self._x("select target from admin_log where target!='' union "
                                      "select actor from admin_log where actor not in (?,?) order by 1", (CONSOLE, AUTO))]
