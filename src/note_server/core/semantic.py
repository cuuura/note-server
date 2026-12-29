"""뜻으로 찾기: 노트를 짧은 대목으로 나눠 뜻을 숫자(벡터)로 바꿔 두고, 검색어와 가까운 대목을 찾는다.

- 모델은 서버 이미지에 든 bge-m3(int8, MIT)이고 CPU로 돈다. 노트 내용은 서버 밖으로 나가지 않는다.
- 비밀 노트는 색인(Index)에 본문이 없으므로 여기에도 들어오지 않는다. 공간마다 저장 파일이 따로 있다.
- 벡터는 대목 글의 해시로 저장한다. 노트를 고치면 바뀐 대목만 다시 계산한다.
- 모델은 창구와 따로 도는 프로세스(Remote)가 읽는다. 메모리가 모자라거나 모델이 죽어도 창구는 살아 있고, 그때는
  글자로만 찾는다. 노트가 바뀌었는지는 창구 안의 뒤편 스레드(start)가 살핀다.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .index import Index

MODEL_ID = "bge-m3-int8-1"  # 모델이나 대목에 붙이는 글의 꼴을 바꾸면 이 값을 바꾼다(저장한 벡터를 버린다)
MIN_SCORE = 0.43  # 이보다 멀면 상관없는 글로 본다
MIN_BESIDE = 0.55  # 글자가 맞는 노트가 있을 때 덧붙일 기준. 실서버에서 엉뚱한 것은 0.49~0.53, 맞는 것은 0.59~0.65였다
NEAR_TOP = 0.07  # 가장 가까운 노트와 이만큼 넘게 벌어지면 뺀다
SECTION_EDGE = 0.03  # 요약과 이만큼 안에서 비슷하면, 눌러서 갈 자리가 있는 본문 대목을 보인다
MAX_NOTES = 5
MIN_PIECE, MAX_PIECE = 25, 220
MAX_TOKENS = 512
NEED_MB = 1500  # 쓸 수 있는 메모리가 이보다 적으면 모델을 읽지 않는다(모델은 약 1GB)
WAIT = 30.0  # 모델 프로세스의 답을 기다리는 시간(초). 넘으면 멈춘 것으로 보고 끈다
SKIP_SECTIONS = {"진행 기록"}  # 서버가 쓰는 바뀐 값 기록

_HEAD = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_RULE = re.compile(r"^[\s|:\-]+$")
_WIKI = re.compile(r"!?\[\[([^\]|#\n]*)[^\]|\n]*(?:\|([^\]\n]*))?\]\]")
_EMBED = re.compile(r"!\[\[[^\]|\n]*\]\]")  # 끼워 넣은 그림·목록(![[관련 노트.base]]). 이름은 이 노트의 말이 아니다
_LINK = re.compile(r"\[([^\]\n]*)\]\([^)\n]*\)")
_SENT = re.compile(r"(?<=[.!?。])\s+")


@dataclass(frozen=True)
class Piece:
    section: str  # 이 대목이 든 '## 섹션'. 머리말이면 빈 글
    text: str


def plain(line: str) -> str:
    line = _WIKI.sub(lambda m: (m.group(2) or m.group(1)).strip(), line)
    line = _LINK.sub(r"\1", _BULLET.sub("", line))
    if "|" in line:
        line = " · ".join(c.strip() for c in line.split("|") if c.strip())
    return re.sub(r"\s+", " ", re.sub(r"[*`>]+", "", line)).strip()


def pieces(body: str) -> list[Piece]:
    """본문을 문장 한두 개 크기의 대목으로 나눈다. 짧은 줄은 다음 줄과 붙이고, 코드 블록은 뺀다."""
    out: list[Piece] = []
    section, buf, fence = "", "", ""

    def flush() -> None:
        nonlocal buf
        if len(buf) >= 2 and section not in SKIP_SECTIONS:
            out.append(Piece(section, buf))
        buf = ""

    for raw in body.splitlines():
        s = raw.strip()
        if s[:3] in ("```", "~~~"):
            fence = "" if fence == s[:3] else fence or s[:3]
            continue
        if fence:
            continue
        if m := _HEAD.match(s):
            flush()
            if len(m.group(1)) == 2:
                section = m.group(2).strip()
            continue
        if not s or _RULE.match(s):
            if len(buf) >= MIN_PIECE:
                flush()
            continue
        for sent in _SENT.split(plain(_EMBED.sub("", raw))):
            while sent:
                part, sent = sent[:MAX_PIECE], sent[MAX_PIECE:]
                if buf and len(buf) + len(part) >= MAX_PIECE:
                    flush()
                buf = f"{buf} {part}".strip()
        if len(buf) >= MIN_PIECE:
            flush()
    flush()
    return out


class Embedder(Protocol):
    def __call__(self, text: str) -> Any: ...  # 길이 1인 numpy float32 벡터


class BgeM3:
    """이미지에 넣은 bge-m3. 첫 토큰의 값이 글 전체의 뜻이다."""

    def __init__(self, folder: Path):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        o = ort.SessionOptions()
        o.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 2) - 1))
        o.enable_cpu_mem_arena = False  # 가장 긴 글에 맞춰 늘어난 메모리를 붙들고 있지 않게
        o.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self._s = ort.InferenceSession(str(folder / "model_int8.onnx"), o, providers=["CPUExecutionProvider"])
        self._t = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self._t.enable_truncation(MAX_TOKENS)

    def __call__(self, text: str):
        import numpy as np

        ids = np.array([self._t.encode(text).ids], dtype=np.int64)
        v = self._s.run(None, {"input_ids": ids, "attention_mask": np.ones_like(ids)})[0][0, 0]
        return (v / np.linalg.norm(v)).astype(np.float32)


def free_mb() -> int | None:
    """지금 더 쓸 수 있는 메모리(MB). 컨테이너 제한이 있으면 그 안에서. 모르면 None."""
    found = []
    try:
        m = re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())
        found += [int(m.group(1)) // 1024] if m else []
        cg = Path("/sys/fs/cgroup")
        top = (cg / "memory.max").read_text().strip()
        if top != "max":
            found.append((int(top) - int((cg / "memory.current").read_text())) >> 20)
    except (OSError, ValueError):
        pass
    return min(found, default=None)


class Remote:
    """따로 도는 모델 프로세스에 글을 보내고 벡터를 받는다. 한 번에 하나씩."""

    def __init__(self, folder: Path):
        self._lock = threading.Lock()
        self._p = subprocess.Popen([sys.executable, "-m", "note_server.core.semantic", str(folder)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self._ask(b"", 300.0)  # 모델을 다 읽으면 빈 답이 온다

    @property
    def alive(self) -> bool:
        return self._p.poll() is None

    def close(self) -> None:
        self._p.kill()
        self._p.wait()

    def _ask(self, data: bytes, wait: float) -> bytes:
        with self._lock:
            late = threading.Timer(wait, self._p.kill)
            late.start()
            try:
                if data:
                    self._p.stdin.write(len(data).to_bytes(4, "big") + data)
                    self._p.stdin.flush()
                head = self._p.stdout.read(4)
                size = int.from_bytes(head, "big")
                out = self._p.stdout.read(size) if size else b""
            finally:
                late.cancel()
            if len(head) < 4 or len(out) < size:
                raise RuntimeError("모델 프로세스가 꺼졌습니다")
            return out

    def __call__(self, text: str):
        import numpy as np

        return np.frombuffer(self._ask(text.encode(), WAIT), np.float32)


def serve_model(folder: Path) -> None:
    """모델 프로세스의 본체. 길이(4바이트)와 글을 받아 길이와 벡터를 돌려준다."""
    try:
        os.nice(10)  # 창구가 먼저 돌게
        Path("/proc/self/oom_score_adj").write_text("1000")  # 메모리가 모자라면 창구가 아니라 이 프로세스가 꺼지게
    except OSError:
        pass
    model, inp, out = BgeM3(folder), sys.stdin.buffer, sys.stdout.buffer
    out.write(bytes(4))
    out.flush()
    while len(head := inp.read(4)) == 4:
        v = model(inp.read(int.from_bytes(head, "big")).decode()).tobytes()
        out.write(len(v).to_bytes(4, "big") + v)
        out.flush()


@dataclass
class Near:
    path: str
    score: float
    piece: Piece


class Meaning:
    """공간 하나의 대목 벡터."""

    def __init__(self, index: Index, db_path: Path):
        self.index = index
        self.db_path = db_path
        self.embed: Embedder | None = None  # 준비되면 채운다
        self._lock = threading.Lock()
        self._seen: tuple | None = None
        self._rows: list[tuple[str, Piece]] = []
        self._matrix: Any = None
        self._queries: OrderedDict[str, Any] = OrderedDict()
        self._pairs: tuple[Any, float, list[tuple[str, str, str]]] = (None, 0.0, [])

    def refresh(self) -> int:
        """바뀐 노트의 대목을 계산해 둔다. 새로 계산한 개수. 뒤편 스레드 하나에서만 부른다."""
        import numpy as np

        embed, version = self.embed, self.index.version()
        if embed is None or version == self._seen:
            return 0
        want: list[tuple[str, Piece, str, str]] = []
        for path, title, summary, body in self.index.bodies():
            for p in (Piece("", summary), *pieces(body)):
                text = "\n".join(x for x in (title, f"{p.section}: {p.text}" if p.section else p.text) if x)
                want.append((path, p, text, hashlib.sha256(text.encode()).hexdigest()))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path)
        try:
            db.execute("CREATE TABLE IF NOT EXISTS info (model TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS vec (sha TEXT PRIMARY KEY, v BLOB NOT NULL)")
            if db.execute("SELECT model FROM info").fetchall() != [(MODEL_ID,)]:
                db.execute("DELETE FROM info")
                db.execute("DELETE FROM vec")
                db.execute("INSERT INTO info VALUES (?)", (MODEL_ID,))
                db.commit()
            have = {sha: np.frombuffer(v, np.float16) for sha, v in db.execute("SELECT sha, v FROM vec")}
            new = 0
            for _, _, text, sha in want:
                if sha in have:
                    continue
                have[sha] = embed(text).astype(np.float16)
                db.execute("INSERT OR REPLACE INTO vec VALUES (?,?)", (sha, have[sha].tobytes()))
                new += 1
                if new % 50 == 0:  # 처음 한 번은 오래 걸린다. 중간에 꺼져도 이어 하고, 된 만큼 먼저 찾는다
                    db.commit()
                    self._publish(want, have)
            db.executemany("DELETE FROM vec WHERE sha=?", [(s,) for s in have.keys() - {w[3] for w in want}])
            db.commit()
        finally:
            db.close()
        self._publish(want, have)
        self._seen = version
        return new

    def _publish(self, want: list[tuple[str, Piece, str, str]], have: dict[str, Any]) -> None:
        import numpy as np

        ready = [w for w in want if w[3] in have]
        matrix = np.stack([have[w[3]] for w in ready]).astype(np.float32) if ready else None
        with self._lock:
            self._rows, self._matrix = [(w[0], w[1]) for w in ready], matrix

    def _query(self, q: str):
        with self._lock:
            if q in self._queries:
                self._queries.move_to_end(q)
                return self._queries[q]
        v = self.embed(q)
        with self._lock:
            self._queries[q] = v
            while len(self._queries) > 64:
                self._queries.popitem(last=False)
        return v

    def pairs(self, least: float) -> list[tuple[str, str, str]]:
        """제목·요약이 least 이상 비슷한 노트 짝 (경로, 경로, 닮은 대목), 비슷한 것부터. 계산해 둔 벡터만 쓰므로 모델이 꺼져 있어도 된다."""
        import numpy as np

        with self._lock:
            rows, matrix, done = self._rows, self._matrix, self._pairs
        if matrix is None:
            return []
        if done[0] is matrix and done[1] == least:
            return done[2]
        where: dict[str, list[int]] = {}
        for i, (path, _) in enumerate(rows):
            where.setdefault(path, []).append(i)
        paths = [p for p in where if not rows[where[p][0]][1].section]  # 첫 대목이 제목·요약이다
        heads = matrix[[where[p][0] for p in paths]]
        scores = np.triu(heads @ heads.T, 1)
        out = []
        for i, j in zip(*np.nonzero(scores >= least), strict=True):
            best, text = -1.0, ""
            for head, other in ((heads[i], paths[j]), (heads[j], paths[i])):
                at = [k for k in where[other] if rows[k][1].text]
                near = matrix[at] @ head if at else np.zeros(0)
                if at and near.max() > best:
                    best, text = float(near.max()), rows[at[int(near.argmax())]][1].text
            out.append((float(scores[i, j]), paths[i], paths[j], text))
        out.sort(key=lambda x: (-x[0], x[1], x[2]))
        got = [x[1:] for x in out]
        with self._lock:
            self._pairs = (matrix, least, got)
        return got

    def near(self, query: str, paths: Iterable[str], least: float = MIN_SCORE) -> list[Near]:
        """paths 안에서 뜻이 가까운 노트, 가까운 순. 노트마다 가장 가까운 대목 하나."""
        q = " ".join(query.split())[:300]
        with self._lock:
            rows, matrix = self._rows, self._matrix
        if self.embed is None or matrix is None or not by_meaning(q):
            return []
        paths = set(paths)
        try:
            v = self._query(q)
        except Exception as e:  # noqa: BLE001 - 모델이 꺼졌으면 글자로만 찾는다. 다시 켜는 것은 start가 한다
            print(f"뜻으로 찾지 못했습니다: {type(e).__name__}: {e}", flush=True)
            self.embed = None
            return []
        out = self._closest(rows, matrix @ v, paths)
        if not out:
            return []
        floor = max(least, out[0].score - NEAR_TOP)
        return [n for n in out if n.score >= floor][:MAX_NOTES]

    def like(self, path: str, paths: Iterable[str], floor: float) -> list[Near]:
        """paths 안에서 노트 path와 제목·요약의 뜻이 floor 이상 가까운 노트와 그 대목. 계산해 둔 값만 쓰므로 모델을 부르지 않는다.
        본문 대목의 점수로 고르면 고객사 이름만 같은 노트가 섞인다. 점수는 pairs()와 같다."""
        with self._lock:
            rows, matrix = self._rows, self._matrix
        head: dict[str, int] = {}  # 노트마다 첫 대목이 제목과 요약이다(refresh)
        for i, (p, _) in enumerate(rows):
            head.setdefault(p, i)
        if path not in head:  # 방금 만든 노트는 아직 없을 수 있다
            return []
        scores = matrix @ matrix[head[path]]
        alike = {p for p in set(paths) - {path} if p in head and scores[head[p]] >= floor}
        found = [Near(n.path, float(scores[head[n.path]]), n.piece) for n in self._closest(rows, scores, alike)]
        return sorted(found, key=lambda n: (-n.score, n.path))[:MAX_NOTES]

    @staticmethod
    def _closest(rows: list[tuple[str, Piece]], scores: Any, paths: set[str]) -> list[Near]:
        """노트마다 가장 가까운 대목 하나, 가까운 순."""
        best: dict[str, tuple[float, float, int]] = {}  # 노트 → (가장 가까운 점수, 보일 대목의 점수, 그 대목)
        for i, (path, piece) in enumerate(rows):
            if path not in paths:
                continue
            score = float(scores[i])
            shown = score + (SECTION_EDGE if piece.section else 0)
            top, was, at = best.get(path, (-1.0, -1.0, i))
            best[path] = (max(top, score), max(was, shown), i if shown > was else at)
        return sorted((Near(p, top, rows[i][1]) for p, (top, _, i) in best.items()), key=lambda n: (-n.score, n.path))


def by_meaning(q: str) -> bool:
    """뜻으로 찾을 검색어인가. 번호·파일 이름·오류 코드 같은 것은 글자로만 찾는다."""
    return len(q) >= 2 and (re.search(r"[가-힣]{2}", q) is not None or len(re.findall(r"[A-Za-z]{2,}", q)) >= 2 and " " in q)


def start(folder: Path, each: Callable[[], Iterable[Meaning]], every: float = 10.0) -> threading.Thread | None:
    """모델을 읽고, each()가 주는 공간들의 바뀐 노트를 계속 계산하는 스레드. 모델 파일이 없으면 켜지 않는다."""
    if not os.access(folder / "model_int8.onnx", os.R_OK):  # is_file()은 폴더를 못 열면 오류를 내 창구까지 멈춘다
        print(f"뜻으로 찾기를 켜지 않습니다: {folder}의 모델을 읽을 수 없습니다.", flush=True)
        return None

    def work() -> None:
        model, tries = None, 0
        while True:
            if model is None or not model.alive:
                for m in each():
                    m.embed = None
                if tries == 3:
                    print("뜻으로 찾기를 끕니다: 모델이 세 번 꺼졌습니다. 글자로는 계속 찾습니다.", flush=True)
                    return
                if (mb := free_mb()) is not None and mb < NEED_MB:
                    print(f"뜻으로 찾기를 켜지 않습니다: 남은 메모리 {mb}MB, {NEED_MB}MB 필요. 10분 뒤 다시 봅니다.", flush=True)
                    time.sleep(600)
                    continue
                tries += 1
                try:
                    model = Remote(folder)
                    print(f"뜻으로 찾기: 모델을 켰습니다(남은 메모리 {free_mb()}MB)", flush=True)
                except Exception as e:  # noqa: BLE001 - 모델을 못 켜도 글자 검색은 되어야 한다
                    print(f"뜻으로 찾기 모델을 켜지 못했습니다: {type(e).__name__}: {e}", flush=True)
                    time.sleep(every)
                    continue
            for m in each():
                m.embed = model
                t = time.monotonic()
                try:
                    if n := m.refresh():
                        print(f"뜻으로 찾기: 대목 {n}개 계산, {time.monotonic() - t:.1f}초", flush=True)
                except Exception as e:  # noqa: BLE001 - 한 공간의 오류가 다른 공간을 막지 않게
                    print(f"뜻으로 찾기 계산 오류: {type(e).__name__}: {e}", flush=True)
            time.sleep(every)

    th = threading.Thread(target=work, name="meaning", daemon=True)
    th.start()
    return th


if __name__ == "__main__":
    serve_model(Path(sys.argv[1]))
