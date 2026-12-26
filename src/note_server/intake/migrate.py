"""기존 노트 이관. 옛 노트(.md 여러 개나 zip)를 받아 한 건씩 가린 사본을 수집함에 넣는다.

- 원본은 raw/import/<묶음>/files/ 아래에만 남는다.
- 규칙 마스킹 뒤 로컬 AI 보강 검사를 반드시 거친다. AI가 응답하지 않으면 그 노트는 '보류'로
  남고 볼트에 들어가지 않는다. 다시 시도하면 이어서 처리한다.
- 진행 상태는 묶음마다 state.json에 둔다. 일꾼 스레드가 대기 중인 항목을 하나씩 처리한다.
"""

from __future__ import annotations

import io
import json
import os
import re
import secrets
import tempfile
import threading
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

MAX_ZIP_TOTAL = 300 * 1024 * 1024
MAX_ITEMS = 2000
NOTE_EXT = {".md", ".txt", ".markdown"}


def _safe_rel(name: str) -> str | None:
    parts = [p for p in PurePosixPath(name.replace("\\", "/")).parts if p not in ("", ".", "/")]
    if not parts or any(p == ".." for p in parts) or any(p.startswith(".") for p in parts):
        return None
    parts = [re.sub(r"[^\w.\-가-힣 ()]+", "_", p).strip(" .")[:100] or "_" for p in parts]
    return "/".join(parts)


def unpack(files: list[tuple[str, bytes]]) -> tuple[list[tuple[str, bytes]], list[str]]:
    """업로드(.md 여러 개나 zip)를 (상대 경로, 내용) 목록으로 푼다. 두 번째 값은 건너뛴 이름."""
    out, skipped, total = [], [], 0
    for name, data in files:
        if name.lower().endswith(".zip"):
            try:
                zf = zipfile.ZipFile(io.BytesIO(data))
            except zipfile.BadZipFile:
                skipped.append(name)
                continue
            infos = zf.infolist()
            if len(infos) > MAX_ITEMS * 2:  # 항목 수부터 본다(작은 항목을 수없이 넣은 압축)
                raise ValueError(f"압축 안 파일이 너무 많습니다. 한 번에 {MAX_ITEMS}개까지 올릴 수 있습니다.")
            for info in infos:
                if info.is_dir() or (info.external_attr >> 16) & 0o170000 == 0o120000:
                    continue  # 폴더와 심볼릭 링크는 건너뛴다
                if info.file_size > 10 * 1024 * 1024 and info.file_size > 200 * max(info.compress_size, 1):
                    raise ValueError(f"{name}: 압축률이 비정상적으로 높은 파일이 있습니다(압축 폭탄 의심).")
                rel = _safe_rel(info.filename)
                total += info.file_size
                if total > MAX_ZIP_TOTAL:
                    raise ValueError("압축을 푼 크기가 300MB를 넘습니다. 나눠서 올려 주세요.")
                if rel is None:
                    continue
                data_ = zf.read(info)
                if len(data_) != info.file_size:  # 적힌 크기와 실제가 다르면 거부
                    raise ValueError(f"{name}: 압축 파일이 손상됐습니다.")
                out.append((rel, data_))
        else:
            rel = _safe_rel(name)
            if rel:
                out.append((rel, data))
    if len(out) > MAX_ITEMS:
        raise ValueError(f"한 번에 {MAX_ITEMS}개까지 올릴 수 있습니다.")
    return out, skipped


def _atomic_json(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class ImportQueue:
    """묶음 저장과 상태 관리. 처리 함수는 바깥(IntakeApp)에서 넘긴다."""

    def __init__(self, raw_root: Path, tz):
        self.root = raw_root / "import"
        self.tz = tz
        self._lock = threading.RLock()
        self._wake = threading.Event()

    # --- 묶음 ---
    def add(self, username: str, project: str, entries: list[tuple[str, bytes]]) -> dict:
        now = datetime.now(self.tz)
        bid = now.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
        base = self.root / bid
        items = []
        for rel, data in entries:
            dst = base / "files" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
            is_note = PurePosixPath(rel).suffix.lower() in NOTE_EXT
            items.append({"rel": rel, "status": "pending" if is_note else "skipped",
                          "note": "" if is_note else "노트가 아닌 파일(원본에만 보관)"})
        base.mkdir(parents=True, exist_ok=True)
        state = {"id": bid, "user": username, "project": project, "created": now.isoformat(timespec="seconds"),
                 "items": items}
        _atomic_json(base / "state.json", state)
        self._wake.set()
        return state

    def batches(self) -> list[dict]:
        if not self.root.exists():
            return []
        out = []
        for p in sorted(self.root.glob("*/state.json"), reverse=True):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except ValueError:
                continue
        return out

    def _save(self, state: dict) -> None:
        _atomic_json(self.root / state["id"] / "state.json", state)

    def retry(self, bid: str) -> int:
        with self._lock:
            path = self.root / bid / "state.json"
            if not re.fullmatch(r"[\w-]+", bid) or not path.exists():
                return 0
            state = json.loads(path.read_text(encoding="utf-8"))
            n = 0
            for it in state["items"]:
                if it["status"] == "held":
                    it["status"], it["note"] = "pending", ""
                    n += 1
            self._save(state)
        self._wake.set()
        return n

    def source(self, bid: str, rel: str) -> Path:
        return self.root / bid / "files" / rel

    # --- 처리 ---
    def run_pending(self, handle, limit: int | None = None) -> int:
        """대기 항목을 처리한다. handle(state, item)은 item을 고쳐 돌려준다.
        AI가 응답하지 않으면(handle이 held를 돌려주면) 그 묶음의 나머지도 이번 차례엔 건너뛴다."""
        done = 0
        for state in self.batches():
            stop = False
            for it in state["items"]:
                if it["status"] != "pending":
                    continue
                if limit is not None and done >= limit:
                    return done
                with self._lock:
                    handle(state, it)
                    self._save(state)
                done += 1
                if it["status"] == "held":
                    stop = True
                    for rest in state["items"]:
                        if rest["status"] == "pending":
                            rest["status"], rest["note"] = "held", "AI 응답이 없어 보류"
                    with self._lock:
                        self._save(state)
                    break
            if stop:
                continue
        return done

    def worker(self, handle, gone: threading.Event | None = None) -> threading.Thread:
        def loop():
            while not (gone and gone.is_set()):
                self._wake.wait(timeout=60)
                self._wake.clear()
                if gone and gone.is_set():
                    return
                try:
                    self.run_pending(handle)
                except Exception as e:  # noqa: BLE001 일꾼은 죽지 않는다
                    print(f"이관 처리 오류: {type(e).__name__}", flush=True)

        t = threading.Thread(target=loop, name="note-import", daemon=True)
        t.start()
        self._wake.set()
        return t
