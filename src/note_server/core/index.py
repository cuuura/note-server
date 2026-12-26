"""검색 색인. 파일이 원본이고 이 색인은 언제든 다시 만들 수 있는 캐시다.

한국어는 두 글자 단어가 많아 FTS5 trigram의 MATCH(세 글자 이상)만으로는 못 찾는다.
그래서 검색어마다 LIKE를 쓰고(세 글자 이상이면 trigram 색인이 속도를 내고, 짧으면 전체를 훑는다),
점수는 제목·별칭·속성·본문에서 나온 횟수로 매긴다.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .linkhints import NoteRow
from .note import Note, body_links, link_targets
from .schema import SEALED_FOLDERS

SKIP_DIRS = {".git", ".obsidian", ".trash", ".note-server"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    title TEXT NOT NULL,
    type TEXT, status TEXT, customer TEXT, project TEXT,
    hubs TEXT, tags TEXT, created TEXT, updated TEXT,
    sealed INTEGER NOT NULL DEFAULT 0,
    summary TEXT,
    number INTEGER,
    area TEXT
);
CREATE INDEX IF NOT EXISTS meta_number ON meta(number);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
    path UNINDEXED, title, aliases, props, body, tokenize='trigram'
);
"""


def _summary(note: Note) -> str:
    given = note.properties.get("summary")
    if isinstance(given, str) and given.strip():
        return given.strip().splitlines()[0][:120]
    # 요청·장애는 무엇을 요청했는지, 그 밖은 첫 섹션. 서버가 쓰는 '진행 기록'은 요약이 되지 못한다
    secs = sorted((s for s in note.sections if s.content.strip() and s.name != "진행 기록"), key=lambda s: s.name != "요청 내용")
    text = note.lead.strip() or next((s.content.strip() for s in secs), "")
    line = text.splitlines()[0] if text else ""
    return line[:120]


def _int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _as_list(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, list):
        return [str(x) for x in v]
    return [str(v)]


def _names(v: Any) -> list[str]:
    """사람 이름 목록. 링크든 그냥 이름이든 이름만."""
    return [n for x in _as_list(v) for n in (link_targets(x) or [x.strip()]) if n]


@dataclass
class Hit:
    path: str
    title: str
    type: str | None
    status: str | None
    summary: str
    score: float
    matched: list[str]
    number: int | None = None

    def to_dict(self) -> dict:
        return {
            "path": self.path, "title": self.title, "number": self.number, "type": self.type, "status": self.status,
            "summary": self.summary, "score": round(self.score, 2), "matched_in": self.matched,
        }


class Index:
    def __init__(self, vault: Path, db_path: Path):
        self.vault = vault
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        cols = [r[1] for r in self._db.execute("PRAGMA table_info(meta)")]
        if cols and "area" not in cols:
            # 색인은 캐시라 모양이 바뀌면 지우고 다시 만든다
            self._db.executescript("DROP TABLE IF EXISTS meta; DROP TABLE IF EXISTS fts;")
        self._db.executescript(_SCHEMA)
        self._lock = threading.Lock()

    # --- 동기화 ---
    def _files(self):
        for root, dirs, files in os.walk(self.vault):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for f in files:
                if f.endswith(".md"):
                    p = Path(root) / f
                    yield p.relative_to(self.vault).as_posix(), p

    def sync(self) -> int:
        """바뀐 파일만 다시 읽는다. 바뀐 개수를 돌려준다."""
        with self._lock:
            known = {r[0]: (r[1], r[2]) for r in self._db.execute("SELECT path, mtime_ns, size FROM meta")}
            seen = set()
            changed = 0
            for rel, p in self._files():
                seen.add(rel)
                st = p.stat()
                if known.get(rel) == (st.st_mtime_ns, st.st_size):
                    continue
                self._upsert_locked(rel, p, st)
                changed += 1
            for rel in set(known) - seen:
                self._delete_locked(rel)
                changed += 1
            self._db.commit()
            return changed

    def update(self, rel: str) -> None:
        if not rel.endswith(".md"):
            return
        p = self.vault / rel
        with self._lock:
            if p.exists():
                self._upsert_locked(rel, p, p.stat())
            else:
                self._delete_locked(rel)
            self._db.commit()

    def _delete_locked(self, rel: str) -> None:
        self._db.execute("DELETE FROM meta WHERE path=?", (rel,))
        self._db.execute("DELETE FROM fts WHERE path=?", (rel,))

    def _upsert_locked(self, rel: str, p: Path, st: os.stat_result) -> None:
        self._delete_locked(rel)
        title = p.stem
        sealed = rel.split("/", 1)[0] in SEALED_FOLDERS
        if sealed:
            # 비밀 폴더는 이름만 안다.
            self._db.execute(
                "INSERT INTO meta(path, mtime_ns, size, title, sealed) VALUES (?,?,?,?,1)",
                (rel, st.st_mtime_ns, st.st_size, title),
            )
            return
        try:
            note = Note.parse(p.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError):
            note = Note()
        pr = note.properties
        customer = ",".join(link_targets(pr.get("customer"))) or None
        project = ",".join(link_targets(pr.get("project"))) or None
        hubs = ",".join(link_targets(pr.get("hubs"))) or None
        # 영역: 영역 노트는 상위 영역(parent), 다른 노트는 직접 단 area. 물려받는 영역은 core.areas가 계산한다.
        area = (link_targets(pr.get("parent" if pr.get("type") == "area" else "area")) or [None])[0]
        self._db.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)",
            (
                rel, st.st_mtime_ns, st.st_size, title,
                pr.get("type"), pr.get("status"), customer, project, hubs,
                ",".join(_as_list(pr.get("tags"))) or None,
                str(pr.get("created") or "") or None, str(pr.get("updated") or "") or None,
                _summary(note), _int(pr.get("number")), area,
            ),
        )
        props_text = json.dumps(
            {k: v for k, v in pr.items() if k not in ("aliases",)}, ensure_ascii=False, default=str
        )
        self._db.execute(
            "INSERT INTO fts(path, title, aliases, props, body) VALUES (?,?,?,?,?)",
            (rel, title, "\n".join(_as_list(pr.get("aliases"))), props_text, note.body),
        )

    # --- 조회 ---
    def titles(self) -> dict[str, str]:
        """소문자 제목·별칭 -> 경로. 중복 검사와 링크 확인에 쓴다."""
        out: dict[str, str] = {}
        with self._lock:
            for path, title in self._db.execute("SELECT path, title FROM meta"):
                out.setdefault(title.lower(), path)
            for path, aliases in self._db.execute("SELECT path, aliases FROM fts"):
                for a in aliases.split("\n") if aliases else []:
                    out.setdefault(a.lower(), path)
        return out

    def path_of(self, title: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT path FROM meta WHERE lower(title)=lower(?)", (title,)
            ).fetchone()
            if not row:  # 끝 공백이 붙은 옛 제목(예: 잘린 수집함 제목)도 링크 이름으로 찾는다
                row = self._db.execute(
                    "SELECT path FROM meta WHERE lower(trim(title))=lower(trim(?))", (title,)
                ).fetchone()
        return row[0] if row else None

    def by_number(self, n: int) -> list[str]:
        """번호가 n인 노트 경로(비밀 노트 제외). 보통 하나, 복사된 파일이 있으면 여럿."""
        with self._lock:
            return [r[0] for r in self._db.execute(
                "SELECT path FROM meta WHERE number=? AND sealed=0 ORDER BY path", (n,))]

    def max_number(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COALESCE(max(number), 0) FROM meta").fetchone()[0])

    def numbers(self) -> list[tuple[str, int | None, str, int]]:
        """(경로, 번호, 만든 날짜, 수정 시각). 번호 채우기용."""
        with self._lock:
            return [(p, n, c or "", m) for p, n, c, m in
                    self._db.execute("SELECT path, number, created, mtime_ns FROM meta")]

    def backlinks(self, title: str) -> list[str]:
        pats = [f"%[[{title}]]%", f"%[[{title}|%", f"%[[{title}#%"]
        q = "SELECT path FROM fts WHERE " + " OR ".join(["body LIKE ? OR props LIKE ?"] * len(pats))
        args = [x for p in pats for x in (p, p)]
        with self._lock:
            return sorted(r[0] for r in self._db.execute(q, args))

    def version(self) -> tuple[int, int]:
        """색인이 바뀌었는지 가늠하는 값(노트 수, 가장 최근 수정 시각). 그래프 캐시 키로 쓴다."""
        with self._lock:
            n, m = self._db.execute("SELECT count(*), COALESCE(max(mtime_ns), 0) FROM meta").fetchone()
        return int(n), int(m)

    def link_rows(self) -> list[dict]:
        """비밀 노트를 뺀 모든 노트와 그 노트가 가리키는 링크 대상(본문·속성). 연결 그래프용.
        source 속성(출처·원본) 링크는 src로 따로 준다."""
        q = ("SELECT m.path, m.title, m.type, m.status, m.summary, f.body, f.props, m.created "
             "FROM meta m JOIN fts f ON f.path = m.path WHERE m.sealed = 0")
        with self._lock:
            rows = self._db.execute(q).fetchall()
        out = []
        for path, title, ty, st, sm, body, props, created in rows:
            links = body_links(body or "")
            try:
                pr = json.loads(props or "{}")
            except ValueError:
                pr = {}
            src: list[str] = []
            for k, v in pr.items():
                if k in ("area", "parent"):
                    continue  # 영역은 분류다. 그래프에 잇지 않는다(모든 노트가 '업무'에 몰리지 않게)
                (src if k == "source" else links).extend(link_targets(v))  # 출처(원본)는 따로
            out.append({"path": path, "title": title, "type": ty, "status": st, "summary": sm or "", "links": links,
                        "src": src, "customer": link_targets(pr.get("customer")),
                        "project": link_targets(pr.get("project")), "people": _names(pr.get("people")),
                        "date": str(pr.get("date") or pr.get("due") or created or "")[:10]})
        return out

    def context_rows(self) -> list[dict]:
        """비밀 노트를 뺀 모든 노트의 속성·본문. 상황 모으기(core.situation)용."""
        q = ("SELECT m.path, m.title, m.type, m.status, m.summary, m.number, m.updated, f.aliases, f.props, f.body "
             "FROM meta m JOIN fts f ON f.path = m.path WHERE m.sealed = 0 ORDER BY m.path")
        with self._lock:
            rows = self._db.execute(q).fetchall()
        return [{"path": p, "title": t, "type": ty, "status": st, "summary": sm or "", "number": no, "updated": up or "",
                 "aliases": al.split("\n") if al else [], "props": json.loads(props or "{}"), "body": body or ""}
                for p, t, ty, st, sm, no, up, al, props, body in rows]

    def texts(self) -> dict[str, dict]:
        """비밀 노트를 뺀 모든 노트의 제목·별칭·본문. 그래프 점검(이어 볼 노트 제안)용."""
        q = "SELECT m.path, m.title, f.aliases, f.body FROM meta m JOIN fts f ON f.path = m.path WHERE m.sealed = 0"
        with self._lock:
            rows = self._db.execute(q).fetchall()
        return {p: {"title": t, "aliases": al.split("\n") if al else [], "body": b or ""} for p, t, al, b in rows}

    def get_meta(self, rel: str) -> dict | None:
        with self._lock:
            cur = self._db.execute("SELECT * FROM meta WHERE path=?", (rel,))
            row = cur.fetchone()
            cols = [d[0] for d in cur.description]
        return dict(zip(cols, row)) if row else None

    def recent(self, limit: int = 30, folder: str | None = None) -> list[dict]:
        """최근 수정순 목록(비밀 노트 제외). 노트 보기 화면용."""
        q = "SELECT path, title, type, status, summary, updated, number FROM meta WHERE sealed=0"
        args: list[Any] = []
        if folder:
            q += " AND path LIKE ?"
            args.append(folder.rstrip("/") + "/%")
        q += " ORDER BY COALESCE(updated, created, '') DESC, path LIMIT ?"
        args.append(limit)
        with self._lock:
            return [
                {"path": p, "title": t, "type": ty, "status": s, "summary": sm or "", "updated": u or "", "number": no}
                for p, t, ty, s, sm, u, no in self._db.execute(q, args)
            ]

    def titles_with_customer(self, folder: str) -> list[tuple[str, list[str]]]:
        """폴더 안 노트의 (제목, 고객사 목록). 일정 폼의 프로젝트 고르기 칸용."""
        q = "SELECT title, customer FROM meta WHERE sealed=0 AND path LIKE ? ORDER BY title"
        with self._lock:
            return [(t, [c for c in (cu or "").split(",") if c])
                    for t, cu in self._db.execute(q, (folder.rstrip("/") + "/%",))]

    def note_rows(self) -> list[NoteRow]:
        """연결 규칙 알림(core.linkhints)에 쓰는 노트 목록(비밀 노트 제외)."""
        q = ("SELECT m.path, m.title, m.type, m.status, m.summary, f.aliases, m.number "
             "FROM meta m JOIN fts f ON f.path = m.path WHERE m.sealed=0 ORDER BY m.path")
        with self._lock:
            return [NoteRow(p, t, ty, st, sm or "", [a for a in (al or "").split("\n") if a], no)
                    for p, t, ty, st, sm, al, no in self._db.execute(q)]

    def area_rows(self) -> list[tuple[str, str, str | None, str | None, str | None, str | None]]:
        """(경로, 제목, 종류, 직접 단 영역(영역 노트는 상위), 고객사, 프로젝트). 영역 계산용(비밀 노트 제외)."""
        with self._lock:
            return list(self._db.execute(
                "SELECT path, title, type, area, customer, project FROM meta WHERE sealed=0"))

    def list(self, *, type: str | None = None, folder: str | None = None) -> list[dict]:
        q = "SELECT path, title, type, status, number FROM meta WHERE sealed=0"
        args: list[Any] = []
        if type:
            q += " AND type=?"
            args.append(type)
        if folder:
            q += " AND path LIKE ?"
            args.append(folder.rstrip("/") + "/%")
        with self._lock:
            return [
                {"path": p, "title": t, "type": ty, "status": s, "number": no}
                for p, t, ty, s, no in self._db.execute(q + " ORDER BY path", args)
            ]

    def search(
        self,
        query: str,
        *,
        type: str | None = None,
        hub: str | None = None,
        customer: str | None = None,
        project: str | None = None,
        status: str | None = None,
        updated_after: str | None = None,
        limit: int = 10,
        paths: set[str] | None = None,
        hide: frozenset[str] = frozenset(),
    ) -> list[Hit]:
        """paths를 주면 그 경로들 안에서만 찾는다(영역 필터)."""
        found = self._find(query, type=type, hub=hub, customer=customer, project=project, status=status,
                           updated_after=updated_after, paths=paths, hide=hide)
        return [h for h, _ in found[: max(1, min(limit, 50))]]

    def peek(self, query: str, limit: int = 5, last: Callable[[str], bool] | None = None) -> tuple[int, list[tuple[Hit, str]]]:
        """검색창 미리보기: (전체 건수, 앞쪽 몇 건과 본문에서 검색어가 처음 나온 줄). 차례는 search와 같고,
        last(경로)가 참인 노트는 뒤로 보낸다."""
        found = self._find(query)
        if last:
            found.sort(key=lambda x: last(x[0].path))
        words = [w.lower() for w in query.split()]
        return len(found), [
            (h, next((ln.strip() for ln in body.splitlines() if any(w in ln.lower() for w in words)), ""))
            for h, body in found[:limit]
        ]

    def _find(
        self,
        query: str,
        *,
        type: str | None = None,
        hub: str | None = None,
        customer: str | None = None,
        project: str | None = None,
        status: str | None = None,
        updated_after: str | None = None,
        paths: set[str] | None = None,
        hide: frozenset[str] = frozenset(),
    ) -> list[tuple[Hit, str]]:
        """맞는 노트 전부와 그 본문, 점수 높은 순."""
        from .numbers import number_ref

        where = ["m.sealed=0"]
        args: list[Any] = []
        no = number_ref(query)
        bare = no is not None and query.strip().isdigit()
        # "#12"·"12번"은 노트 번호로만 찾는다. 숫자만 쓰면("2026") 번호와 글자 둘 다 찾고 번호를 앞에 둔다
        terms = [] if no is not None and not bare else [t for t in query.split() if t]
        if no is not None and not bare:
            where.append("m.number=?")
            args.append(no)
        for col, val in (("m.type", type), ("m.status", status)):
            if val:
                where.append(f"{col}=?")
                args.append(val)
        for st in sorted(hide):  # 이 상태의 노트는 빼고
            where.append("m.status IS NOT ?")
            args.append(st)
        for col, val in (("m.hubs", hub), ("m.customer", customer), ("m.project", project)):
            if val:
                where.append(f"(','||{col}||',') LIKE ?")
                args.append(f"%,{val},%")
        if updated_after:
            where.append("m.updated >= ?")
            args.append(updated_after)
        for t in terms:
            like = "%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append(
                ("(m.number=? OR " if bare else "(")
                + "f.title LIKE ? ESCAPE '\\' OR f.aliases LIKE ? ESCAPE '\\' "
                "OR f.props LIKE ? ESCAPE '\\' OR f.body LIKE ? ESCAPE '\\')"
            )
            if bare:
                args.append(no)
            args.extend([like] * 4)
        sql = (
            "SELECT m.path, m.title, m.type, m.status, m.summary, f.aliases, f.props, f.body, m.number "
            "FROM meta m JOIN fts f ON f.path = m.path WHERE " + " AND ".join(where)
        )
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        hits = []
        for path, title, ty, st, summary, aliases, props, body, number in rows:
            if paths is not None and path not in paths:
                continue
            score, matched = 0.0, set()
            for t in terms:
                tl = t.lower()
                for name, field, weight in (
                    ("title", title, 5.0), ("aliases", aliases, 4.0), ("properties", props, 2.0),
                ):
                    if field and tl in field.lower():
                        score += weight
                        matched.add(name)
                n = (body or "").lower().count(tl)
                if n:
                    score += min(n, 5) * 0.5
                    matched.add("body")
            if not terms:
                score = 1.0
            if no is not None and number == no:
                matched.add("number")
                score += 100.0
            hits.append((Hit(path, title, ty, st, summary or "", score, sorted(matched), number), body or ""))
        hits.sort(key=lambda hb: (hb[0].status == "outdated", -hb[0].score, hb[0].path))  # 지난 내용은 뒤로
        return hits
