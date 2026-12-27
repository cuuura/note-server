"""AI가 저장한 횟수와 서버가 거부한 횟수를 날마다 센다. 규정을 고친 뒤 거부가 늘었는지 보려고 둔다.

횟수와 거부 까닭의 이름만 적는다. 노트 제목·내용·회원은 적지 않는다. 세지 못해도 저장은 그대로 된다.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections import Counter
from pathlib import Path

KEEP = 90 * 86400
OK, REFUSED = "ok", "refused"


class SaveCount:
    def __init__(self, folder: Path):
        self.path = folder / "saves.sqlite3"

    def _db(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=2)
        db.execute("create table if not exists saves (day integer, what text, n integer not null, primary key (day, what))")
        return db

    def count(self, out: dict) -> None:
        """도구 결과 하나를 센다. 거부면 까닭마다 하나씩 더한다."""
        try:
            names = [OK]
            if out.get("ok") is False:
                names = [REFUSED, *sorted({f"why:{p.get('error', '')}" for p in out.get("problems") or [out]})]
            day = int(time.time() // 86400)
            db = self._db()
            try:
                with db:
                    db.executemany("insert into saves values (?,?,1) on conflict (day, what) do update set n = n + 1",
                                   [(day, n) for n in names])
                    db.execute("delete from saves where day < ?", (day - KEEP // 86400,))
            finally:
                db.close()
        except Exception:  # noqa: BLE001 - 세는 일 때문에 저장이 실패하면 안 된다
            logging.getLogger(__name__).warning("저장 횟수를 적지 못했습니다", exc_info=True)

    def week(self, now: float | None = None) -> tuple[int, int, list[str]]:
        """지난 7일의 (저장, 거부, 많은 까닭 셋)."""
        since = int((now or time.time()) // 86400) - 6
        try:
            db = self._db()
            try:
                c = Counter({w: n for w, n in db.execute("select what, sum(n) from saves where day >= ? group by what", (since,))})
            finally:
                db.close()
        except sqlite3.Error:
            return 0, 0, []
        why = [f"{w[4:]} {n}번" for w, n in c.most_common() if w.startswith("why:")][:3]
        return c[OK], c[REFUSED], why
