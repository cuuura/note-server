"""녹음 듣기(/collect/audio). 원본 폴더의 녹음을 시간대별 글과 함께 노트 화면에 준다.

- 사람(검토자) 계정이 자기 공간의 녹음만. '비밀 노트 열 때 인증'을 켰으면 녹음도 인증한 뒤에만 듣는다.
- 글은 원본이 아니라 수집함 노트에 있는 가린 글에서 가져온다. 소리는 가리지 않는다.
- 휴대폰 스크립트가 있으면 거기 적힌 시각을 쓴다. 없으면 받아쓴 조각(35~55초) 안에서 말이 끊기는 곳으로 문장 시각을 어림한다.
- 브라우저가 못 트는 형식(AMR 등)은 처음 들을 때 m4a로 바꿔 원본 옆(.listen)에 둔다.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
from bisect import bisect_right
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

from ..core.errors import NoteError
from ..core.schema import INBOX
from ..core.textfile import AUDIO_EXT
from . import stt
from .secrets import _atomic_json
from .workshop import _locked

_RID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
_SECTION = re.compile(r"^## (녹음 받아쓰기|첨부): ([^\n]+)\n(.*?)(?=^## |\Z)", re.M | re.S)
_LINKED = re.compile(r"\[\[(?:[^\]|\n]*\|)?([^\]|\n]+)\]\]")  # 가린 값의 비밀 노트 링크. 자리표시자(<PASSWORD-1>)만 남긴다
_FENCED = re.compile(r"^(~{3,})text\n(.*?)\n\1$", re.M | re.S)
_T = r"(?:(\d{1,2}):)?(\d{1,3}):([0-5]\d)"
# '나  (00:01)', '화자 1 00:01', '00:01'만 있는 줄. 이름이 있으면 괄호나 '화자'가 있어야 한다('회의는 10:30'은 말이다)
_HEAD = re.compile(rf"\s*(?:(?P<who>\S.{{0,60}}?)\s*[\[(]{_T}[\])]|(?P<who2>(?:화자|참석자|발신자|수신자|speaker)\s*\d*)\s*:?\s+{_T}|[\[(]?{_T}[\])]?)\s*", re.I)
_LEAD = re.compile(rf"\s*(?:\[{_T}\]|\({_T}\)|{_T}(?=\s))\s*(?P<rest>\S.*)")
_WIN = 0.2  # 초. stt._levels의 칸
_LINE = 28  # 어림한 줄 하나의 최소 글자 수('네, 네.'만 있는 줄이 이어지지 않게)
_MIME = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".aac": "audio/aac", ".ogg": "audio/ogg", ".oga": "audio/ogg",
         ".opus": "audio/ogg", ".flac": "audio/flac"}
_PLAYS = {"aac", "mp3", "opus", "vorbis", "flac", "pcm_s16le", "pcm_u8", "pcm_s24le", "pcm_f32le"}
_convert = threading.Lock()  # 한 번에 하나만 바꾼다


def _sec(text: str, last: bool) -> int:
    h, m, sec = re.findall(_T, text)[-1 if last else 0]
    return int(h or 0) * 3600 + int(m) * 60 + int(sec)


def timed_lines(text: str, length: float) -> list[dict]:
    """시각이 적힌 스크립트를 [{t, who, text}]로. 시각이 없는 글이면 빈 목록."""
    out: list[dict] = []
    for ln in text.splitlines():
        head = _HEAD.fullmatch(ln)
        m = head or _LEAD.fullmatch(ln)
        t = _sec(ln, last=bool(head)) if m else None
        # 거꾸로 가거나 녹음보다 뒤인 시각은 말 속의 시각이다
        if t is not None and t <= length + 2 and (not out or t >= out[-1]["t"]):
            who = (head["who"] or head["who2"] or "") if head else ""
            out.append({"t": t, "who": who.replace("#", "").strip(" :"), "text": "" if head else m["rest"].strip()})
        elif ln.strip():
            if not out:
                out.append({"t": 0, "who": "", "text": "", "loose": True})
            out[-1]["text"] = f'{out[-1]["text"]} {ln.strip()}'.strip()
    if not any(not x.pop("loose", False) for x in out):
        return []
    return [x for x in out if x["text"]]


def _sentences(text: str) -> list[str]:
    out = [""]
    for s in re.split(r"(?<=[.?!…])\s+", text.strip()):
        if len(out[-1]) >= _LINE:
            out.append("")
        out[-1] = f"{out[-1]} {s}".strip()
    if len(out) > 1 and len(out[-1]) < _LINE // 2:
        last = out.pop()
        out[-1] += " " + last
    return out


def guess_lines(heard: str, levels: list[float], length: float) -> list[dict]:
    """받아쓴 글의 조각 시각과 소리 크기로 문장마다 시각을 어림한다. 말한 시간이 글자 수에 비례한다고 보고, 가까운 쉼에 맞춘다."""
    parts = timed_lines(heard, length)
    loud = sorted(levels)[int(len(levels) * 0.9)] if levels else 0
    talk = [v > max(stt._QUIET / 2, loud * 0.12) for v in levels]
    out = []
    for i, p in enumerate(parts):
        lines = _sentences(p["text"])
        a = int(p["t"] / _WIN)
        b = min(int((parts[i + 1]["t"] if i + 1 < len(parts) else length) / _WIN), len(talk))
        spoken = [k for k in range(a, b) if talk[k]]
        starts = [k for k in spoken if k > a + 1 and not talk[k - 1] and not talk[k - 2]]  # 0.4초 넘게 쉬고 다시 말한 곳
        total, done = sum(map(len, lines)) or 1, 0
        for n, line in enumerate(lines):
            t = float(p["t"])
            if n and spoken:
                k = spoken[min(len(spoken) - 1, len(spoken) * done // total)]
                near = min(starts, key=lambda s: abs(s - k), default=k)
                t = (near if abs(near - k) <= 2 / _WIN else k) * _WIN
            elif n:
                t += (length - t if b <= a else (b - a) * _WIN) * done / total
            out.append({"t": round(max(t, out[-1]["t"] if out else 0), 1), "who": "", "text": line})
            done += len(line)
    return out


def with_diffs(lines: list[dict], heard: str) -> list[dict]:
    """줄마다 parts: 글 조각은 문자열, 받아쓰기와 다른 곳은 {"a": 스크립트, "b": 받아쓴 말}."""
    text, at = "", []
    for x in lines:
        at.append(len(text))
        text += x["text"] + "\n"
    cuts: dict[int, list] = {}
    for s, e, said in stt.spans(text, heard) if heard else []:
        i = bisect_right(at, s) - 1
        end = len(lines[i]["text"])
        cuts.setdefault(i, []).append((min(s - at[i], end), min(e - at[i], end), said))
    out = []
    for i, x in enumerate(lines):
        parts, pos = [], 0
        for s, e, said in cuts.get(i, []):
            if s > pos:
                parts.append(x["text"][pos:s])
            parts.append({"a": x["text"][s:e], "b": said if len(said) <= 60 else said[:60] + "…"})
            pos = max(pos, e)
        parts.append(x["text"][pos:])
        out.append({"t": x["t"], "who": x["who"], "parts": [p for p in parts if p]})
    return out


def _probe(path: Path) -> tuple[float, bool]:
    """(길이 초, 브라우저가 그대로 틀 수 있는지)"""
    import av

    try:
        with av.open(str(path)) as c:
            if not c.streams.audio:
                raise stt.BadAudio("소리가 없는 파일")
            st = c.streams.audio[0]
            length = float(st.duration * st.time_base) if st.duration else (c.duration or 0) / 1_000_000
            return length, st.codec_context.name in _PLAYS and not c.streams.video
    except (av.error.FFmpegError, OSError, ValueError) as e:
        raise stt.BadAudio(f"녹음을 열 수 없음({type(e).__name__})") from e


def _to_m4a(src: Path, dst: Path) -> None:
    import av

    tmp = dst.with_name(f".{secrets.token_hex(4)}.m4a")
    try:
        with av.open(str(src)) as c, av.open(str(tmp), "w", format="mp4", options={"movflags": "+faststart"}) as o:
            st = o.add_stream("aac", rate=24000, layout="mono")
            st.codec_context.bit_rate = 48000
            rs = av.AudioResampler(format="fltp", layout="mono", rate=24000, frame_size=1024)
            for f in c.decode(c.streams.audio[0]):
                f.pts = None
                for r in rs.resample(f):
                    o.mux(st.encode(r))
            for r in rs.resample(None):
                o.mux(st.encode(r))
            o.mux(st.encode(None))
        os.replace(tmp, dst)
    except (av.error.FFmpegError, OSError, ValueError) as e:
        raise stt.BadAudio(f"녹음을 바꿀 수 없음({type(e).__name__})") from e
    finally:
        tmp.unlink(missing_ok=True)


def _loudness(path: Path) -> list[float]:
    """0.2초마다 소리 크기. 긴 녹음도 메모리에 다 올리지 않는다."""
    out: list[float] = []
    for pcm in stt.pcm(path):
        out += stt._levels(pcm)
    return out


class ListenDesk:
    """IntakeApp에 섞어 쓴다(self.vault, self.raw, self._ws_user)."""

    def _listen_source(self, ref: str) -> tuple[Path, list[Path], str]:
        """(원본 폴더, 녹음들, 노트 본문). 수집함 노트의 raw가 가리키는 폴더만 연다."""
        data = self.vault.read(self.vault.path_of_ref(ref))
        rid = str(data.get("properties", {}).get("raw") or "")
        if not data["path"].startswith(INBOX + "/") or not _RID.fullmatch(rid):
            raise NoteError("not_found", "녹음이 있는 노트가 아니에요.")
        d = self.raw / rid[:4] / rid[4:6] / rid
        files = sorted(p for p in d.iterdir() if p.is_file() and not p.is_symlink() and not p.name.startswith(".")
                       and p.suffix.lower() in AUDIO_EXT) if d.is_dir() else []
        if not files:
            raise NoteError("not_found", "서버에 원본 녹음이 없어요.")
        return d, files, data["body"]

    @staticmethod
    def _listen_texts(d: Path, files: list[Path], body: str) -> list[tuple[str, str, str]]:
        """녹음마다 (보일 이름, 휴대폰 스크립트, 받아쓴 글). 노트의 이름은 가려져 있을 수 있어 순서로도 맞춘다."""
        got: dict[str, list[tuple[str, str]]] = {"녹음 받아쓰기": [], "첨부": []}
        for m in _SECTION.finditer(body):
            if f := _FENCED.search(m[3]):
                got[m[1]].append((_LINKED.sub(r"\1", m[2]).strip(), _LINKED.sub(r"\1", f[2])))
        heard, scripts = got["녹음 받아쓰기"], [x for x in got["첨부"] if len(x[1]) >= 10]
        done = sorted((p for p in files if (d / (p.name + stt.SUFFIX)).is_file()), key=lambda p: p.name + stt.SUFFIX)
        by_name = {n: i for i, (n, _) in enumerate(heard)}
        of = {p: by_name[p.name] for p in files if p.name in by_name}
        if len(done) == len(heard):
            for i, p in enumerate(done):
                of.setdefault(p, i)
        pair = {j: i for i, j in stt.pairs(scripts, heard)}
        used, out = set(pair.values()), []
        for p in files:
            h = of.get(p)
            s = pair.get(h) if h is not None else None
            if s is None and h is None:  # 아직 받아쓰지 않았다: 이름이 같은 스크립트, 하나씩뿐이면 그것
                s = next((i for i, (n, _) in enumerate(scripts) if i not in used and stt._name_key(n) == stt._name_key(p.name)),
                         0 if len(files) == len(scripts) == 1 else None)
            out.append((heard[h][0] if h is not None else p.stem if len(files) > 1 else "",
                        scripts[s][1] if s is not None else "", heard[h][1] if h is not None else ""))
        return out

    def _listen_file(self, d: Path, src: Path) -> tuple[Path, float]:
        """틀 수 있는 파일과 길이. 브라우저가 못 트는 형식이면 바꾼 것을 만들어 둔다."""
        length, ok = _probe(src)
        if ok:
            return src, length
        dst = d / ".listen" / (src.name + ".m4a")
        with _convert:
            if not dst.is_file():
                dst.parent.mkdir(exist_ok=True)
                _to_m4a(src, dst)
        return dst, _probe(dst)[0]

    def _levels_of(self, d: Path, src: Path) -> list[float]:
        p = d / ".listen" / (src.name + ".levels.json")
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        got = [round(v) for v in _loudness(src)]
        p.parent.mkdir(exist_ok=True)
        _atomic_json(p, got)
        return got

    def listen_info(self, ref: str) -> list[dict]:
        d, files, body = self._listen_source(ref)
        out = []
        for i, (p, (name, script, heard)) in enumerate(zip(files, self._listen_texts(d, files, body))):
            row: dict = {"i": i, "name": name}
            try:
                _, length = self._listen_file(d, p)
                lines, guess = timed_lines(script, length), False
                if lines:
                    lines = with_diffs(lines, heard)
                elif heard:
                    lines, guess = with_diffs(guess_lines(heard, self._levels_of(d, p), length), ""), True
                row |= {"length": round(length, 1), "lines": lines, "guess": guess}
            except stt.BadAudio as e:
                print(f"녹음 듣기 실패({d.name}): {e}", flush=True)
                row["error"] = "이 녹음은 열 수 없어요."
            out.append(row)
        return out

    @_locked(json_reply=True)
    async def audio_info(self, request: Request) -> Response:
        h = {"Cache-Control": "no-store"}
        if not self._ws_user(request):
            return JSONResponse({"error": "로그인한 뒤 다시 눌러 주세요."}, status_code=401, headers=h)
        try:
            return JSONResponse({"items": await run_in_threadpool(self.listen_info, request.query_params.get("n", ""))}, headers=h)
        except NoteError as e:
            return JSONResponse({"error": e.message}, status_code=404, headers=h)

    @_locked(json_reply=True)
    async def audio_file(self, request: Request) -> Response:
        if not self._ws_user(request):
            return Response("login required", status_code=401)
        q = request.query_params

        def find() -> Path:
            d, files, _ = self._listen_source(q.get("n", ""))
            i = q.get("i", "")
            if not (i.isascii() and i.isdigit() and int(i) < len(files)):
                raise NoteError("not_found", "녹음이 없어요.")
            return self._listen_file(d, files[int(i)])[0]

        try:
            f = await run_in_threadpool(find)
        except (NoteError, stt.BadAudio):
            return Response("not found", status_code=404)
        return FileResponse(f, media_type=_MIME.get(f.suffix.lower(), "audio/mp4"), headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; sandbox", "Cross-Origin-Resource-Policy": "same-origin"})
