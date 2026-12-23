"""AI의 영역 변경 요청과 사람의 묶음 승인.

AI(MCP)는 영역 나무를 바로 바꾸지 않는다. 바꿀 것을 한 묶음(요청)으로 올리면 사람이 승인 화면에서 전부 또는
골라서 반영하거나 반려한다(2026-12-21 사용자 결정). 요청은 볼트 안 `.note-server/area-requests/<id>.json`에 둔다.

요청을 받을 때 지금 영역 나무에 순서대로 얹어 보며(앞의 변경을 뒤에서 쓸 수 있게) 검사하고, 문제가 있으면
요청 전체를 받지 않는다. 반영은 승인할 때 고른 변경만 순서대로 하고, 변경마다 결과를 남긴다.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import NoteError
from .note import link_targets
from .schema import AREA_KINDS, AREA_ROOTS, CUSTOMERS

if TYPE_CHECKING:
    from .vault import Vault

REQUEST_DIR = ".note-server/area-requests"
MAX_OPS = 50
MAX_NOTES = 300

# 변경 종류 → (필요한 값, 설명). MCP 도구 설명과 오류 안내에 쓴다.
OPS: dict[str, tuple[tuple[str, ...], str]] = {
    "create": (("name", "parent"), "영역 만들기: name, parent, kind(org|topic), summary, aliases, extras"),
    "describe": (("area",), "설명 고치기: area, summary(들어가는 것과 들어가지 않는 것), extras(함께 정리할 항목). 준 것만 바뀜"),
    "rename": (("area", "to"), "이름 바꾸기: area, to (예전 이름은 별칭으로 남음)"),
    "move": (("area", "parent"), "다른 상위 영역 아래로 옮기기: area, parent"),
    "merge": (("area", "into"), "합치기: area의 노트·하위 영역을 into로 옮기고 area는 휴지통으로"),
    "delete": (("area",), "지우기: 노트·하위 영역은 바로 위 영역으로 옮기고 영역 노트는 휴지통으로"),
    "convert": (("customer", "parent"), "고객사 노트를 소속 영역으로 바꾸기: customer, parent, kind(기본 org)"),
    "default": (("area",), "기본 소속 정하기: area('업무' 아래 지금 소속, kind=org). 빈 값이면 기본 소속 없앰"),
    "close": (("area",), "지난 소속으로 닫기: area (노트는 그대로)"),
    "reopen": (("area",), "지난 소속을 다시 지금 소속으로: area"),
    "set_area": (("notes", "area"), "노트 영역 바꾸기: notes(번호·제목·경로 목록), area"),
}


def _s(v: Any) -> str:
    t = link_targets(v)
    return (t[0] if t else str(v or "")).strip()


class RequestStore:
    def __init__(self, root: Path):
        self.dir = Path(root) / REQUEST_DIR

    def _path(self, rid: str) -> Path:
        if not rid or not all(c.isalnum() or c == "-" for c in rid):
            raise NoteError("not_found", "없는 요청입니다.")
        return self.dir / f"{rid}.json"

    def save(self, req: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(req, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self._path(req["id"]))

    def get(self, rid: str) -> dict[str, Any] | None:
        try:
            data = json.loads(self._path(rid).read_text(encoding="utf-8"))
        except (OSError, ValueError, NoteError):
            return None
        return data if isinstance(data, dict) else None

    def all(self) -> list[dict[str, Any]]:
        out = []
        if self.dir.is_dir():
            for f in self.dir.glob("*.json"):
                r = self.get(f.stem)
                if r:
                    out.append(r)
        return sorted(out, key=lambda r: r.get("at", ""), reverse=True)

    def pending(self) -> list[dict[str, Any]]:
        return [r for r in self.all() if r.get("status") == "pending"]


class _Sim:
    """지금 영역 나무에 요청의 변경을 차례로 얹어 보는 모형(검사용)."""

    def __init__(self, vault: Vault):
        view = vault.areas()
        self.vault = vault
        self.nodes = {k: {"name": n.name, "parent": (view.node(n.parent).name if view.node(n.parent) else n.parent),
                          "kind": n.kind, "state": n.state} for k, n in view.nodes.items()}
        self.titles = vault.index.titles()

    def get(self, name: str, what: str = "area") -> dict[str, Any]:
        n = self.nodes.get(name.lower())
        if n is None:
            raise NoteError("unknown_area", f"{what}: 없는 영역입니다: {name}",
                            fix="list_areas에 있는 이름이나 이 요청 앞에서 만드는 영역 이름을 쓰세요.")
        return n

    def below(self, name: str) -> set[str]:
        out, todo = set(), [name.lower()]
        while todo:
            k = todo.pop()
            if k in out:
                continue
            out.add(k)
            todo += [x for x, n in self.nodes.items() if (n["parent"] or "").lower() == k]
        return out

    def root(self, name: str) -> str:
        seen: set[str] = set()
        n = self.nodes.get(name.lower())
        while n and n["parent"] and n["name"].lower() not in seen:
            seen.add(n["name"].lower())
            nxt = self.nodes.get(n["parent"].lower())
            if nxt is None:
                break
            n = nxt
        return n["name"] if n else name

    def not_root(self, name: str, what: str) -> dict[str, Any]:
        n = self.get(name)
        if n["name"] in AREA_ROOTS:
            raise NoteError("bad_request", f"최상위 영역({', '.join(AREA_ROOTS)})은 {what} 수 없습니다.")
        return n

    def free(self, title: str) -> None:
        from .checks import check_title

        errs = check_title(title, dated=False)
        if errs:
            raise errs[0]
        if title.lower() in self.nodes or title.lower() in self.titles:
            raise NoteError("duplicate", f"같은 이름(또는 별칭)의 노트·영역이 이미 있습니다: {title}")

    def apply(self, op: dict[str, Any]) -> dict[str, Any]:
        """op 하나를 검사하고 모형에 얹는다. 정리한 op를 돌려준다."""
        kind = op["op"]
        if kind == "create":
            name, parent = op["name"], self.get(op["parent"], "parent")["name"]
            k = op.get("kind") or "topic"
            if k not in AREA_KINDS:
                raise NoteError("bad_request", f"kind는 {', '.join(AREA_KINDS)} 중 하나입니다.")
            self.free(name)
            self.nodes[name.lower()] = {"name": name, "parent": parent, "kind": k, "state": "active"}
            out = {"op": kind, "name": name, "parent": parent, "kind": k}
            if str(op.get("summary") or "").strip():
                out["summary"] = str(op["summary"]).strip()[:200]
            if str(op.get("extras") or "").strip():
                out["extras"] = str(op["extras"]).strip()[:200]
            al = [str(x).strip() for x in (op.get("aliases") or []) if str(x).strip()] if isinstance(
                op.get("aliases"), list) else []
            if al:
                out["aliases"] = al[:10]
            return out
        if kind == "describe":
            n = self.get(op["area"])
            vals = {k: str(op[k] or "").strip()[:300] for k in ("summary", "extras") if k in op}
            if not vals:
                raise NoteError("bad_request", "describe에는 summary나 extras가 필요합니다.", fix=OPS["describe"][1])
            return {"op": kind, "area": n["name"], **vals}
        if kind == "rename":
            n = self.not_root(op["area"], "이름을 바꿀")
            to = op["to"]
            if to.lower() != n["name"].lower():
                self.free(to)
            old = n["name"]
            del self.nodes[old.lower()]
            n["name"] = to
            self.nodes[to.lower()] = n
            for x in self.nodes.values():
                if (x["parent"] or "").lower() == old.lower():
                    x["parent"] = to
            return {"op": kind, "area": old, "to": to}
        if kind == "move":
            n = self.not_root(op["area"], "옮길")
            p = self.get(op["parent"], "parent")["name"]
            if p.lower() in self.below(n["name"]):
                raise NoteError("bad_request", f"'{p}'은 '{n['name']}'의 하위(또는 자신)라 그 아래로 옮길 수 없습니다.")
            n["parent"] = p
            return {"op": kind, "area": n["name"], "parent": p}
        if kind in ("merge", "delete"):
            n = self.not_root(op["area"], "합치거나 지울")
            into = self.get(op["into"], "into")["name"] if kind == "merge" else n["parent"]
            if not into or into.lower() in self.below(n["name"]):
                raise NoteError("bad_request", f"'{into}'은 '{n['name']}'의 하위(또는 자신)라 거기로 합칠 수 없습니다.")
            for x in self.nodes.values():
                if (x["parent"] or "").lower() == n["name"].lower():
                    x["parent"] = into
            del self.nodes[n["name"].lower()]
            return {"op": kind, "area": n["name"], **({"into": into} if kind == "merge" else {})}
        if kind == "convert":
            cust = op["customer"]
            try:
                path = self.vault.locate(cust)
            except NoteError:
                path = None
            if not path or not path.startswith(CUSTOMERS + "/"):
                raise NoteError("bad_request", f"고객사 노트를 찾지 못했습니다: {cust}",
                                fix="search나 get_guidelines의 고객사 이름(또는 #번호)을 쓰세요.")
            title = PathTitle(path)
            if title.lower() in self.nodes:
                raise NoteError("duplicate", f"같은 이름의 영역이 이미 있습니다: {title}")
            parent = self.get(op["parent"], "parent")["name"]
            k = op.get("kind") or "org"
            if k not in AREA_KINDS:
                raise NoteError("bad_request", f"kind는 {', '.join(AREA_KINDS)} 중 하나입니다.")
            self.nodes[title.lower()] = {"name": title, "parent": parent, "kind": k, "state": "active"}
            return {"op": kind, "customer": title, "path": path, "parent": parent, "kind": k}
        if kind == "default":
            if not op.get("area"):
                return {"op": kind, "area": ""}
            n = self.get(op["area"])
            if self.root(n["name"]) != "업무" or n["kind"] != "org" or n["state"] != "active":
                raise NoteError("bad_request", "기본 소속은 '업무' 아래의 지금(active) 회사·단체(kind=org) 영역이어야 합니다.")
            return {"op": kind, "area": n["name"]}
        if kind in ("close", "reopen"):
            n = self.not_root(op["area"], "닫거나 다시 열")
            n["state"] = "past" if kind == "close" else "active"
            return {"op": kind, "area": n["name"]}
        if kind == "set_area":
            area = self.get(op["area"])["name"]
            notes = op["notes"] if isinstance(op["notes"], list) else [op["notes"]]
            if not notes or len(notes) > MAX_NOTES:
                raise NoteError("bad_request", f"notes에는 노트를 1~{MAX_NOTES}개 넣습니다.")
            paths = []
            for ref in notes:
                rel = self.vault.locate(str(ref))
                if rel.startswith("05-areas/"):
                    raise NoteError("bad_request", f"영역 노트는 move로 상위 영역을 바꿉니다: {rel}")
                if rel not in paths:
                    paths.append(rel)
            return {"op": kind, "area": area, "notes": paths}
        raise NoteError("bad_request", f"모르는 변경 종류입니다: {kind}", fix="op는 " + ", ".join(OPS) + " 중 하나입니다.")


def PathTitle(path: str) -> str:
    return path.rsplit("/", 1)[-1].removesuffix(".md")


def check(vault: Vault, changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """요청 전체를 검사해 정리한 변경 목록을 돌려준다. 문제가 있으면 변경 번호를 붙인 오류 목록으로 거부."""
    if not isinstance(changes, list) or not changes:
        raise NoteError("bad_request", "changes에 바꿀 것을 하나 이상 넣으세요.")
    if len(changes) > MAX_OPS:
        raise NoteError("bad_request", f"한 요청에 변경은 {MAX_OPS}개까지입니다. 나눠서 요청하세요.")
    sim = _Sim(vault)
    out, problems = [], []
    for i, raw in enumerate(changes, 1):
        try:
            if not isinstance(raw, dict):
                raise NoteError("bad_request", "변경 하나는 {\"op\": ..., ...} 꼴입니다.")
            kind = str(raw.get("op") or "").strip()
            if kind not in OPS:
                raise NoteError("bad_request", f"모르는 변경 종류입니다: {kind or '(없음)'}",
                                fix="op는 " + ", ".join(OPS) + " 중 하나입니다.")
            op = {"op": kind}
            for k, v in raw.items():
                if k == "op":
                    continue
                op[k] = v if k in ("notes", "aliases") else _s(v)
            need = [k for k in OPS[kind][0] if k not in op or op[k] in ("", None, [])]
            if kind == "default":
                need = [k for k in need if k != "area"] if "area" in op else need
            if need:
                raise NoteError("missing_property", f"{kind}에 {', '.join(need)} 값이 필요합니다.",
                                fix=OPS[kind][1])
            out.append(sim.apply(op))
        except NoteError as e:
            problems.append({"change": i, "error": e.code, "message": e.message, **({"fix": e.fix} if e.fix else {})})
    if problems:
        raise NoteError("validation_failed", f"{len(problems)}개 변경에 문제가 있어 요청을 받지 않았습니다.",
                        fix="problems를 고쳐 요청 전체를 다시 보내세요.", details={"problems": problems})
    return out


def apply_op(vault: Vault, who: str, op: dict[str, Any]) -> str:
    """승인한 변경 하나를 반영한다. 결과 한 줄."""
    k = op["op"]
    if k == "create":
        r = vault.create_area_as(who, op["name"], op["parent"], op.get("kind", "topic"), op.get("summary", ""),
                                 op.get("aliases"), op.get("extras", ""))
        return f"만듦: {r['area']}"
    if k == "describe":
        r = vault.describe_area(who, op["area"], op.get("summary"), op.get("extras"))
        return f"설명 고침: {r['area']}"
    if k == "rename":
        r = vault.rename_area(who, op["area"], op["to"])
        return f"이름 바꿈: {r['area']} (노트 {r['notes_updated']}개 갱신)"
    if k == "move":
        r = vault.move_area(who, op["area"], op["parent"])
        return f"옮김: {r['area']}"
    if k == "merge":
        r = vault.merge_area(who, op["area"], op["into"])
        return f"합침: → {r['into']} (노트 {r['notes_updated']}개 옮김)"
    if k == "delete":
        r = vault.delete_area(who, op["area"])
        return f"지움: 노트 {r['notes_updated']}개는 {r['into']}로"
    if k == "convert":
        r = vault.convert_to_area(who, op.get("path") or op["customer"], op["parent"], op.get("kind", "org"))
        return f"소속으로 바꿈: {r['area']} (노트 {r['notes_updated']}개 갱신)"
    if k == "default":
        if not op.get("area"):
            vault.area_settings.set(default="")
            return "기본 소속 없앰"
        return "기본 소속: " + vault.set_default_area(op["area"])
    if k in ("close", "reopen"):
        r = vault.set_area_state(who, op["area"], "past" if k == "close" else "active")
        return f"{'닫음' if k == 'close' else '다시 엶'}: {r['area']}"
    if k == "set_area":
        n = 0
        failed = []
        for ref in op["notes"]:
            try:
                n += bool(vault.set_note_area(who, ref, op["area"])["changed"])
            except NoteError as e:
                failed.append(f"{ref}: {e.message}")
        msg = f"노트 {n}개 영역 바꿈"
        if failed:
            msg += f", {len(failed)}개 실패({'; '.join(failed[:3])})"
        return msg
    raise NoteError("bad_request", f"모르는 변경 종류입니다: {k}")


def new_request(vault: Vault, by: str, via: str, changes: list[dict[str, Any]], reason: str) -> dict[str, Any]:
    ops = check(vault, changes)
    now = datetime.now(vault.tz)
    rid = now.strftime("%Y%m%d%H%M%S") + "-" + os.urandom(3).hex()
    req = {"id": rid, "by": by, "via": via, "at": now.isoformat(timespec="seconds"),
           "reason": (reason or "").strip()[:1000], "status": "pending", "ops": ops}
    vault.area_requests.save(req)
    return req


def decide(vault: Vault, who: str, rid: str, picks: list[int] | None, comment: str = "") -> dict[str, Any]:
    """picks: 반영할 변경 번호(0부터). None이면 전체 반려."""
    req = vault.area_requests.get(rid)
    if req is None:
        raise NoteError("not_found", "없는 요청입니다.")
    if req.get("status") != "pending":
        raise NoteError("bad_request", "이미 처리한 요청입니다.")
    now = datetime.now(vault.tz).isoformat(timespec="seconds")
    picked = set(picks or [])
    applied = failed = 0
    for i, op in enumerate(req["ops"]):
        if picks is None or i not in picked:
            op["result"], op["state"] = "반려", "rejected"
            continue
        try:
            op["result"], op["state"] = apply_op(vault, who, op), "applied"
            applied += 1
        except NoteError as e:
            op["result"], op["state"] = e.message, "failed"
            failed += 1
    req["status"] = "rejected" if picks is None or not picked else ("applied" if applied else "failed")
    req["decided_by"], req["decided_at"] = who, now
    req["comment"] = (comment or "").strip()[:1000]
    vault.area_requests.save(req)
    return {"ok": True, "id": rid, "status": req["status"], "applied": applied, "failed": failed}


def summary(req: dict[str, Any]) -> dict[str, Any]:
    """MCP에 돌려줄 요약."""
    return {k: req.get(k) for k in ("id", "status", "at", "reason", "decided_by", "decided_at", "comment")
            if req.get(k) not in (None, "")} | {
        "changes": [{k: v for k, v in op.items() if k != "path"} for op in req.get("ops", [])]}


KIND_KO = {"org": "소속(회사·단체)", "topic": "주제"}


def describe(vault: Vault, op: dict[str, Any]) -> tuple[str, str]:
    """승인 화면에 보일 (한 줄 설명, 영향). 영향은 지금 영역 나무 기준이다."""
    view = vault.areas()
    k = op["op"]

    def p(name: str) -> str:
        return view.path_of(name) if view.node(name) else name

    def cnt(name: str) -> str:
        if view.node(name) is None:
            return ""
        c = view.counts()
        direct = c.get(name.lower(), 0)
        kids = len(view.descendants(name)) - 1
        return f"직접 든 노트 {direct}개" + (f", 하위 영역 {kids}개" if kids else "")

    if k == "create":
        extra = " · ".join(x for x in (op.get("summary", ""), "함께 정리: " + op["extras"] if op.get("extras") else "", "별칭 " + ", ".join(op["aliases"]) if op.get("aliases") else "") if x)
        return f"영역 만들기: {p(op['parent'])}/{op['name']} ({KIND_KO.get(op.get('kind', 'topic'), '')})", extra
    if k == "describe":
        return f"설명 고치기: {p(op['area'])}", " · ".join(
            x for x in (op.get("summary", ""), "함께 정리: " + op["extras"] if op.get("extras") else "") if x)
    if k == "rename":
        return f"이름 바꾸기: {p(op['area'])} → {op['to']}", ". ".join(x for x in (cnt(op["area"]), "예전 이름은 별칭으로 남아요") if x)
    if k == "move":
        return f"옮기기: {p(op['area'])} → {p(op['parent'])} 아래", cnt(op["area"])
    if k == "merge":
        return (f"합치기: {p(op['area'])} → {p(op['into'])}",
                ". ".join(x for x in (cnt(op["area"]), "노트·하위 영역을 옮기고 영역 노트는 휴지통으로(30일 안에 되돌릴 수 있어요)") if x))
    if k == "delete":
        node = view.node(op["area"])
        par = view.node(node.parent) if node else None
        return (f"지우기: {p(op['area'])}",
                ". ".join(x for x in (cnt(op["area"]), (f"노트·하위 영역은 {par.name if par else '상위 영역'}(으)로 옮겨요. "
                                       "노트는 지우지 않아요")) if x))
    if k == "convert":
        return (f"고객사를 소속으로: {op['customer']} → {p(op['parent'])}/{op['customer']} ({KIND_KO.get(op.get('kind', 'org'), '')})",
                "이 고객사를 단 노트는 고객사에서 빼고 이 영역에 넣어요. 번호는 그대로예요")
    if k == "default":
        return ("기본 소속: " + (p(op["area"]) if op.get("area") else "없앰(업무 공통에 넣기)"),
                "AI가 영역을 못 정한 업무 노트가 여기에 들어가요")
    if k == "close":
        return f"지난 소속으로 닫기: {p(op['area'])}", "노트는 그대로, AI는 새 노트를 못 넣어요"
    if k == "reopen":
        return f"다시 지금 소속으로: {p(op['area'])}", ""
    if k == "set_area":
        titles = []
        for rel in op["notes"]:
            cur = view.area_of(rel)
            titles.append(f"{PathTitle(rel)}" + (f" ({view.path_of(cur)})" if cur else ""))
        more = f" 외 {len(titles) - 8}개" if len(titles) > 8 else ""
        return f"노트 {len(op['notes'])}개 영역 → {p(op['area'])}", ", ".join(titles[:8]) + more
    return k, ""
