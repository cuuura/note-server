"""수집 페이지. 노트 서버 창구와 따로 도는 컨테이너다(`note-server intake`).

- 원본은 NOTE_RAW_DIR에만 남는다. 볼트에도, AI에게도 가지 않는다.
- 비밀 노트(NOTE_PRIVATE_DIR = 80-private)를 마스킹 사전으로 쓴다. 새로 본 값(비밀번호 포함)은 로컬 AI가 고른
  비밀 노트에 바로 적고, AI가 응답하지 않으면 '미분류'에 적는다. 창구는 이 폴더를 읽기 전용으로만(웹 보기) 마운트한다.
- 가린 사본을 00-inbox에 쓴다. 가린 자리는 비밀 노트 링크다. 에이전트는 이 사본만 읽는다.
- 종류를 '핵심 로직'으로 고르면 볼트에 넣지 않고 80-private에 핵심 로직 노트로 둔다.
- 자동 판단에서 핵심 로직이 나오면 코드 부분만 떼어 핵심 로직 노트로 두고, 나머지 글은 일반 자료로 넣는다
  (떼어 낸 자리는 그 노트 링크). 코드를 못 찾으면 '핵심 로직'이라고 적은 경우만 통째로 보관한다.
  이후 수집물에 그 로직이 다시 나오면 그 부분을 링크로 바꾼다.
- 로그인은 노트 서버 계정 중 검토자(reviewer) 계정. 계정 파일을 창구와 같이 본다.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
import secrets
import shutil
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote
from zoneinfo import ZoneInfo

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route

from ..config import Settings
from ..core import feed
from ..core.errors import NoteError
from ..core.pages import back_to_page
from ..core.note import close_fences, lf, link_targets, same_version, version_hash
from ..core.schema import CHECK, INBOX
from ..core.spaces import SpacePaths, Spaces
from ..core.usage import human, save_raw
from ..core.vault import Vault
from ..gateway.accounts import Accounts
from ..gateway.members import Members, erase_at
from ..gateway.quota import FULL, Quotas
from ..gateway.review import login_page
from ..gateway.viewer import CSS as VIEW_CSS
from ..gateway.viewer import I_CAL, I_CHECK, I_FOLDER, I_GRAPH, I_PLUS, I_SEARCH, ICON
from ..masking.llm import CheckFailed, LocalChecker, ModelError, interactive
from ..masking.mask import code_segments, link, norm
from ..masking.private import KIND_LABEL, PrivateStore
from ..masking.spoken import spoken_value
from ..core.doctext import DOC_EXT, Unreadable, read_document
from ..core.textfile import AUDIO_EXT, read_text
from ..core.upload_guard import request_too_big
from .migrate import ImportQueue, unpack
from . import stt
from .check import ASK, TRIES, CheckDesk
from .listen import ListenDesk
from .secrets import SecretFlow, _atomic_json, _dump, _split
from .sweep import ASK_KO, SecretSweep
from .workshop import SecretWorkshop, _locked, _q

LOGIC_SPLIT_MARK = ".logic-split-v1"
_LOGIC_SOURCE = re.compile(r"^(\S+) 수집 (\S+)$")
COOKIE = "note_collect"  # 예전 수집 전용 로그인(남아 있으면 계속 받아 준다)
SHARED = "note_review"  # 노트 보기·승인·일정과 같은 로그인
MAX_FILE = 5 * 1024 * 1024
MAX_DOC = 30 * 1024 * 1024  # PDF·한글·워드·엑셀
MAX_AUDIO = 100 * 1024 * 1024  # 녹음 파일(통화·회의)은 길어서 따로 둔다
MAX_FILES = 10
QUEUE_TRIES = 3
RAW_USAGE_EVERY = 600  # 관리 화면 사용량에 쓸 원본 폴더 크기를 다시 재는 간격(초)
STT_NOTE = {"waiting": "PC에서 받아쓰는 중. 끝나면 이 노트에 채워짐", "later": "PC가 켜지면 받아써서 이 노트에 채움",
            "failed": "녹음을 받아쓰지 못함", "canceled": "녹음 받아쓰기를 취소함"}
MAX_TOTAL = 200 * 1024 * 1024
MAX_IMPORT = 200 * 1024 * 1024
MAX_IMPORT_FILES = 2000
CODE_EXT = {".sql", ".java", ".js", ".ts", ".py", ".sh", ".c", ".cpp", ".cs", ".kt", ".go", ".php", ".rb", ".pls",
            ".pkb", ".pks", ".prc", ".fnc", ".jsp", ".xml"}
TEXT_EXT = {".txt", ".log", ".md", ".conf", ".cfg", ".ini", ".yaml", ".yml", ".json", ".xml", ".properties",
            ".sql", ".sh", ".csv", ".java", ".js", ".py", ".out", ".err"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"}


_LOGIC_WORD = re.compile(r"핵심\s*로직")
_LOGIC_NAME = re.compile(r"핵심\s*로직\s*[:：]\s*([^\n]{1,60})")


def _sid(accounts: Accounts, request: Request) -> str:
    """같은 계정 파일의 세션이면 창구 로그인(note_review)도 그대로 쓴다."""
    for name in (SHARED, COOKIE):
        sid = request.cookies.get(name, "")
        if sid and accounts.session_user(sid):
            return sid
    return ""


def _csrf(sid: str) -> str:
    return hashlib.sha256(("collect:" + sid).encode()).hexdigest()[:32]


def _safe_name(name: str) -> str:
    name = Path(name or "file").name
    name = re.sub(r"[^\w.\-가-힣 ]+", "_", name).strip(" .") or "file"
    return name[:80]


def masker_asks(masker) -> list[tuple[str, dict]]:
    """무엇인지 몰라 사람이 정할 값: (자리표시자, 판단)."""
    return [(ph, masker.asks[norm(v)]) for ph, (k, v) in masker.mapping.items() if k == "other" and norm(v) in masker.asks]


def _fence(text: str) -> str:
    n = max([3] + [len(m) + 1 for m in re.findall(r"~{3,}", text)])
    return f"{'~' * n}text\n{text.rstrip()}\n{'~' * n}"


def _limit(name: str) -> int:
    ext = Path(name).suffix.lower()
    return MAX_AUDIO if ext in AUDIO_EXT else MAX_DOC if ext in DOC_EXT else MAX_FILE


def _read(name: str, data: bytes) -> tuple[str | None, str]:
    """첨부 하나의 글. (글, 알릴 점) 또는 (None, 못 읽은 까닭)."""
    ext = Path(name).suffix.lower()
    if ext in DOC_EXT:
        try:
            return read_document(data)
        except Unreadable as e:
            return None, str(e)
    if ext in TEXT_EXT or not ext:
        text = read_text(data)
        return (lf(text), "") if text is not None else (None, "글자로 된 파일이 아님")
    return None, "사진의 글자 인식은 아직 지원하지 않음" if ext in IMAGE_EXT else "이 형식은 읽지 못함"


def _is_order(memo: str) -> bool:
    """메모가 정리 지시(짧게 적은 글)인지, 붙여 넣은 자료인지."""
    return len(memo) <= 200 and sum(1 for ln in memo.splitlines() if ln.strip()) <= 3


class _Stopped(Exception):
    """받아쓰는 중에 취소했다."""


# 휴대폰 공유하기로 왔는데 파일을 담지 못한 까닭(서비스 워커 keepShared가 고른다)
_PICK = "급하면 아래 버튼으로 파일을 직접 골라 넣을 수 있어요."
SHARE_NOTE = {
    "open": "공유한 파일 없이 화면만 열렸어요. 녹음 앱에서 한 번 더 공유해 주세요. " + _PICK,
    "big": f"공유한 파일이 너무 커서 받지 못했어요(녹음은 100MB, 문서는 30MB, 다른 파일은 5MB, 모두 {MAX_FILES}개까지).",
    "empty": f"공유는 됐지만 브라우저가 파일을 넘겨주지 않았어요. {_PICK}",
    "zero": f"공유한 파일 가운데 내용이 비어서 온 것이 있어 담지 못했어요. {_PICK}",
    "full": "저장 공간이 모자라 공유한 파일을 담지 못했어요.",
    "error": f"공유한 파일을 읽지 못했어요. 한 번 더 공유해 주세요. {_PICK}",
}
SHARED_TEXT = "공유한 글.txt"  # 공유한 긴 글. 저장 공간이 다 차도 글로 보고 받는다
HELD_TTL = 3600  # 서버가 직접 받은 공유 파일을 '넣기'를 누를 때까지 두는 시간
_HELD_ID = re.compile(r"[0-9a-f]{16}")
_TYPE_EXT = {"audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/m4a": ".m4a", "audio/mp4a-latm": ".m4a",
             "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/aac": ".aac", "audio/amr": ".amr",
             "audio/3gpp": ".3ga", "audio/ogg": ".ogg", "audio/flac": ".flac", "text/plain": ".txt"}


async def _drop_nul(stream, boundary: bytes):
    """삼성 인터넷은 공유 파일 뒤 구분선 앞에 0바이트를 하나 더 넣는다(CRLF 0 --구분선). 그러면 파일의 끝을 못 찾아
    모두 사라지므로 그 0만 뺀다. 조각 사이에 걸린 것도 찾게 끝부분을 조금 남겨 둔다."""
    bad = b"\r\n\0--" + boundary
    buf = b""
    async for chunk in stream:
        buf = (buf + chunk).replace(bad, b"\r\n--" + boundary)
        keep = len(bad) - 1
        if len(buf) > keep:
            yield buf[:-keep]
            buf = buf[-keep:]
    if buf:
        yield buf


def _browser(ua: str) -> str:
    m = re.search(r"SamsungBrowser/(\d+)", ua)
    if m:
        return f" (지금 삼성 인터넷 {m[1]})"
    m = re.search(r"Chrome/(\d+)", ua)
    return f" (지금 Chrome {m[1]})" if m else ""


class IntakeApp(SecretWorkshop, CheckDesk, ListenDesk):
    """공간 하나의 수집 처리. 여러 공간은 IntakeRouter가 로그인한 계정의 공간으로 나눠 보낸다."""

    def __init__(self, settings: Settings, vault: Vault | None = None, accounts: Accounts | None = None,
                 paths: SpacePaths | None = None):
        paths = paths or SpacePaths(settings.default_space, settings.vault, settings.index_path,
                                    settings.private_dir, settings.raw_dir, settings.secret_hashes)
        if not (paths.raw and paths.private):
            raise ValueError("intake에는 NOTE_RAW_DIR과 NOTE_PRIVATE_DIR(다른 공간은 NOTE_SPACES_PRIVATE_DIR·"
                             "NOTE_SPACES_RAW_DIR)이 필요합니다.")
        self.settings = settings
        self.space = paths.name
        self.tz = ZoneInfo(settings.tz)
        self.vault = vault or Vault(paths.vault, paths.index, git=settings.git, tz=settings.tz,
                                    mask_allow=settings.mask_allow)
        self.accounts = accounts or Accounts(settings.auth_db)
        self.quotas = Quotas(self.accounts, Spaces(settings))
        for d in (paths.private, paths.raw):
            d.mkdir(parents=True, exist_ok=True)
        if paths.secret_hashes:
            paths.secret_hashes.parent.mkdir(parents=True, exist_ok=True)
        self.private = PrivateStore(paths.private, paths.secret_hashes, self.tz)
        self.raw = paths.raw
        self.secure = settings.public_url.startswith("https://")
        from ..gateway.passkey import rp_of

        self.pk_origin = (rp_of(settings.public_url) or ("", ""))[1]  # 패스키 로그인은 창구(/review/passkey)가 처리
        self.private.export_hashes()
        self._checker = (LocalChecker(settings.llm_url, settings.llm_model, settings.llm_timeout)
                        if settings.llm_url and settings.llm_model else None)
        self.queue = ImportQueue(self.raw, self.tz)
        self._submit_lock = threading.Lock()
        self._queue_on = False  # 일꾼이 돌 때만 대기열에 넣는다(아니면 그 자리에서 처리)
        self._queue_kick = threading.Event()
        self.gone = threading.Event()  # 나간 회원의 공간을 지우기 전에 켠다. 일꾼이 하던 일을 마치고 멈춘다
        self._workers: list[threading.Thread] = []
        self._held_lock = threading.Lock()
        self._share_last: dict[str, str] = {}  # 계정마다 마지막 공유가 서버에 어떻게 왔는지(메모리에만)
        self._queue_now = ""  # 지금 처리 중인 것
        self._queue_lock = threading.Lock()  # 대기열·받아쓰기 목록을 바꿀 때(취소와 일꾼이 부딪히지 않게)
        self._stt_last = ""  # 받아쓰기가 끝나 노트에 쓰는 중인 것(이때는 취소하지 않는다)
        self._stt_kick = threading.Event()
        self._check_kick = threading.Event()
        self._run_lock, self._again_lock = threading.Lock(), threading.Lock()  # 내 Claude로 정리한 기록, 다시 맡기기
        self.stt_error = ""  # 받아쓰기가 밀린 까닭(알림 화면에 보인다)
        # 공간 설정의 필터 정책(관리 화면에서 바꿈)을 따른다
        self.flow = SecretFlow(self.private, self.vault, self.raw, self._checker, settings.mask_allow, self.tz,
                               self.vault.profile)
        self.sweep = SecretSweep(self.flow, self._swept)
        # WebDAV가 80-private를 볼트 안에 겹쳐 보여 줄 자리. 창구에서는 빈 폴더로 보인다.
        try:
            (self.vault.root / "80-private").mkdir(exist_ok=True)
        except OSError:
            pass

    @property
    def checker(self) -> LocalChecker | None:
        return self._checker

    @checker.setter
    def checker(self, value: LocalChecker | None) -> None:
        self._checker = value
        if hasattr(self, "flow"):
            self.flow.checker = value

    # --- 화면 ---
    def _page(self, body: str, status: int = 200, sid: str = "", title: str = "새로 넣기",
              styles_self: bool = False) -> HTMLResponse:
        """노트 보기와 같은 화면 틀(위 메뉴, 휴대폰 아래 탭)."""
        user = self.accounts.session_user(sid) if sid else None
        top = mh = tabs = ""
        here = "" if title == "비밀 작업실" else ' aria-current="page"'
        if user:
            out = (f'<form method="post" action="/collect/logout"><input type="hidden" name="csrf" value="{_csrf(sid)}">'
                   '<button class="linkbtn">로그아웃</button></form>')
            top = (f'<header class="top"><a class="brand" href="/notes">{ICON}<span>NeuroNote</span></a>'
                   f'<form class="search" role="search" method="get" action="/notes">{I_SEARCH}'
                   '<input class="si" type="search" name="q" placeholder="노트 검색" aria-label="노트 검색" data-key="Ctrl+K"></form>'
                   '<nav class="topnav" aria-label="메뉴"><a href="/notes" data-key="Alt+N">노트</a><a href="/notes/graph" data-key="Alt+G">그래프</a>'
                   '<a href="/schedule" data-key="Alt+S">일정</a><a href="/notes/lint" data-key="Alt+L">점검</a><a href="/review" data-key="Alt+R">승인</a>'
                   f'<a class="newbtn{" on" if here else ""}" href="/collect"{here} data-key="Ctrl+Space">{I_PLUS}새로 넣기</a>'
                   f'<a class="avatar" href="/notes/settings" title="{html.escape(user.username)} · 설정" data-key="Alt+Comma">{html.escape(user.username[:1].upper())}</a>'
                   f'{out}</nav></header>')
            mh = (f'<header class="mhead"><a href="/notes" aria-label="노트 첫 화면">{ICON}</a>'
                  f'<div class="mt"><small>NeuroNote</small><b>{html.escape(title)}</b></div>{out}</header>')
            tabs = ('<nav class="tabs" aria-label="주 메뉴">'
                    + "".join(f'<a href="{h}">{i}{t}</a>' for h, i, t in (
                        ("/notes", I_FOLDER, "노트"), ("/notes?s=1", I_SEARCH, "검색"), ("/notes/graph", I_GRAPH, "그래프"),
                        ("/schedule", I_CAL, "일정"), ("/review", I_CHECK, "승인")))
                    + "</nav>")
        return HTMLResponse(f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>{html.escape(title)} · NeuroNote</title>
<meta name="theme-color" content="#2f5d50"><link rel="icon" href="/notes/icon.svg"><style>{VIEW_CSS}</style></head>
<body>{top}{mh}<div class="wrap"><main><div class="inner">{body}</div></main></div>{tabs}
<div class="busy" hidden role="status" aria-live="polite"><div class="bx"><span class="spin" aria-hidden="true"></span>
<b class="bt">넣는 중이에요</b><p class="bm">민감한 값을 찾아 가리고 있어요. 로컬 AI가 확인하는 동안 1~2분 걸릴 수 있어요.</p>
<p class="bs"></p></div></div><script src="/notes/app.js" defer></script><script src="/collect/collect.js" defer></script></body></html>""",
                            status_code=status, headers={
            "X-Frame-Options": "DENY", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src " + ("'self' " if styles_self else "")
                                       + "'unsafe-inline'; form-action 'self'; img-src 'self' blob: data:; "
                                       "script-src 'self'; connect-src 'self'",
        })

    async def script(self, request: Request) -> Response:
        return Response(COLLECT_JS, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    def _login(self, error: str = "", status: int = 200) -> Response:
        if not self.accounts.has_users():  # 새로 설치한 서버: 창구의 첫 관리자 만들기로
            return RedirectResponse("/setup", status_code=303)
        return login_page("새로 넣기(수집)", "/collect/login", error=error, status=status, next_="/collect",
                          passkey=self.pk_origin, apply=Members(self.accounts, Spaces(self.settings)).apply_on)

    def _desk_csrf(self, request: Request) -> str:
        return _csrf(_sid(self.accounts, request))

    def _user(self, request: Request):
        sid = _sid(self.accounts, request)
        return self.accounts.session_user(sid) if sid else None

    def form_html(self, sid: str, *, popup: bool = False) -> str:
        """새로 넣기 입력 칸. 수집 페이지와 어느 화면에서나 뜨는 팝업이 같이 쓴다."""
        projects = [p["title"] for p in self.vault.index.list(type="project")]
        opts = '<option value="">프로젝트 고르지 않음</option>' + "".join(
            f'<option>{html.escape(t)}</option>' for t in projects)
        user = self.accounts.session_user(sid)
        chips, memo = "", []
        for d, m in self._held(user.username) if user and not popup else ():
            if not m["name"]:  # 공유한 짧은 글은 메모 칸에 한 번 담고 지운다
                memo.append((d / "data").read_text(encoding="utf-8"))
                shutil.rmtree(d, ignore_errors=True)
                continue
            size = f"{m['size'] / 1048576:.1f}MB" if m["size"] >= 1048576 else f"{max(1, round(m['size'] / 1024))}KB"
            nm = html.escape(m["name"])
            chips += (f'<li><input type="hidden" name="held" value="{d.name}"><span class="fi">{html.escape(Path(m["name"]).suffix[1:5])}</span>'
                      f'<span class="nm">{nm}</span><span class="sz">{size}</span>'
                      f'<button type="button" aria-label="{nm} 빼기">×</button></li>')
        full = self.quotas.room(self.space, exact=False).level == FULL
        note = ('<div class="nospace" role="status"><b>저장 공간이 가득 찼어요</b>글은 넣을 수 있지만 파일은 넣을 수 없어요. '
                '관리자에게 한도를 늘려 달라고 해 주세요.</div>' if full else "")
        return f"""<form class="form cform" method="post" action="/collect" enctype="multipart/form-data"{" data-popup" if popup else ""}{' data-full="1"' if full else ""}>{note}
<input type="hidden" name="csrf" value="{_csrf(sid)}">
<div class="cbox"><label for="memo" class="sr">메모와 지시</label>
<textarea id="memo" name="memo" rows="7" placeholder="메모·로그·설정을 적거나 붙여 넣고, 무엇을 남길지 한 줄 적어 주세요.&#10;예: A사 DB 이관 중 문자셋 오류 해결 과정, 장애 노트로">{html.escape(chr(10).join(memo))}</textarea>
<ul class="chips"></ul><ul class="chips held">{chips}</ul>
<div class="cbar"><label class="attach" title="파일·사진 넣기" data-key="Ctrl+Alt+U">{I_PLUS}<input class="fpick" type="file" name="files" multiple{" disabled" if full else ""}></label>
<span class="chint">파일·사진은 + 버튼, 붙여넣기, 끌어놓기로 넣어요 (최대 {MAX_FILES}개, 각 5MB, 문서는 30MB, 녹음은 100MB)</span>
<select name="project" aria-label="프로젝트">{opts}</select></div></div>
<details class="adv"><summary>고급</summary>
<label>종류 <small>보통은 자동으로 판단해요</small></label><div class="kinds k3">
<label><input type="radio" name="kind" value="auto" checked><span><b>자동</b><span>로컬 AI가 정해요. 핵심 로직은 코드만 떼어 보관해요</span></span></label>
<label><input type="radio" name="kind" value="note"><span><b>일반 자료</b><span>수집함으로 들어가 노트로 정리돼요</span></span></label>
<label><input type="radio" name="kind" value="logic"><span><b>핵심 로직</b><span>통째로 비밀 노트로만 보관, AI에게 안 보여요</span></span></label></div>
<label for="lt">핵심 로직 이름 <small>비워 두면 자동으로 붙여요. 예: A사 로그인 로직</small></label><input id="lt" name="logic_title">
</details>
<div class="cact"><p class="cerr" role="alert" hidden></p><button class="go" data-key="Ctrl+Enter">넣기</button></div></form>"""

    def _form(self, sid: str, notice: str = "") -> HTMLResponse:
        return self._page(f"""<div class="phead"><h1 class="title">새로 넣기</h1></div>
<p class="lead">메모·로그·문서(PDF·한글·워드·엑셀)·사진을 넣으면 수집함에 들어가요. 원본은 서버에만 남고, AI는 민감한 값을 가린 사본만 봐요.
휴대폰에서는 녹음 앱 등의 공유하기에서 NeuroNote를 골라도 돼요. 어느 화면에서나 <kbd>Ctrl</kbd>+<kbd>Space</kbd>로 바로 넣을 수 있어요.</p>{notice}
{self.form_html(sid)}
<p class="foot"><a href="/alerts#put">처리 상황(알림) →</a> · <a href="/collect/import">기존 노트 이관 →</a> · <a href="/collect/secret">비밀 작업실(비밀 노트 고치기) →</a></p>""", sid=sid)

    async def form_part(self, request: Request) -> Response:
        """팝업용 입력 칸(HTML 조각)."""
        if not self._user(request):
            return PlainTextResponse("login required", status_code=401)
        return HTMLResponse(self.form_html(_sid(self.accounts, request), popup=True),
                            headers={"Cache-Control": "no-store"})

    # --- 라우트 ---
    async def index(self, request: Request) -> Response:
        if not self._user(request):
            return self._login("공유한 파일은 로그인한 기기에서만 받아요. 로그인한 뒤 한 번 더 공유해 주세요."
                               if request.query_params.get("share") == "login" else "")
        notice = ""
        why = SHARE_NOTE.get(request.query_params.get("share", ""))
        if why:
            if request.query_params["share"] == "empty" and re.search(r"Chrome/153\.", request.headers.get("user-agent", "")):
                why += " Chrome 153에 있는 오류예요. Play 스토어에서 Chrome을 업데이트해 주세요."
            # 마지막 기록이 있으면 파일이 서버까지 왔는지 화면 캡처만으로 알 수 있다
            last = self._share_last.get(self._user(request).username, "서버에 온 파일 없음")
            notice = (f'<p class="flash err">{why}{_browser(request.headers.get("user-agent", ""))}'
                      f'<br><span class="meta">마지막 공유 기록: {last}</span></p>')
        return self._form(_sid(self.accounts, request), notice)

    def _share_owner(self, request: Request):
        """공유를 받을 계정: 로그인한 사람, 아니면 이 기기에서 전에 로그인한 사람(담아 두기만 하고 보려면 로그인해야 한다).
        쿠키가 SameSite=Lax라 다른 사이트가 보낸 것은 주인이 없다."""
        if request.headers.get("sec-fetch-site", "none") not in ("none", "same-origin"):
            return None
        user = self._user(request)
        if not user:
            from ..gateway.accounts import DEVICE_COOKIE

            user = self.accounts.device_user(request.cookies.get(DEVICE_COOKIE, ""))
        return user if user and user.reviewer and not user.disabled else None

    async def shared(self, request: Request) -> Response:
        """휴대폰 공유하기(manifest의 share_target). 크롬은 서비스 워커가 기기에서 받아 새로 넣기 칸에 담는다.
        삼성 인터넷은 서비스 워커가 공유 파일을 못 읽어 서버가 바로 받는다. 어느 쪽이든 '넣기'를 눌러야 들어간다."""
        def go(why: str = "") -> Response:
            return RedirectResponse("/collect" + (f"?share={why}" if why else ""), status_code=303)

        user = self._share_owner(request)
        if request.method == "GET":
            # 앱이 공유 주소로 다시 열린 것(파일은 따라오지 않는다). 먼저 받아 둔 파일이 있으면 그대로 보여 준다
            return go("" if user and self._held(user.username) else "open")
        if not user:
            return go("login")
        now = datetime.now(self.tz).strftime("%H:%M")
        self._share_last[user.username] = f"{now} 받는 중 끊김"
        if request_too_big(request.headers, MAX_TOTAL + 2 * 1024 * 1024):
            self._share_last[user.username] = f"{now} 너무 크거나 크기를 알 수 없음"
            return go("big")
        m = re.search(r'boundary="?([^";]+)', request.headers.get("content-type", ""))
        if not m:
            return go("empty")
        try:
            form = await MultiPartParser(request.headers, _drop_nul(request.stream(), m[1].strip().encode("latin-1")),
                                         max_files=MAX_FILES, max_part_size=MAX_FILE).parse()
        except MultiPartException:
            self._share_last[user.username] = f"{now} 형식을 읽지 못함"
            return go("error")
        got, why = [], ""
        for f in form.getlist("files"):
            if not getattr(f, "filename", "") and not getattr(f, "size", 0):
                continue
            name = _safe_name(f.filename or "공유한 파일")
            if not re.search(r"\.[A-Za-z0-9]{2,5}$", name):
                name += _TYPE_EXT.get((f.content_type or "").split(";")[0].strip().lower(), "")
            data = await f.read()
            if not data:
                why = "zero"
            elif len(data) > _limit(name):
                why = "big"
            else:
                got.append((name, data))
        self._share_last[user.username] = f"{now} 파일 {len(got)}개 받음(크기 {request.headers['content-length']})"
        texts = list(dict.fromkeys(t for k in ("title", "text", "url") if (t := str(form.get(k) or "").strip())))
        text = "\n".join(texts)
        if len(text) > 300:
            got.append((SHARED_TEXT, text.encode()))
            text = ""
        if not got and not text:
            return go(why or "empty")
        size = sum(len(b) for n, b in got if n != SHARED_TEXT)
        if size and not (await run_in_threadpool(self.quotas.room, self.space)).fits(size):
            got, why = [x for x in got if x[0] == SHARED_TEXT], "full"
        if (got or text) and not await run_in_threadpool(self._hold, user.username, got, text):
            why = "big"
        return go(why)

    # --- 서버가 직접 받은 공유 파일(원본 폴더 .share/<계정>/<id>: data, meta.json) ---
    def _held(self, username: str) -> list[tuple[Path, dict]]:
        out = []
        for d in (self.raw / ".share" / username).glob("*"):
            try:
                meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if time.time() - meta["at"] < HELD_TTL:
                out.append((d, meta))
        return sorted(out, key=lambda x: x[1]["at"])

    def _hold(self, username: str, files: list[tuple[str, bytes]], text: str) -> bool:
        """담아 둔다. 따로 공유한 것도 모이므로 이미 있는 것까지 합쳐 한도를 본다."""
        with self._held_lock:
            cur = [m for _, m in self._held(username) if m["name"]]
            if len(cur) + len(files) > MAX_FILES or sum(m["size"] for m in cur) + sum(len(b) for _, b in files) > MAX_TOTAL:
                return False
            for name, data in [*files, *([("", text.encode())] if text else [])]:  # 이름이 없으면 메모 칸에 넣을 글
                d = self.raw / ".share" / username / secrets.token_hex(8)
                d.mkdir(parents=True)
                (d / "data").write_bytes(data)
                _atomic_json(d / "meta.json", {"name": name, "size": len(data), "at": time.time()})
        return True

    def _held_purge(self) -> None:
        for d in (self.raw / ".share").glob("*/*"):
            try:
                if time.time() - d.stat().st_mtime > HELD_TTL:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                continue

    async def share_drop(self, request: Request) -> Response:
        """담아 둔 공유 파일 하나 빼기."""
        user = self._user(request)
        if not user:
            return PlainTextResponse("login required", status_code=401)
        form = await request.form()
        if not hmac.compare_digest(str(form.get("csrf", "")), _csrf(_sid(self.accounts, request))):
            return PlainTextResponse("csrf", status_code=403)
        hid = str(form.get("id", ""))
        if _HELD_ID.fullmatch(hid):
            shutil.rmtree(self.raw / ".share" / user.username / hid, ignore_errors=True)
        return PlainTextResponse("ok")

    async def login(self, request: Request) -> Response:
        form = await request.form()
        from ..gateway.accounts import DEVICE_COOKIE, client_ip
        from ..gateway.logins import LoginAlerts, open_session
        from ..gateway.review import new_password_page, totp_page
        from ..push import PushStore

        ip, dev = client_ip(request), request.cookies.get(DEVICE_COOKIE, "")
        mfa = str(form.get("mfa", ""))
        if mfa:  # 2단계: 인증 앱 코드
            user, why = self.accounts.finish_mfa(mfa, "web", str(form.get("code", "")), ip, dev)
            if why == "expired":
                return self._login("시간이 지났어요. 처음부터 다시 로그인해 주세요.", 401)
            if not user:
                return totp_page("새로 넣기(수집)", "/collect/login", mfa, status=401,
                                 error="코드를 너무 많이 틀려 10분 동안 잠겼습니다." if why == "locked"
                                 else "코드가 맞지 않아요. 인증 앱에 지금 보이는 6자리를 넣어 주세요.")
        else:
            user, why = self.accounts.authenticate(str(form.get("username", "")).strip(),
                                                   str(form.get("password", "")), ip, dev)
            if user and user.reviewer and self.accounts.needs_totp(user, mcp=False):
                return totp_page("새로 넣기(수집)", "/collect/login", self.accounts.begin_mfa(user.username, "web"))
        if not user or not user.reviewer:
            return self._login("로그인 실패가 많아 10분 동안 잠겼습니다." if why == "locked"
                               else "아이디나 비밀번호가 맞지 않거나, 수집 권한이 없는 계정입니다.", 401)
        if user.must_change:  # 새 비밀번호는 창구(/review/login)가 받고 여기로 돌려보낸다
            return new_password_page(self.accounts.begin_new_password(user.username), next_="/collect")
        r = RedirectResponse("/collect", status_code=303)
        r.delete_cookie(COOKIE, path="/collect")
        # 노트 보기·승인·일정과 같은 로그인으로 둔다(같은 계정 파일의 세션). 알림 파일도 창구와 같은 것
        s = self.settings
        return open_session(r, request, self.accounts, user, cookie=SHARED, secure=self.secure,
                            alerts=LoginAlerts(PushStore(s.push_path, s.public_url), s.default_space, s.tz))

    async def logout(self, request: Request) -> Response:
        sid = _sid(self.accounts, request)
        form = await request.form()
        if sid and hmac.compare_digest(str(form.get("csrf", "")), _csrf(sid)):
            self.accounts.drop_token(sid)
        r = RedirectResponse("/collect", status_code=303)
        r.delete_cookie(COOKIE, path="/collect")
        r.delete_cookie(SHARED, path="/")
        return r

    async def submit(self, request: Request) -> Response:
        wants_json = "application/json" in request.headers.get("accept", "")

        def reply(ok: bool, msg_html: str, data: dict | None = None, status: int = 200) -> Response:
            if wants_json:
                return JSONResponse({"ok": ok, "html": msg_html, **(data or {})}, status_code=status)
            box = msg_html if ok else f'<p class="flash err">{msg_html}</p>'
            return self._form(sid, box)

        user = self._user(request)
        if not user:
            if wants_json:
                return JSONResponse({"ok": False, "html": "로그인이 풀렸어요. 다시 로그인해 주세요."}, status_code=401)
            return RedirectResponse("/collect", status_code=303)
        sid = _sid(self.accounts, request)
        if request_too_big(request.headers, MAX_TOTAL + 2 * 1024 * 1024):  # 읽기 전에 크기부터
            return reply(False, f"한 번에 넣을 수 있는 크기를 넘었습니다(합계 200MB).", status=413)
        form = await request.form(max_files=MAX_FILES, max_part_size=MAX_FILE)
        if not hmac.compare_digest(str(form.get("csrf", "")), _csrf(sid)):
            return reply(False, "요청이 만료됐습니다. 다시 넣어 주세요.", status=400)
        memo = lf(str(form.get("memo", ""))).strip()
        project = str(form.get("project", "")).strip()
        uploads = [f for f in form.getlist("files") if getattr(f, "filename", "")]
        held = [h for h in dict.fromkeys(map(str, form.getlist("held"))) if _HELD_ID.fullmatch(h)]
        if not memo and not uploads and not held:
            return reply(False, "메모나 파일을 넣어 주세요.", status=400)
        files = []
        for f in uploads:
            data = await f.read()
            if len(data) > (cap := _limit(f.filename)):
                return reply(False, f"{html.escape(f.filename)}: {cap // 1024 ** 2}MB를 넘습니다.", status=400)
            files.append((_safe_name(f.filename), data))
        have = {d.name: (d, m) for d, m in self._held(user.username) if m["name"]}
        if any(h not in have for h in held):
            return reply(False, "공유한 파일을 둔 지 1시간이 지나 지워졌어요. 다시 공유해 주세요.", status=400)
        if len(files) + len(held) > MAX_FILES or sum(len(b) for _, b in files) + sum(have[h][1]["size"] for h in held) > MAX_TOTAL:
            return reply(False, f"한 번에 {MAX_FILES}개, 합계 200MB까지 넣을 수 있어요.", status=413)
        if files or any(have[h][1]["name"] != SHARED_TEXT for h in held):  # 담아 둔 공유 파일은 이미 잰 양에 들어 있다
            room = await run_in_threadpool(self.quotas.room, self.space)
            if not room.fits(sum(len(b) for _, b in files)):
                return reply(False, self._no_room(room), status=413)
        for h in held:
            files.append((have[h][1]["name"], await run_in_threadpool((have[h][0] / "data").read_bytes)))

        def used() -> None:
            for h in held:
                shutil.rmtree(have[h][0], ignore_errors=True)

        kind = str(form.get("kind", "auto"))
        title = str(form.get("logic_title", "")).strip()
        if kind == "logic":  # 직접 고른 핵심 로직은 AI를 기다리지 않으므로 바로 끝낸다(이름이 틀리면 바로 알려 준다)
            res = self.add_logic(user.username, title, memo, files)
            if "error" in res:
                return reply(False, html.escape(res["error"]), status=400)
            res["kind"] = "logic"
            used()
        elif self._queue_on:
            # 가리기·AI 확인·받아쓰기는 오래 걸릴 수 있다. 파일만 받아 두고 뒤에서 차례로 한다
            await run_in_threadpool(self._enqueue, user.username, memo, project, files, kind, title)
            used()
            return reply(True, '<div class="okbox sent"><span>✓ 전송이 완료됐습니다.</span>'
                               '<a class="gh" href="/alerts#put">대기열 확인</a></div>', {"kind": "queued"})
        else:
            res = await run_in_threadpool(self.handle, user.username, memo, project, files, kind, title)
            used()
        return reply(True, self._done_html(res), {k: res[k] for k in ("kind", "title", "href", "logic") if res.get(k)})

    @staticmethod
    def _no_room(room) -> str:
        if room.level == FULL:
            return "저장 공간이 가득 차서 파일은 넣을 수 없어요. 파일을 빼면 글은 넣을 수 있어요."
        return f"남은 저장 공간({human(room.left)})보다 커서 넣을 수 없어요. 파일을 빼면 글은 넣을 수 있어요."

    def _done_html(self, res: dict) -> str:
        if res["kind"] == "logic":
            return (f'<div class="okbox">✓ 핵심 로직으로 보관했습니다: <b>{html.escape(res["title"])}</b><br>'
                    '<span class="meta">볼트와 AI에는 들어가지 않습니다. 수집물에 다시 나오면 이 노트 링크로 바뀝니다.</span></div>')
        ai = {"failed": " 로컬 AI가 응답하지 않아 새 값은 미분류에 적었습니다(PC가 켜지면 자동 정리)."}.get(res["ai"], "")
        extra = ""
        if res.get("logic"):
            extra = (f'<br>핵심 로직 코드 {res["cut"]}곳은 비밀 노트 <b>{html.escape(res["logic"])}</b>로 떼어 보관했어요'
                     '(노트에는 링크만 남아요).')
        rec = "<br>녹음은 PC에서 받아써서 이 노트에 채워요. 길이에 따라 몇 분 걸려요." if res["stt"] == "waiting" else ""
        return (f'<div class="okbox">✓ 넣었습니다: <a href="{res["href"]}"><b>{html.escape(res["title"])}</b></a><br>'
                f'<span class="meta">가린 값 {res["masked"]}개, 비밀 노트에 자동 기록{ai}{extra}{rec}</span></div>')

    def handle(self, username: str, memo: str, project: str, files: list[tuple[str, bytes]], kind: str = "auto",
               title: str = "", at: datetime | None = None) -> dict:
        """수집물 하나: 종류 판단, 핵심 로직 떼기, 가려서 수집함에 넣기."""
        memo = lf(memo)
        cut: list[str] = []
        if kind != "note":
            kind, guess = self.judge_kind(memo, files)
            title = title or guess
            if kind == "logic":
                # 핵심 로직이라도 코드 부분만 떼어 낸다. 코드를 못 찾으면 '핵심 로직'이라고 적은 경우만 통째로.
                cut = self.logic_parts(memo, files)
                if cut and self._rest(memo, files, cut):
                    kind = "split"
                elif not cut and not _LOGIC_WORD.search(memo[:300]):
                    kind = "note"
        if kind == "logic":
            res = self.add_logic(username, title, memo, files)
            if "error" in res:  # 이름이 맞지 않으면 자동 이름으로
                res = self.add_logic(username, "", memo, files)
            if "error" not in res:
                return {"kind": "logic", "title": res["title"]}
        if project not in {p["title"] for p in self.vault.index.list(type="project")}:
            project = ""
        logic = None
        if kind == "split":
            lg = self.add_logic(username, title, "\n\n".join(cut), [])
            if "error" in lg:
                lg = self.add_logic(username, "", "\n\n".join(cut), [])
            logic = (lg["title"], cut)
        res = self.process_interactive(username, memo, project, files, logic, at)
        return {**res, "kind": "note", "href": f"/notes/n/{self.vault.ref_of(res['path'])}",
                "logic": logic[0] if logic else "", "cut": len(cut)}

    # --- 넣기 대기열 ---
    def _queue_dir(self) -> Path:
        d = self.raw / ".queue"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _enqueue(self, username: str, memo: str, project: str, files: list[tuple[str, bytes]], kind: str,
                 title: str) -> None:
        """받은 것을 디스크에 다 쓴 뒤에 대기열에 올린다(서버가 다시 떠도 이어서 한다)."""
        now = datetime.now(self.tz)
        jid = now.strftime("%Y%m%d-%H%M%S-%f-") + secrets.token_hex(3)
        tmp = self._queue_dir() / f".tmp-{jid}"
        tmp.mkdir()
        for i, (_, data) in enumerate(files):
            (tmp / str(i)).write_bytes(data)
        first = next((ln.strip() for ln in memo.splitlines() if ln.strip()), "") or (files[0][0] if files else "")
        _atomic_json(tmp / "job.json", {"user": username, "memo": memo, "project": project, "kind": kind, "title": title,
                                        "at": now.isoformat(), "names": [n for n, _ in files], "label": first[:60],
                                        "tries": 0, "error": ""})
        tmp.rename(self._queue_dir() / jid)
        self._queue_kick.set()

    def queue_jobs(self) -> list[tuple[Path, dict]]:
        out = []
        for d in sorted(p for p in self._queue_dir().iterdir() if p.is_dir() and not p.name.startswith(".")):
            try:
                out.append((d, json.loads((d / "job.json").read_text(encoding="utf-8"))))
            except (OSError, ValueError):  # 방금 끝나 지워졌거나 깨진 것
                continue
        return out

    def _recent(self) -> list[dict]:
        try:
            return json.loads((self._queue_dir() / "recent.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []

    def queue_run(self) -> int:
        """대기열을 넣은 차례대로 처리한다. 실패하면 3번까지 다시 하고, 그 뒤에는 화면에서 다시 시도할 수 있게 둔다."""
        n = 0
        for d, job in self.queue_jobs():
            if job["tries"] >= QUEUE_TRIES:
                continue
            with self._queue_lock:
                if not d.exists():  # 그사이 취소했다
                    continue
                job["tries"] += 1  # 처리 중에 서버가 죽어도 끝없이 되풀이하지 않게 먼저 적는다
                _atomic_json(d / "job.json", job)
                self._queue_now = d.name
            try:
                files = [(name, (d / str(i)).read_bytes()) for i, name in enumerate(job["names"])]
                res = self.handle(job["user"], job["memo"], job["project"], files, job["kind"], job["title"],
                                  datetime.fromisoformat(job["at"]))
            except Exception as e:  # noqa: BLE001 한 건이 막혀도 다음 것은 한다
                print(f"수집 처리 오류({d.name}): {type(e).__name__}: {e}", flush=True)
                job["error"] = f"{type(e).__name__}"
                _atomic_json(d / "job.json", job)
                continue
            finally:
                self._queue_now = ""
            done = {"at": job["at"], "user": job["user"],
                    **{k: res[k] for k in ("kind", "title", "href", "masked", "ai") if k in res}}
            with self._queue_lock:
                _atomic_json(self._queue_dir() / "recent.json", [done, *self._recent()][:10])
            shutil.rmtree(d, ignore_errors=True)
            n += 1
        return n

    def start_queue(self, every: float = 60):
        self._queue_on = True

        def loop():
            measured = None
            while not self.gone.is_set():
                try:
                    self._held_purge()
                    self.queue_run()
                except Exception as e:  # noqa: BLE001 일꾼은 죽지 않는다
                    print(f"수집 대기열 오류: {type(e).__name__}: {e}", flush=True)
                if measured is None or time.monotonic() - measured >= RAW_USAGE_EVERY:
                    measured = time.monotonic()
                    try:
                        save_raw(self.settings.auth_db.parent, self.space, self.raw)
                    except OSError as e:
                        print(f"수집 원본 사용량 오류: {type(e).__name__}: {e}", flush=True)
                self._queue_kick.wait(every)
                self._queue_kick.clear()

        t = threading.Thread(target=loop, name=f"note-queue-{self.space}", daemon=True)
        self._workers.append(t)
        t.start()
        return t

    def status_html(self, sid: str) -> str:
        """알림 화면의 '넣기 처리' 줄들: 진행 중, 실패, AI가 정리할 차례, 끝난 것(확인 대기는 따로). 묶음마다 하는 일은 위의 putbar에. data-live가 있으면 화면이 스스로 새로 고친다."""
        groups: dict[str, list[str]] = {"진행 중": [], "실패": [], "정리할 차례": [], "끝남": []}

        def btn(action: str, label: str, jid: str = "") -> str:
            return (f'<form method="post" action="/collect/queue" class="inl"><input type="hidden" name="csrf" value="{_csrf(sid)}">'
                    f'<input type="hidden" name="action" value="{action}"><input type="hidden" name="id" value="{html.escape(jid)}">'
                    f'<button class="linkbtn">{label}</button></form>')

        now = time.time()

        def row(group: str, state: str, body: str, ts: float) -> None:
            t = f" · {feed.when(ts, now, self.tz)}" if ts else ""
            groups[group].append(f'<li class="card"{feed.at(ts)}><div class="row"><span>{body}</span>'
                                 f'<span class="pills"><b>{state or group}</b><span class="tiny">넣기 처리{t}</span></span></div></li>')

        for d, job in self.queue_jobs():
            label = html.escape(self.flow.masker().mask(job["label"]) or "수집")
            if d.name == self._queue_now:
                row("진행 중", "처리 중", label, feed.stamp(job["at"], self.tz))
            elif job["tries"] >= QUEUE_TRIES:
                row("실패", "", label + btn("retry", "다시 시도", d.name) + btn("cancel", "버리기", d.name), feed.stamp(job["at"], self.tz))
            else:
                row("진행 중", "대기", label + btn("cancel", "취소", d.name), feed.stamp(job["at"], self.tz))
        for p in sorted(self._stt_dir().glob("*.json")) if self.stt_on() else []:
            try:
                job = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            row("진행 중", "받아쓰는 중", html.escape(PurePosixPath(job["rel"]).stem)
                + (btn("stop", "받아쓰기 취소", p.stem) if p.stem != self._stt_last else "")
                + (f'<br><span class="meta">{html.escape(self.stt_error)}</span>' if self.stt_error else ""), p.stat().st_mtime if p.exists() else now)
        self.vault.maybe_sync()
        nums, user = [], self.accounts.session_user(sid)
        for r in self.ready_rows():
            run, name = r["run"], f'<a href="{r["href"]}">{html.escape(r["name"])}</a>'
            if self._running(run):
                row("진행 중", "정리 중", f'{name}{self._watch(run["url"])}', run["at"])
                continue
            nums.append(r["no"])
            why = f'{html.escape(run["error"] or "Claude가 아직 끝내지 못했어요.")}{self._watch(run["url"])}' if run else ""
            row("정리할 차례", "", name + (f'<br><span class="meta">{why}</span>' if why else ""), r["at"])
        for x in self._recent():
            gone = btn("forget", "지우기", f'{x["at"]}|{x["title"]}')
            t = html.escape(x["title"])
            if x.get("href"):  # 아직 정리하지 않은 것은 확인 대기나 정리할 차례에 있다
                try:
                    rel = self.vault.path_of_ref(x["href"].rsplit("/", 1)[-1])
                    props = _split((self.vault.root / rel).read_text(encoding="utf-8"))[1]
                except (NoteError, OSError):
                    continue
                if props.get("status") not in ("done", "merged"):
                    continue
                t = html.escape(str(props.get("summary") or x["title"]))
                made = [p for n in link_targets(props.get("notes")) if (p := self.vault.index.path_of(n))]
                links = ", ".join(f'<a href="/notes/n/{self.vault.ref_of(p)}">{html.escape(PurePosixPath(p).stem)}</a>' for p in made)
                row("끝남", "", (f"{t} → {links}" if links else f'<a href="{html.escape(x["href"])}">{t}</a>') + gone, feed.stamp(x["at"], self.tz))
                continue
            body = f'<a href="{html.escape(x["href"])}">{t}</a>' if x.get("href") else f"{t} (비밀 노트)"
            row("끝남", "", body + (f' <span class="meta">가린 값 {x["masked"]}개</span>' if x.get("masked") else "") + gone, feed.stamp(x["at"], self.tz))
        clear = btn("clear", "목록 지우기")
        ask = btn("tidy", "내 Claude로 정리") if user and self.accounts.claude(user.username) else ""
        ask += f' <button type="button" class="linkbtn" data-copy="{html.escape(ASK.format(n=", ".join(nums)))}">요청문 복사</button>'
        bar = " · ".join(f'{g} {len(rows)}건{clear if g == "끝남" else ask if g == "정리할 차례" else ""}' for g, rows in groups.items() if rows)
        items = "".join(x for rows in groups.values() for x in rows)
        left = sum(len(rows) for g, rows in groups.items() if g != "끝남")
        return (f'<div id="cstat" data-n="{left}" data-done="{len(groups["끝남"])}"{" data-live" if groups["진행 중"] else ""}>'
                + (f'<div class="putbar">{bar}</div><ul class="cstat">{items}</ul>' if items else "") + "</div>")

    async def status(self, request: Request) -> Response:
        if not self._user(request):
            return PlainTextResponse("login required", status_code=401)
        body = await run_in_threadpool(self.status_html, _sid(self.accounts, request))
        return HTMLResponse(body, headers={"Cache-Control": "no-store"})

    async def status_js(self, request: Request) -> Response:
        return Response(STATUS_JS, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    def queue_action(self, action: str, jid: str) -> None:
        """retry 다시 시도, cancel 처리 전에 빼기(받은 파일도 지움), stop 받아쓰기만 멈추기(노트와 원본은 남음), clear 끝난 목록 비우기."""
        if action == "stop":
            return self._stt_stop(jid)
        with self._queue_lock:
            if action == "clear":  # 목록만 비운다. 노트는 그대로다
                _atomic_json(self._queue_dir() / "recent.json", [])
            for d, job in self.queue_jobs():
                if d.name != jid or d.name == self._queue_now:
                    continue
                if action == "retry" and job["tries"] >= QUEUE_TRIES:
                    job["tries"] = 0
                    _atomic_json(d / "job.json", job)
                    self._queue_kick.set()
                elif action == "cancel":
                    shutil.rmtree(d)

    def _stt_stop(self, rid: str) -> None:
        with self._queue_lock:
            p = next((x for x in self._stt_dir().glob("*.json") if x.stem == rid), None)
            if not p or rid == self._stt_last:
                return
            job = json.loads(p.read_text(encoding="utf-8"))
            p.unlink()
        with self._submit_lock:
            found = self._stt_note(rid, job["rel"])
            if not found:
                return
            rel, _ = found
            old = (self.vault.root / rel).read_text(encoding="utf-8")
            _, props, body = _split(old)
            for k in ("waiting", "later"):
                body = body.replace(STT_NOTE[k], STT_NOTE["canceled"])
            props["stt"] = "canceled"
            if props.get("status") == "waiting":
                props["status"] = CHECK
            self.vault.system_write(rel, f"---\n{_dump(props)}\n---\n\n{body}", job["user"], f"받아쓰기 취소: {rel}",
                                    expect=version_hash(old.encode()))

    def _forget(self, key: str) -> None:
        """끝난 목록에서 한 건만 뺀다."""
        with self._queue_lock:
            _atomic_json(self._queue_dir() / "recent.json", [x for x in self._recent() if f'{x["at"]}|{x["title"]}' != key])

    async def queue_post(self, request: Request) -> Response:
        sid, form = _sid(self.accounts, request), await request.form()
        user = self._user(request)
        if user and hmac.compare_digest(str(form.get("csrf", "")), _csrf(sid)):
            if form.get("action") == "tidy":
                await run_in_threadpool(self.tidy_again, user.username)
            elif form.get("action") == "forget":
                await run_in_threadpool(self._forget, str(form.get("id", "")))
            else:
                await run_in_threadpool(self.queue_action, str(form.get("action", "")), str(form.get("id", "")))
        if request.headers.get("x-part"):  # 화면을 다시 열지 않고 목록만 바꾼다(적던 메모가 남게)
            return await self.status(request)
        return RedirectResponse("/alerts", status_code=303)

    def _texts(self, memo: str, files: list[tuple[str, bytes]]) -> list[tuple[str, str]]:
        """(이름, 글) 메모와 읽을 수 있는 첨부."""
        out = [("memo.txt", memo)] if memo else []
        for name, data in files:
            t, _ = _read(name, data)
            if t is not None:
                out.append((name, t))
        return out

    def logic_parts(self, memo: str, files: list[tuple[str, bytes]]) -> list[str]:
        """핵심 로직으로 판단된 수집물의 코드 부분(원문 그대로). 코드 파일(.sql 등)은 통째로."""
        out: list[str] = []
        for name, text in self._texts(memo, files):
            if name != "memo.txt" and Path(name).suffix.lower() in CODE_EXT and text.strip():
                segs = [text.strip("\n")]
            else:
                segs = code_segments(text)
            out.extend(x for x in segs if x.strip() and x not in out)
        return out

    def _rest(self, memo: str, files: list[tuple[str, bytes]], cut: list[str]) -> bool:
        """코드를 떼고도 남는 글이 있는지(지시 한 줄 정도라도). 없으면 통째로 핵심 로직이다."""
        left = ""
        for _, text in self._texts(memo, files):
            for seg in sorted(cut, key=len, reverse=True):
                text = text.replace(seg, "")
            left += _LOGIC_NAME.sub("", text)
        left = re.sub(r"[`~\s]+|핵심\s*로직", "", left)
        return len(left) >= 10

    def judge_kind(self, memo: str, files: list[tuple[str, bytes]]) -> tuple[str, str]:
        """종류를 고르지 않았을 때: 지시에 '핵심 로직'이 있으면 핵심 로직, 아니면 로컬 AI가 판단.
        AI가 없거나 응답하지 않으면 일반 자료(수집함, 가린 사본)로 둔다."""
        if _LOGIC_WORD.search(memo[:300]):
            m = _LOGIC_NAME.search(memo[:300])
            return "logic", (m.group(1).strip() if m else "")
        if not self.checker or not self.flow.policy().logic_judge:
            return "note", ""
        texts = [t for _, t in self._texts(memo, files) if t]
        if not texts:
            return "note", ""
        masked = self.flow.masker().mask("\n\n".join(texts))
        try:
            with interactive():
                logic, title = self.checker.judge_logic(masked)
        except CheckFailed:
            return "note", ""
        return ("logic", title) if logic else ("note", "")

    async def health(self, request: Request) -> Response:
        return PlainTextResponse("ok")

    # --- 처리 ---
    def process(self, username: str, memo: str, project: str, files: list[tuple[str, bytes]],
                logic: tuple[str, list[str]] | None = None, *, at: datetime | None = None, again: dict | None = None) -> dict:
        """logic: (핵심 로직 노트 이름, 떼어 낼 코드). 그 코드는 노트 링크 자리표시자로 바뀐다.
        again: AI 재검토. {"rid", "rel", "props", "expect"} 원본은 다시 저장하지 않고 같은 수집함 노트(경로·번호)를 새로 쓴다.
        expect(읽었을 때의 버전)와 달라졌거나 지웠으면 아무것도 바꾸지 않고 conflict를 낸다."""
        now = at or datetime.now(self.tz)  # 대기열에서 늦게 처리해도 넣은 때로 적는다
        if again:
            rid = again["rid"]
        else:
            rid = now.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
            raw = self.raw / now.strftime("%Y/%m") / rid
            raw.mkdir(parents=True, exist_ok=True)
            if memo:
                (raw / "memo.txt").write_text(memo, encoding="utf-8")
            used = {"memo.txt"}  # 같은 이름의 첨부가 메모를 덮어쓰지 않게
            for i, (name, data) in enumerate(files):
                n = name if name not in used else f"{i}-{name}"
                used.add(n)
                (raw / n).write_bytes(data)

        masker = self.flow.masker()
        parts = []
        sources = [("memo.txt", memo)] if memo else []
        attachments, said = [], {}  # said: 파일마다 알릴 점(앞부분만 넣음)이나 못 읽은 까닭
        for name, data in files:
            text, said[name] = _read(name, data)
            if text is None:
                attachments.append(name)
            else:
                sources.append((name, text))
        if logic:
            sources = [(n, masker.cut(t, logic[1], logic[0])) for n, t in sources]
        ai_state = "off" if not self.checker else "ok"
        masked_src: list[tuple[str, str]] = []
        for name, text in sources:
            masked_text = masker.mask(text)
            if self.checker and ai_state == "ok":
                try:
                    masked_text = self.flow.find(masker, masked_text)
                except CheckFailed:
                    ai_state = "failed"
            if again:
                masked_text = self._mask_again(rid, masker, masked_text)
            masked_src.append((name, masked_text))
        masked_src, diffs = self._compare(masker, masked_src)
        for name, masked_text in masked_src:
            if name == "memo.txt":
                # 짧게 적은 것은 지시, 길게 붙여 넣은 것은 자료다(그 안의 지시는 1차 정리가 골라 확인 화면에 보인다)
                parts.append(("지시" if _is_order(memo) else "넣은 글", close_fences(masked_text.strip())))  # 안 닫힌 ``` 가 뒤 섹션을 삼키지 않게
            elif name.endswith(stt.SUFFIX):
                parts.append((f"녹음 받아쓰기: {masker.mask(name.removesuffix(stt.SUFFIX))}",
                              "PC의 AI가 받아쓴 글이라 잘못 들은 곳이 있을 수 있음. 원본 녹음은 서버에만 있음\n\n"
                              + _fence(masked_text)))
            else:
                doc = ""
                if Path(name).suffix.lower() in DOC_EXT:
                    doc = "문서에서 뽑은 글. " + (f"{masker.mask(said[name])}. 전체는 서버의 원본에만 있음" if said.get(name)
                                             else "원본은 서버에만 있음") + "\n\n"
                parts.append((f"첨부: {masker.mask(name)}", doc + _fence(masked_text)))
        if diffs:
            parts.append(("스크립트와 녹음이 다르게 적힌 곳",
                          "휴대폰 스크립트와 PC 받아쓰기를 맞대어 본 것. 어느 쪽이 맞는지는 확인되지 않음\n\n" + "\n".join(diffs)))
        done_audio = {n.removesuffix(stt.SUFFIX) for n, _ in sources if n.endswith(stt.SUFFIX)}
        attachments = [a for a in attachments if a not in done_audio]
        audio = [a for a in attachments if Path(a).suffix.lower() in AUDIO_EXT]
        stt_state = (again.get("stt") if again else "waiting" if audio and self.stt_on() else "") or ""
        stt_note = STT_NOTE.get(stt_state, "녹음 받아쓰기가 꺼져 있음")
        if attachments:
            parts.append(("본문을 읽지 못한 첨부", "\n".join(
                f"- {masker.mask(a)} (원본은 서버에만 있음. "
                + (stt_note if a in audio else said[a]) + ")"
                for a in attachments)))

        memo_view = sources[0][1] if memo else ""
        first = next((ln for ln in memo_view.splitlines() if ln.strip() and not re.fullmatch(r"\s*<LOGIC-\d+>\s*", ln)),
                     "") if memo else (files[0][0] if files else "수집")
        first = first or "수집"
        short = masker.mask(first)
        short = re.sub(r"[\[\]|#^\\/:*?\"<>]", " ", short)
        short = re.sub(r"\s+", " ", short).strip()[:40].rstrip() or "수집"
        title = f"{now.strftime('%Y-%m-%d %H%M')} {short}"
        if again:
            title = PurePosixPath(again["rel"]).stem
        else:
            title, _ = self._unique_inbox(title)  # 같은 때 비슷한 것을 여러 번 넣어도 덮어쓰지 않게
        body = "\n\n".join(f"## {h}\n\n{c}" for h, c in parts)
        if again:
            kept = (self._card(rid) if self._card_path(rid).exists() else None, self.flow.load_mapping(rid))
            done = self._recard(rid, masker, fresh=bool(again.get("fresh")))
            body = f"{done}\n\n{body}" if done else body
            if done and (name := self._card(rid)["title"]):
                again["props"]["summary"] = name  # 자리 번호가 바뀌었을 수 있다
        new_notes, failed = self.flow.resolve(masker.new_values(), body, f"[[{title}]]",
                                              use_ai=ai_state == "ok", project=project, clear=masker.clear)
        if failed:
            ai_state = "failed"
        self.flow.file_asks(masker_asks(masker), body, title, project)
        self.flow.share(body, masker.mapping, f"[[{title}]]", project)
        body = link(body, {**masker.notes(), **new_notes})
        props = {"type": "inbox", "status": CHECK, "source": "수집 페이지", "raw": rid, "author": username,
                 "created": now.isoformat(timespec="seconds")}
        if project:
            props["project"] = f"[[{project}]]"
        props["masked"] = masker.total
        props["ai_check"] = ai_state
        rel = f"{INBOX}/{title}.md"
        if again:  # 처음 넣은 때·출처·처리 상태·만든 노트는 그대로 둔다
            old = again["props"]
            for k in ("source", "author", "created", "status", "notes", "number", "summary", "confirmed", "confirmed_by", "tidied_by"):
                if old.get(k) not in (None, ""):
                    props[k] = old[k]
            props["ai_rechecked"] = now.isoformat(timespec="seconds")
            rel = again["rel"]
        if stt_state:
            props["stt"] = stt_state
            # 받아쓰기가 끝나기 전에 AI가 정리해 버리지 않게 '정리 전(new)'으로 두지 않는다
            if stt_state == "waiting":
                props["status"] = "waiting"
            elif props["status"] == "waiting" or (again and again.get("fresh")):
                props["status"] = CHECK  # 내용이 새로 들어왔으니 사람이 (다시) 확인한다
        self.flow.save_mapping(rid, masker.mapping)
        text = self.flow.render(f"---\n{_dump(props)}\n---\n\n{body}\n", masker.mapping, inbox=True)
        if not self.vault.system_write(rel, text, username, f"{'AI 재검토' if again else '수집'}: {rel}",
                                       expect=again["expect"] if again else None) and again:
            full = self.vault.root / rel
            if not full.exists() or not same_version(full.read_bytes(), again["expect"]):
                card, mapping = kept  # 지금 노트의 자리 번호는 예전 대응표를 따른다
                if card is not None:
                    self._save_card(rid, card)
                if mapping is not None:
                    self.flow.save_mapping(rid, mapping)
                raise NoteError("conflict", "다시 검사하는 사이 이 노트가 바뀌었거나 지워져서, 검사 결과를 넣지 않았어요.")
        if stt_state == "waiting" and not again:
            _atomic_json(self._stt_dir() / f"{rid}.json", {"rel": rel, "user": username, "at": datetime.now(self.tz).timestamp(),
                                                            "audio": audio, "parts": {}})
            self._stt_kick.set()
        self._check_kick.set()
        return {"path": rel, "title": title, "raw": rid, "masked": masker.total, "ai": ai_state, "stt": stt_state}

    # --- 녹음 받아쓰기 ---
    def stt_on(self) -> bool:
        return bool(self.checker and self.settings.stt_model)

    def _stt_dir(self) -> Path:
        d = self.raw / ".stt"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _compare(self, masker, src: list[tuple[str, str]]) -> tuple[list[tuple[str, str]], list[str]]:
        """녹음을 받아쓴 글과 휴대폰 스크립트가 같이 있으면 맞대어 본다. 한쪽에서만 가린 값은 다른 쪽도 가린다.
        녹음이 여러 개면 이름과 내용으로 짝을 지어 하나씩 본다."""
        heard = [i for i, (n, _) in enumerate(src) if n.endswith(stt.SUFFIX)]
        texts = [i for i, (n, t) in enumerate(src) if i not in heard and len(t) >= 30]

        def value(ph: str, text: str) -> str:
            kind = masker.mapping[ph][0]
            # 값처럼 생긴 글(영문·숫자, 말로 부른 값)만 새 값으로 적고, 아니면 같은 자리표시자로 가리기만 한다
            if re.search(r"[A-Za-z0-9]", text) or spoken_value(text):
                ph = masker.placeholder(kind, text.strip(" .,?!"))
            masker.counts[kind] = masker.counts.get(kind, 0) + 1
            return ph

        out, rows = list(src), []
        for x, y in stt.pairs([src[i] for i in texts], [src[i] for i in heard]):
            i, h = texts[x], heard[y]
            a, b = stt.cross_mask(src[i][1], src[h][1], value)
            out[i], out[h] = (src[i][0], a), (src[h][0], b)
            if diff := stt.differences(a, b):
                if len(heard) > 1:  # 어느 통화 이야기인지
                    rows.append(f"{chr(10) if rows else ''}**{masker.mask(src[h][0].removesuffix(stt.SUFFIX))}**\n")
                rows += diff
        return out, rows

    def _raw_source(self, rid: str) -> tuple[str, list[tuple[str, bytes]]]:
        """원본 폴더의 메모와 첨부. 녹음은 글로 읽지 않으므로 이름만 있으면 된다."""
        memo, files = "", []
        for p in sorted((self.raw / rid[:4] / rid[4:6] / rid).iterdir()):
            if not p.is_file() or p.name.startswith("."):
                continue
            if p.name == "memo.txt":
                memo = p.read_text(encoding="utf-8")
            else:
                files.append((p.name, b"" if p.suffix.lower() in AUDIO_EXT else p.read_bytes()))
        return memo, files

    def _stt_note(self, rid: str, rel: str) -> tuple[str, dict] | None:
        """이 녹음의 수집함 노트(이름이 바뀌었으면 찾아서). 지웠으면 None."""
        root = self.vault.root
        for p in [root / rel, *sorted((root / INBOX).glob("*.md"))]:
            if p.is_file():
                props = _split(p.read_text(encoding="utf-8"))[1]
                if props.get("raw") == rid:
                    return p.relative_to(root).as_posix(), props
        return None

    def _stt_write(self, rid: str, job: dict, state: str, fresh: bool = False) -> None:
        """그사이 노트가 바뀌었거나 다른 AI가 다루고 있으면 오류를 내고, 다음 차례에 다시 한다."""
        found = self._stt_note(rid, job["rel"])
        if not found:
            return
        with self.vault.work_local(found[0], job["user"]), self._submit_lock:
            found = self._stt_note(rid, job["rel"])
            if not found:
                return
            rel = found[0]
            old = (self.vault.root / rel).read_bytes()
            _, props, _ = _split(old.decode("utf-8"))
            memo, files = self._raw_source(rid)
            self.process(job["user"], memo, "".join(link_targets(props.get("project"))[:1]), files, None,
                         again={"rid": rid, "rel": rel, "props": props, "stt": state, "fresh": fresh,
                                "expect": version_hash(old)})

    def _stt_listen(self, p: Path, job: dict, model: str) -> int:
        """녹음마다 받아써서 원본 폴더에 글로 둔다. 읽지 못한 녹음 수를 돌려준다."""
        rid = p.stem
        d, bad, works = self.raw / rid[:4] / rid[4:6] / rid, 0, False
        for name in job["audio"]:
            got = job["parts"].setdefault(name, [])
            try:
                for k, (sec, wav) in enumerate(stt.chunks(d / name)):
                    if k < len(got):  # 지난번에 여기까지 했다
                        continue
                    try:
                        got.append([sec, stt.clean(self.checker.transcribe(wav, model)) if wav else ""])
                        works = works or bool(wav)
                    except ModelError:
                        if not works:  # 모델 자체를 못 쓰는 것
                            raise
                        got.append([sec, "(이 부분은 받아쓰지 못함)"])
                    with self._queue_lock:
                        if not p.exists():
                            raise _Stopped
                        _atomic_json(p, job)
            except stt.BadAudio as e:
                print(f"녹음 받아쓰기 실패({rid}): {e}", flush=True)
                bad += 1
                continue
            text = "\n".join(f"{stt.stamp(sec)} {t}" for sec, t in got if t) or "(말소리를 찾지 못함)"
            (d / (name + stt.SUFFIX)).write_text(text + "\n", encoding="utf-8")
        return bad

    def stt_run(self) -> int:
        """밀린 녹음을 차례로 받아쓴다. PC가 꺼져 있으면 그대로 두고 다음에 이어서 한다. 끝낸 건수를 돌려준다."""
        jobs = sorted(self._stt_dir().glob("*.json"))
        if not jobs or not self.stt_on():
            return 0
        n, model = 0, self.settings.stt_model
        try:
            if not self.checker.ping():
                raise CheckFailed("PC(로컬 AI)가 꺼져 있어요. 켜지면 이어서 받아써요.")
            self.checker.ensure_model(model)
            for p in jobs:
                try:
                    job, rid = json.loads(p.read_text(encoding="utf-8")), p.stem
                except FileNotFoundError:  # 그사이 취소했다
                    continue
                if not self._stt_note(rid, job["rel"]):  # 노트를 지웠다
                    p.unlink(missing_ok=True)
                    continue
                try:
                    bad = self._stt_listen(p, job, model)
                    with self._queue_lock:
                        if not p.exists():
                            continue
                        self._stt_last = rid
                    self._stt_write(rid, job, "failed" if bad else "done", fresh=True)
                    p.unlink()
                    n += 1
                except _Stopped:
                    continue
                except NoteError as e:  # 받아쓴 글은 남아 있으니 다음에 넣는다
                    print(f"받아쓴 글 넣기를 미룸({rid}): {e.message}", flush=True)
                    continue
                finally:
                    self._stt_last = ""
            self.stt_error = ""
        except CheckFailed as e:
            self.stt_error = f"받아쓰기 모델을 쓸 수 없어요: {e}" if isinstance(e, ModelError) else str(e)
            self._stt_release()
        return n

    def _stt_release(self, after: float = 600) -> None:
        """PC를 오래 못 쓰면, 스크립트가 같이 있는 것은 그것만으로 먼저 정리할 수 있게 연다. 받아쓰기는 나중에 채운다."""
        for p in self._stt_dir().glob("*.json"):
            job = json.loads(p.read_text(encoding="utf-8"))
            if job.get("released") or datetime.now(self.tz).timestamp() - job["at"] < after:
                continue
            if any(len(t) >= 200 for _, t in self._texts(*self._raw_source(p.stem))):
                try:
                    self._stt_write(p.stem, job, "later")
                except NoteError:
                    continue
            job["released"] = True
            with self._queue_lock:
                if p.exists():
                    _atomic_json(p, job)

    def llm_waiting(self) -> set[str]:
        """로컬 AI를 기다리는 원본들: 받아쓰기와 아직 채우지 못한 1차 정리."""
        out = {p.stem for p in self._stt_dir().glob("*.json")} if self.stt_on() else set()
        if self.checker:
            out |= {str(x[2]["raw"]) for x in self._check_notes() if (c := self._card(str(x[2]["raw"])))["ai"] == "" and c["tries"] < TRIES}
        return out

    def start_stt(self, every: float = 120):
        def loop():
            while not self.gone.is_set():
                try:
                    n = self.stt_run()
                    if n:
                        print(f"녹음 받아쓰기: {n}건", flush=True)
                except Exception as e:  # noqa: BLE001 일꾼은 죽지 않는다
                    print(f"녹음 받아쓰기 오류: {type(e).__name__}: {e}", flush=True)
                self._stt_kick.wait(every)
                self._stt_kick.clear()

        t = threading.Thread(target=loop, name=f"note-stt-{self.space}", daemon=True)
        self._workers.append(t)
        t.start()
        return t

    def process_interactive(self, username: str, memo: str, project: str, files: list[tuple[str, bytes]],
                            logic: tuple[str, list[str]] | None = None, at: datetime | None = None) -> dict:
        """화면에서 기다리는 수집 제출. 같은 공간의 제출은 한 건씩, 로컬 AI 줄에서는 앞에 선다."""
        with self._submit_lock, interactive():
            return self.process(username, memo, project, files, logic, at=at)

    def recheck_inbox(self, username: str, ref: str) -> dict:
        """수집함 노트 하나를 원본부터 로컬 AI로 다시 검사한다(종류 판단, 핵심 로직 떼기, 새 비밀값 찾기·분류).
        PC(로컬 AI)가 꺼져 있으면 아무것도 바꾸지 않는다. 통째로 핵심 로직이면 비밀 노트로 옮기고 수집함 노트는 휴지통으로."""
        from ..core.vault import Agent
        rel = self.vault.locate(ref)
        if not rel.startswith(INBOX + "/"):
            raise NoteError("bad_request", "수집함 노트만 AI 재검토를 할 수 있습니다.")
        full = self.vault.root / rel
        _, props, _ = _split(full.read_text(encoding="utf-8"))
        rid = str(props.get("raw") or "")
        if rid.startswith("import/"):
            raise NoteError("bad_request", "이관한 노트는 이관 화면(보류 다시 시도)에서 다시 처리합니다.")
        if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]+", rid):
            raise NoteError("bad_request", "원본 기록이 없는 노트라 다시 검사할 수 없습니다.")
        d = self.raw / rid[:4] / rid[4:6] / rid
        if not d.is_dir():
            raise NoteError("not_found", "서버에 이 노트의 원본이 없습니다.")
        if not self.checker:
            raise NoteError("ai_off", "로컬 AI가 설정되어 있지 않습니다(NOTE_LLM_URL·NOTE_LLM_MODEL).")
        if not self.checker.ping():
            raise NoteError("ai_off", "로컬 AI(PC의 Ollama)가 응답하지 않습니다. PC를 켠 뒤 다시 눌러 주세요.")
        memo, files = self._raw_source(rid)
        with self.vault.work_local(rel, username), self._submit_lock, interactive():
            old = full.read_bytes()  # 여기부터 노트가 바뀌면 쓰지 않는다
            _, props, _ = _split(old.decode("utf-8"))
            project = "".join(link_targets(props.get("project"))[:1])
            kind, guess = self.judge_kind(memo, files)
            cut: list[str] = []
            if kind == "logic":
                cut = self.logic_parts(memo, files)
                if cut and self._rest(memo, files, cut):
                    kind = "split"
                elif not cut and not _LOGIC_WORD.search(memo[:300]):
                    kind = "note"
            if kind == "logic":
                lg = self.add_logic(username, guess, memo, files)
                if "error" in lg:
                    lg = self.add_logic(username, "", memo, files)
                self.vault.delete(Agent(username, "full"), note=rel, base_hash=version_hash(old), working=True,
                                  reason=f"AI 재검토: 핵심 로직 {lg.get('title', '')}로 옮김")
                return {"kind": "logic", "title": lg.get("title", ""), "path": rel}
            logic = None
            if kind == "split":
                lg = self.add_logic(username, guess, "\n\n".join(cut), [])
                if "error" in lg:
                    lg = self.add_logic(username, "", "\n\n".join(cut), [])
                logic = (lg["title"], cut)
            res = self.process(username, memo, project, files, logic,
                               again={"rid": rid, "rel": rel, "props": props, "stt": props.get("stt"), "expect": version_hash(old)})
        return {**res, "kind": kind, "logic": logic[0] if logic else ""}

    def recheck_failed(self, limit: int = 20) -> int:
        """로컬 AI가 응답하지 않아 ai_check: failed로 들어간 정리 전 수집물을, PC가 켜져 있으면 다시 검사한다.
        확인 대기인 것은 1차 정리(check_run)가 한다."""
        if not self.checker or not self.checker.ping():
            return 0
        n = 0
        d = self.vault.root / INBOX
        for p in sorted(d.glob("*.md")) if d.exists() else []:
            if n >= limit:
                break
            _, props, _ = _split(p.read_text(encoding="utf-8"))
            if props.get("ai_check") != "failed" or props.get("status") != "new":
                continue
            try:
                r = self.recheck_inbox(str(props.get("author") or "note-server"), f"{INBOX}/{p.name}")
            except NoteError:
                continue
            n += 1
            if r.get("ai") == "failed":  # 그사이 PC가 꺼졌다
                break
        return n

    async def recheck(self, request: Request) -> Response:
        """수집함 노트 AI 재검토: GET은 확인 화면, POST는 실행(로컬 AI를 기다리므로 1~2분 걸릴 수 있다)."""
        user = self._user(request)
        if not user:
            return self._login()
        sid = _sid(self.accounts, request)
        if request.method == "POST":
            form = await request.form()
            ref = str(form.get("path", ""))
            if not hmac.compare_digest(str(form.get("csrf", "")), _csrf(sid)):
                error = "요청이 만료됐습니다. 다시 시도해 주세요."
            else:
                try:
                    res = await run_in_threadpool(self.recheck_inbox, user.username, ref)
                    if res["kind"] == "logic":
                        return self._page(f'<div class="okbox">✓ AI가 통째로 핵심 로직이라고 판단해 비밀 노트 '
                                          f'<b>{html.escape(res["title"])}</b>로 옮겼어요. 수집함 노트는 휴지통에 있어요.</div>'
                                          '<p><a href="/notes/trash">휴지통 보기</a></p>', sid=sid)
                    return RedirectResponse(f"/notes/n/{self.vault.ref_of(res['path'])}?orig=1", status_code=303)
                except NoteError as e:
                    error = e.message
        else:
            ref = str(request.query_params.get("path") or "")
            error = ""
        try:
            n = str(request.query_params.get("n") or "")
            rel = self.vault.path_of_ref(n) if n and request.method != "POST" else self.vault.locate(ref)
        except NoteError as e:
            return self._page(f'<p class="flash err">{html.escape(e.message)}</p>', 404, sid=sid)
        title = PurePosixPath(rel).stem
        return self._page(
            '<div class="phead"><h1 class="title">AI 재검토</h1></div>'
            + (f'<p class="flash err">{html.escape(error)}</p>' if error else "")
            + f'<div class="card"><p><b>{html.escape(title)}</b></p></div>'
            '<p class="lead">서버에 있는 원본을 로컬 AI로 처음부터 다시 검사해요. 핵심 로직인지 판단하고, 규칙으로 못 찾은 '
            '민감한 값을 더 찾아 가리고, 새 값은 맞는 비밀 노트에 적어요. 같은 노트(번호 그대로)를 새로 써요. '
            'PC(로컬 AI)가 켜져 있어야 하고 1~2분 걸릴 수 있어요.</p>'
            f'<form method="post" action="/collect/recheck" class="form"><input type="hidden" name="csrf" value="{_csrf(sid)}">'
            f'<input type="hidden" name="path" value="{html.escape(rel)}">'
            f'<div class="row2"><button class="pri">AI 재검토 시작</button>'
            f'<a class="gh" href="/notes/n/{self.vault.ref_of(rel)}?orig=1">취소</a></div></form>', sid=sid)

    def add_logic(self, username: str, title: str, memo: str, files: list[tuple[str, bytes]]) -> dict:
        """핵심 로직: 원본 폴더와 80-private에만 둔다."""
        texts, keep, why = [memo] if memo.strip() else [], [], ""
        for name, data in files:
            t, note = _read(name, data)
            if t is None and Path(name).suffix.lower() not in DOC_EXT:  # 확장자가 낯선 코드 파일도 글이면 읽는다
                t = read_text(data)
            if t is not None:
                texts.append(t)
            if t is None or Path(name).suffix.lower() in DOC_EXT:  # 뽑은 글만으로는 다 담기지 않는다
                keep.append((name, data))
            if t is None or note:
                why = why or f"{name}: {note}"
        text = "\n\n".join(x.strip() for x in texts if x.strip())
        if not text:
            return {"error": f"글을 읽지 못했습니다. {why}" if why else "로직 본문(메모나 읽을 수 있는 파일)을 넣어 주세요."}
        if why:
            text += f"\n\n({why}. 전체는 서버의 원본에 있음)"
        now = datetime.now(self.tz)
        name = self.private.safe_title(title) if title.strip() else None
        if title.strip() and not name:
            return {"error": "이름에 쓸 수 없는 글자나 비밀값이 있습니다. 다른 이름을 적어 주세요."}
        name = name or f"핵심 로직 {now.strftime('%Y-%m-%d %H%M')}"
        rid = now.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
        raw = self.raw / now.strftime("%Y/%m") / rid
        raw.mkdir(parents=True, exist_ok=True)
        (raw / "logic.txt").write_text(text, encoding="utf-8")
        for i, (name, data) in enumerate(keep):
            (raw / (f"{i}-{name}" if name == "logic.txt" or (raw / name).exists() else name)).write_bytes(data)
        self.private.add_logic(name, text, f"{username} 수집 {rid}", now.strftime("%Y-%m-%d %H:%M"))
        return {"title": name, "raw": rid}

    # --- 기존 노트 이관 ---
    def _import_page(self, sid: str, notice: str = "") -> HTMLResponse:
        label = {"pending": "대기", "done": "완료", "held": "보류", "skipped": "건너뜀"}
        rows = []
        for b in self.queue.batches()[:20]:
            cnt: dict[str, int] = {}
            for it in b["items"]:
                cnt[it["status"]] = cnt.get(it["status"], 0) + 1
            summary = " · ".join(f"{label[k]} {v}" for k, v in cnt.items())
            held = [it for it in b["items"] if it["status"] == "held"]
            retry = ""
            if held:
                retry = (f'<form method="post" action="/collect/import/retry"><input type="hidden" name="csrf" '
                         f'value="{_csrf(sid)}"><input type="hidden" name="batch" value="{html.escape(b["id"])}">'
                         f'<button class="gh">보류 {len(held)}건 다시 시도</button></form>'
                         f'<p class="meta">{html.escape(held[0].get("note", ""))}</p>')
            rows.append(f'<div class="card"><b>{html.escape(b["created"][:16].replace("T", " "))}</b> '
                        f'<span class="meta">{html.escape(b["user"])}</span><br>{html.escape(summary)}{retry}</div>')
        if not self.checker:
            ai = '<p class="flash err">로컬 AI가 설정되지 않아 이관을 받을 수 없습니다(NOTE_LLM_URL, NOTE_LLM_MODEL).</p>'
        elif self.checker.ping():
            ai = f'<p class="flash">로컬 AI 연결됨: {html.escape(self.settings.llm_model)}</p>'
        else:
            ai = ('<p class="flash err">지금 로컬 AI에 연결되지 않습니다. 올리면 보류됐다가, '
                  'PC와 Ollama를 켠 뒤 다시 시도할 수 있습니다.</p>')
        projects = [p["title"] for p in self.vault.index.list(type="project")]
        opts = '<option value="">(고르지 않음)</option>' + "".join(
            f'<option>{html.escape(t)}</option>' for t in projects)
        history = "".join(rows) or '<p class="meta">아직 없습니다.</p>'
        return self._page(
            f'<a class="crumb" href="/collect">← 새로 넣기</a><div class="phead"><h1 class="title">기존 노트 이관</h1></div>'
            f'{notice}{ai}'
            '<p class="lead">옛 노트(.md 여러 개나 폴더째 묶은 zip)를 올리면 한 건씩 규칙 마스킹과 로컬 AI 검사를 거쳐 '
            '가린 사본만 수집함에 들어가요. 원본은 서버의 원본 폴더에만 남고, 노트가 아닌 파일은 원본에만 보관해요.</p>'
            '<form class="form" method="post" action="/collect/import" enctype="multipart/form-data">'
            f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
            f'<label for="pj">프로젝트 <small>모두 한 프로젝트일 때만</small></label><select id="pj" name="project">{opts}</select>'
            '<label for="fs">파일 <small>.md, .txt, .zip. 합계 200MB</small></label>'
            '<div class="drop"><input id="fs" type="file" name="files" multiple required></div>'
            '<button class="go">올리기</button></form>'
            f'<h2 class="sec" style="margin-top:28px">진행 상황</h2><div class="hist">{history}</div>'
            '<p class="foot">새로 고침하면 갱신돼요.</p>', sid=sid)

    async def import_index(self, request: Request) -> Response:
        if not self._user(request):
            return RedirectResponse("/collect", status_code=303)
        return await run_in_threadpool(self._import_page, _sid(self.accounts, request))

    async def import_submit(self, request: Request) -> Response:
        user = self._user(request)
        if not user:
            return RedirectResponse("/collect", status_code=303)
        sid = _sid(self.accounts, request)
        if request_too_big(request.headers, MAX_IMPORT + 2 * 1024 * 1024):
            return await run_in_threadpool(self._import_page, sid, '<p class="flash err">합계 200MB를 넘습니다. 나눠서 올려 주세요.</p>')
        form = await request.form(max_files=MAX_IMPORT_FILES, max_part_size=MAX_IMPORT)
        if not hmac.compare_digest(str(form.get("csrf", "")), _csrf(sid)):
            return await run_in_threadpool(self._import_page, sid, '<p class="flash err">요청이 만료됐습니다. 다시 올려 주세요.</p>')
        if not self.checker:
            return await run_in_threadpool(self._import_page, sid, '<p class="flash err">로컬 AI가 설정되지 않았습니다.</p>')
        files, size = [], 0
        for f in form.getlist("files"):
            if getattr(f, "filename", ""):
                data = await f.read()
                size += len(data)
                files.append((f.filename, data))
        if size > MAX_IMPORT:
            return await run_in_threadpool(self._import_page, sid, '<p class="flash err">합계 200MB를 넘습니다. 나눠서 올려 주세요.</p>')
        try:
            entries, bad = unpack(files)
        except ValueError as e:
            return await run_in_threadpool(self._import_page, sid, f'<p class="flash err">{html.escape(str(e))}</p>')
        if not entries:
            return await run_in_threadpool(self._import_page, sid, '<p class="flash err">올릴 노트가 없습니다.</p>')
        room = await run_in_threadpool(self.quotas.room, self.space)
        if not room.fits(sum(len(b) for _, b in entries)):
            why = "저장 공간이 가득 차서" if room.level == FULL else f"남은 저장 공간({human(room.left)})보다 커서"
            return await run_in_threadpool(self._import_page, sid, f'<p class="flash err">{why} 이관할 수 없어요. 관리자에게 한도를 늘려 달라고 해 주세요.</p>')
        project = str(form.get("project", "")).strip()
        if project not in {p["title"] for p in self.vault.index.list(type="project")}:
            project = ""
        # 이관 일꾼이 AI를 기다리는 동안 대기열을 잡고 있으므로 따로 돌린다
        state = await run_in_threadpool(self.queue.add, user.username, project, entries)
        n = sum(1 for it in state["items"] if it["status"] == "pending")
        note = f"노트 {n}건을 받았습니다. 차례로 처리합니다."
        if bad:
            note += " 열지 못한 파일: " + ", ".join(bad)
        return await run_in_threadpool(self._import_page, sid, f'<div class="card">{html.escape(note)}</div>')

    async def import_retry(self, request: Request) -> Response:
        user = self._user(request)
        sid = _sid(self.accounts, request)
        form = await request.form()
        if user and hmac.compare_digest(str(form.get("csrf", "")), _csrf(sid)):
            await run_in_threadpool(self.queue.retry, str(form.get("batch", "")))
        return RedirectResponse("/collect/import", status_code=303)

    def _unique_inbox(self, title: str) -> tuple[str, str]:
        base, n = title, 1
        while (self.vault.root / INBOX / f"{title}.md").exists():
            n += 1
            title = f"{base} ({n})"
        return title, f"{INBOX}/{title}.md"

    def handle_import(self, state: dict, item: dict) -> dict:
        """이관 한 건: 규칙 마스킹 → 로컬 AI 검사 → 수집함. AI가 응답하지 않으면 held로 두고 볼트에 쓰지 않는다."""
        now = datetime.now(self.tz)
        when = now.strftime("%Y-%m-%d %H:%M")
        src = self.queue.source(state["id"], item["rel"])
        text = read_text(src.read_bytes())
        if text is None:
            item["status"], item["note"] = "skipped", "글자를 읽지 못함(원본에만 보관)"
            return item
        if not self.checker:
            item["status"], item["note"] = "held", "로컬 AI가 설정되지 않음"
            return item
        masker = self.flow.masker()
        # 첫 줄에 원래 경로를 붙여 경로 속 값도 같이 가린다
        masked = masker.mask(f"{item['rel']}\n{text}")
        try:
            masked = self.flow.find(masker, masked)
        except CheckFailed:
            item["status"], item["note"] = "held", "로컬 AI 응답이 없어 보류. PC와 Ollama가 켜져 있는지 확인하세요."
            return item
        source = f"import/{state['id']}/{item['rel']}"
        original, _, body = masked.partition("\n")
        short = re.sub(r"[\[\]|#^\\/:*?\"<>]", " ", PurePosixPath(original).stem)
        short = re.sub(r"\s+", " ", short).strip()[:50] or "노트"
        title, rel = self._unique_inbox(f"이관 {short}")
        md_body = (f"## 지시\n\n기존 노트 이관. 내용을 읽고 맞는 종류의 노트로 다시 정리해 주세요. "
                   f"원래 위치는 `{original}`입니다.\n\n## 원본 노트 (가린 사본)\n\n{_fence(body)}\n")
        new_notes, _ = self.flow.resolve(masker.new_values(), md_body, f"[[{title}]]", use_ai=True,
                                         project=state.get("project") or "", clear=masker.clear)
        self.flow.file_asks(masker_asks(masker), md_body, title, state.get("project") or "")
        self.flow.share(md_body, masker.mapping, f"[[{title}]]", state.get("project") or "")
        md_body = link(md_body, {**masker.notes(), **new_notes})
        props = {"type": "inbox", "status": CHECK, "source": "기존 노트 이관", "raw": source,
                 "author": state["user"], "created": now.isoformat(timespec="seconds"), "original": original}
        if state.get("project"):
            props["project"] = f"[[{state['project']}]]"
        props["masked"] = masker.total
        props["ai_check"] = "ok"
        self.flow.save_mapping(source, masker.mapping)
        md = self.flow.render(f"---\n{_dump(props)}\n---\n\n{md_body}", masker.mapping, inbox=True)
        self.vault.system_write(rel, md, state["user"], f"이관: {rel}", expect=None)
        item["status"], item["note"], item["inbox"] = "done", "", rel
        self._check_kick.set()
        return item

    def split_old_logic(self) -> dict:
        """한 번만: 예전에 글 전체가 핵심 로직으로 넘어간 수집물을 지금 규칙으로 다시 나눈다.
        코드는 그 핵심 로직 노트에 남기고, 나머지 글은 수집함 노트로 넣는다. 코드가 없고 '핵심 로직'이라고
        적지도 않았으면 통째로 수집함 노트로 옮긴다. 코드뿐이면 그대로 둔다."""
        mark = self.raw / LOGIC_SPLIT_MARK
        if mark.exists():
            return {}
        done = {"split": 0, "moved": 0}
        for name, props, body in self.private.logic_notes():
            m = _LOGIC_SOURCE.match(str(props.get("source", "")))
            text = body.strip()
            if not m or not text:
                continue
            user = m.group(1)
            segs = self.logic_parts(text, [])
            if segs:
                if not self._rest(text, [], segs):
                    continue
                self.private.set_logic(name, {**props, "split": datetime.now(self.tz).strftime("%Y-%m-%d %H:%M")},
                                       "\n\n".join(segs))
                try:
                    with self._submit_lock:
                        self.process(user, text, "", [], (name, segs))
                except Exception:
                    self.private.set_logic(name, props, text)
                    raise
                done["split"] += 1
            elif not _LOGIC_WORD.search(text[:300]):
                self.private.remove(name)  # 먼저 지워야 이 글이 자기 링크로 가려지지 않는다(원본 폴더에 logic.txt가 남아 있음)
                try:
                    with self._submit_lock:
                        self.process(user, text, "", [])
                except Exception:
                    self.private.set_logic(name, props, text)
                    raise
                done["moved"] += 1
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(datetime.now(self.tz).isoformat(timespec="seconds") + "\n", encoding="utf-8")
        return done

    def start_worker(self):
        self.vault.work_clear_local()
        t = self.queue.worker(self.handle_import, self.gone)
        self._workers.append(t)
        return t

    def close(self, wait: float = 20) -> bool:
        """일꾼을 모두 멈춘다. 아직 하던 일이 끝나지 않았으면 False(조금 뒤 다시 부른다)."""
        self.gone.set()
        for k in (self._queue_kick, self._stt_kick, self._check_kick, self.queue._wake):
            k.set()
        until = time.monotonic() + wait
        for t in self._workers:
            t.join(max(0, until - time.monotonic()))
        return not any(t.is_alive() for t in self._workers)

    def start_maintenance(self, every: float = 1800):
        """예전 노트 한 번 정리, 이후 PC(로컬 AI)가 켜져 있을 때마다 사전 재검사."""
        import threading

        def loop():
            try:
                n = self.flow.migrate()
                if n:
                    print(f"예전 수집함 노트 비밀값 정리: {n}건", flush=True)
                else:  # 시작할 때마다 수집함 노트를 지금 규칙(링크·가린 값 목록·닫힌 코드 블록)으로 맞춘다
                    fixed = self.flow.reconcile()
                    if fixed:
                        print(f"수집함 노트 다시 맞춤: {fixed}건", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"비밀값 정리 오류: {type(e).__name__}: {e}", flush=True)
            try:
                r = self.split_old_logic()
                if any(r.values()):
                    print(f"예전 핵심 로직 다시 나눔: {r}", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"핵심 로직 다시 나누기 오류: {type(e).__name__}: {e}", flush=True)
            while every > 0 and not self.gone.is_set():
                try:
                    n = self.flow.relink_moved()
                    if n:
                        print(f"끊어진 비밀 노트 링크 되살림: {n}건", flush=True)
                except Exception as e:  # noqa: BLE001
                    print(f"비밀 노트 링크 되살리기 오류: {type(e).__name__}: {e}", flush=True)
                try:
                    r = self.flow.tidy()
                    if r["dropped"] or r["moved"]:
                        print(f"잘못 적힌 비밀값 바로잡음: {r}", flush=True)
                except Exception as e:  # noqa: BLE001
                    print(f"비밀값 바로잡기 오류: {type(e).__name__}: {e}", flush=True)
                try:
                    r = self.flow.recheck()
                    if r.get("excluded") or r.get("moved"):
                        print(f"비밀값 재검사: {r}", flush=True)
                except Exception as e:  # noqa: BLE001 일꾼은 죽지 않는다
                    print(f"비밀값 재검사 오류: {type(e).__name__}: {e}", flush=True)
                try:
                    n = self.recheck_failed()
                    if n:
                        print(f"AI 검사 실패했던 수집물 다시 검사: {n}건", flush=True)
                except Exception as e:  # noqa: BLE001
                    print(f"수집물 AI 재검토 오류: {type(e).__name__}: {e}", flush=True)
                self.gone.wait(every)

        t = threading.Thread(target=loop, name=f"note-secrets-{self.space}", daemon=True)
        self._workers.append(t)
        t.start()
        return t

    # --- 이미 노트에 들어간 비밀값 찾아 가리기 ---
    def _swept(self, recs: list[dict]) -> None:
        """가린 것이 있으면 알림함에 한 건으로 남긴다. 아직 안 읽은 앞의 알림은 이것으로 바꾼다."""
        from ..push import PushStore

        notes: dict[str, Counter] = {}
        for r in recs:
            notes.setdefault(Path(r["path"]).stem, Counter())[r["label"].removeprefix("🔒").rsplit(" ", 1)[0]] += 1
        lines = [f"{t}: " + ", ".join(f"{k} {n}개" for k, n in c.items()) for t, c in notes.items()]
        if len(lines) > 5:
            lines = [*lines[:5], f"그 밖에 노트 {len(lines) - 5}개"]
        store = PushStore(self.settings.push_path, self.settings.public_url)
        for a in store.alerts(self.space, 500):
            if a["kind"] == "swept" and a["read_at"] is None:
                store.mark_read(self.space, alert_id=a["id"])
        store.record(self.space, key="swept", kind="swept", title=f"노트에서 비밀값 {len(recs)}개를 가렸어요",
                     body="\n".join(lines), url="/alerts#masked", status="sent")

    def _tell_asks(self) -> int:
        """'확인 필요'에 새로 들어온 값을 한 건으로 묶어 한 번만 알린다."""
        from ..push import PushStore

        rows = self.private.asks()
        fresh = [r for r in rows if not r["told"] and (r["tried"] or not self.checker)]
        if not fresh:
            return 0
        store = PushStore(self.settings.push_path, self.settings.public_url)
        for a in store.alerts(self.space, 500):
            if a["kind"] == "ask" and a["read_at"] is None:
                store.mark_read(self.space, alert_id=a["id"])
        store.record(self.space, key="ask", kind="ask", title=f"확인할 값 {len(rows)}개가 있어요",
                     body="무슨 값인지 몰라 가려만 두었어요. 분류와 이름을 정하거나 '비밀 아님'을 눌러 주세요.",
                     url="/collect/secret#ws-check", status="sent")
        for r in fresh:
            self.private.ask_update(r["id"], told=True)
        return len(fresh)

    def start_sweep(self, every: float = 120):
        def loop():
            while not self.gone.is_set():
                try:
                    n = self.sweep.run()
                    if n:
                        print(f"노트에서 비밀값 가림: {n}개", flush=True)
                    self._tell_asks()
                except Exception as e:  # noqa: BLE001 일꾼은 죽지 않는다
                    print(f"비밀값 찾기 오류: {type(e).__name__}: {e}", flush=True)
                self.gone.wait(every)

        t = threading.Thread(target=loop, name=f"note-sweep-{self.space}", daemon=True)
        self._workers.append(t)
        t.start()
        return t

    def swept_html(self, csrf: str, notice: str = "") -> str:
        """알림 화면에서 '비밀값'만 볼 때의 노트별 목록. 가려 둔 값은 '값 보기'를 눌러야 따로 받아 온다."""
        esc = html.escape
        rows = self.sweep.view()
        if not rows:
            return f'<div id="mkbox" data-n="0">{notice}</div>'
        notes: dict[str, list[dict]] = {}
        for r in rows:
            notes.setdefault(r["path"], []).append(r)
        cards = []
        for rs in notes.values():
            items = back = ""
            n_back = 0
            for r in reversed(rs):  # 노트에 나온 차례대로
                at = datetime.fromisoformat(r["at"])
                if r["state"] == "off":
                    n_back += 1
                    why = "직접 '비밀 아님'을 누름" if r["why"].startswith("사람이 비밀 해제") else r["why"]
                    back += (f'<li><span><code>{esc(r["value"])}</code> {esc(KIND_LABEL.get(r["kind"], r["kind"]))}로 가렸던 값'
                             f'<small>{at.month}월 {at.day}일에 가림{" · 되돌린 이유: " + esc(why) if why else ""}</small></span></li>')
                    continue
                more = [f"{at.month}월 {at.day}일에 가림"]
                if m := re.fullmatch(r"\d{4}-(\d\d)-(\d\d)", r["since"]):
                    more.append(f"{int(m.group(1))}월 {int(m.group(2))}일부터 노트에 있었음")
                if r["count"] > 1:
                    more.append(f'이 노트에 {r["count"]}곳')
                label = esc(r["label"].removeprefix("🔒"))
                name = f' {esc(r["name"])}' if r["name"] and r["name"] != KIND_LABEL.get(r["kind"]) else ""
                pre, post = r["line"]
                line = f'<span class="mkl">{esc(pre)}<mark>{label}</mark>{esc(post)}</span>' if pre.strip() or post.strip() else ""
                btn = "" if r["kind"] == "logic" else (
                    f'<button type="button" class="linkbtn" data-mk="{r["id"]}" data-show>값 보기</button>'
                    f'<button type="button" class="linkbtn" data-mk="{r["id"]}">비밀 아님</button>')
                to = f'비밀 노트: <a href="{_q(r["note"])}">{esc(r["note"])}</a>' if r["note"] else (
                    '<a href="/collect/secret#ws-check">무엇인지 정해 주세요</a>' if ASK_KO in r["label"] else "어느 고객사 값인지 몰라 가리기만 했어요")
                items += (f'<li><span><b>{label}</b>{name}{line}<code class="mkv" hidden></code>'
                          f'<span class="mkt">{to}</span><small>{" · ".join(more)}</small></span><span class="mkb">{btn}</span></li>')
            if back:
                back = f'<details class="mkr"><summary>비밀이 아니라서 되돌린 값 {n_back}개</summary><ul>{back}</ul></details>'
            cards.append(f'<div class="card mkc"{feed.at(feed.stamp(rs[0]["at"], self.tz))}><a href="/notes/n/{esc(str(rs[0]["ref"]))}"><b>{esc(rs[0]["title"])}</b></a>'
                         + (f"<ul>{items}</ul>" if items else "") + back + "</div>")
        old = (f'<details class="lsec tail"><summary>이전 것 {len(cards) - 5}건</summary>{"".join(cards[5:])}</details>'
               if len(cards) > 5 else "")
        return (f'<div id="mkbox" data-n="{len(rows)}" data-csrf="{csrf}">{notice}{"".join(cards[:5])}{old}</div>')

    async def swept(self, request: Request) -> Response:
        if not self._ws_user(request):
            return PlainTextResponse("login required", status_code=401)
        return HTMLResponse(await run_in_threadpool(self.swept_html, self._desk_csrf(request)),
                            headers={"Cache-Control": "no-store"})

    @_locked(json_reply=True)
    async def swept_undo(self, request: Request) -> Response:
        user, csrf = self._ws_user(request), self._desk_csrf(request)
        if not user:
            return JSONResponse({"error": "로그인이 필요해요."}, status_code=401)
        form = await request.form()
        if not hmac.compare_digest(str(form.get("csrf", "")), csrf):
            return JSONResponse({"error": "요청이 만료됐어요. 새로고침해 주세요."}, status_code=403)
        try:
            if form.get("op") == "show":
                value = await run_in_threadpool(self.sweep.value_of, str(form.get("id", "")))
                return JSONResponse({"value": value}, headers={"Cache-Control": "no-store"})
            await run_in_threadpool(self.sweep.not_secret, user.username, str(form.get("id", "")))
        except NoteError as e:
            return JSONResponse({"error": e.message}, status_code=400)
        return HTMLResponse(await run_in_threadpool(self.swept_html, csrf, '<p class="flash">되돌렸어요. 이 값은 다시 가리지 않아요.</p>'),
                            headers={"Cache-Control": "no-store"})

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/collect", self.index, methods=["GET"]),
            Route("/collect", self.submit, methods=["POST"]),
            Route("/collect/share", self.shared, methods=["GET", "POST"]),
            Route("/collect/share/drop", self.share_drop, methods=["POST"]),
            Route("/collect/status", self.status, methods=["GET"]),
            Route("/collect/check", self.check, methods=["GET", "POST"]),
            Route("/collect/swept", self.swept, methods=["GET"]),
            Route("/collect/swept", self.swept_undo, methods=["POST"]),
            Route("/collect/status.js", self.status_js, methods=["GET"]),
            Route("/collect/queue", self.queue_post, methods=["POST"]),
            Route("/collect/login", self.login, methods=["POST"]),
            Route("/collect/logout", self.logout, methods=["POST"]),
            Route("/collect/health", self.health, methods=["GET"]),
            Route("/collect/collect.js", self.script, methods=["GET"]),
            Route("/collect/form", self.form_part, methods=["GET"]),
            Route("/collect/import", self.import_index, methods=["GET"]),
            Route("/collect/import", self.import_submit, methods=["POST"]),
            Route("/collect/import/retry", self.import_retry, methods=["POST"]),
            Route("/collect/recheck", self.recheck, methods=["GET", "POST"]),
            Route("/collect/audio", self.audio_info, methods=["GET"]),
            Route("/collect/audio/file", self.audio_file, methods=["GET"]),
            Route("/collect/secret", self.ws_index, methods=["GET"]),
            Route("/collect/secret/new", self.ws_new, methods=["POST"]),
            Route("/collect/secret/edit", self.ws_edit, methods=["GET"]),
            Route("/collect/secret/save", self.ws_save, methods=["POST"]),
            Route("/collect/secret/ai", self.ws_ai, methods=["POST"]),
            Route("/collect/secret/ask", self.ws_ask, methods=["POST"]),
            Route("/collect/secret/action", self.ws_action, methods=["POST"]),
            Route("/collect/secret.js", self.ws_script, methods=["GET"]),
        ], exception_handlers={405: back_to_page})


class IntakeRouter:
    """여러 공간의 수집 페이지. 로그인·로그아웃은 같이 쓰고, 나머지는 로그인한 계정의 공간으로 보낸다.

    공간별 IntakeApp(볼트·비밀 노트·원본·이관 대기열·일꾼)은 처음 쓸 때 만든다. 시작할 때 있는 공간은 미리 연다.
    """

    def __init__(self, settings: Settings, accounts: Accounts | None = None, spaces: Spaces | None = None,
                 apps: dict[str, IntakeApp] | None = None):
        self.settings = settings
        self.accounts = accounts or Accounts(settings.auth_db)
        self.spaces = spaces or Spaces(settings)
        self._apps: dict[str, IntakeApp] = dict(apps or {})
        self._lock = threading.Lock()
        self._recheck: float | None = None  # start() 뒤에는 새 공간도 일꾼을 띄운다

    def space_app(self, name: str | None) -> IntakeApp:
        name = self.spaces.key(name)
        with self._lock:
            app = self._apps.get(name)
            if app is None:
                if not self.spaces.exists(name):
                    raise NoteError("no_space", f"공간 '{name}'이 없습니다. 관리자에게 공간을 만들어 달라고 하세요.")
                paths = self.spaces.paths(name)
                vault = self.spaces.vault(name, secret_hashes=None)
                app = IntakeApp(self.settings, vault, self.accounts, paths)
                self._apps[name] = app
                if self._recheck is not None:
                    app.start_worker()
                    app.start_queue()
                    app.start_stt()
                    app.start_check()
                    app.start_maintenance(self._recheck)
                    app.start_sweep()
            return app

    def start(self, recheck_every: float = 1800) -> None:
        """이미 연 공간과 디스크에 있는 공간 모두 이관 일꾼과 비밀값 재검사를 띄운다."""
        with self._lock:
            self._recheck = recheck_every
            opened = list(self._apps.values())
        for app in opened:
            app.start_worker()
            app.start_queue()
            app.start_stt()
            app.start_check()
            app.start_maintenance(recheck_every)
            app.start_sweep()
        for name in self.spaces.names():
            try:
                self.space_app(name)
            except (NoteError, ValueError, OSError) as e:
                print(f"공간 {name} 수집 준비 실패: {e}", flush=True)

        def loop():
            n = 0
            while True:
                try:
                    self.sweep_left()
                except Exception as e:  # noqa: BLE001 일꾼은 죽지 않는다
                    print(f"나간 회원 정리 오류: {type(e).__name__}: {e}", flush=True)
                if n % 10 == 0:
                    try:
                        self.check_quotas()
                    except Exception as e:  # noqa: BLE001
                        print(f"용량 한도 확인 오류: {type(e).__name__}: {e}", flush=True)
                n += 1
                time.sleep(60)

        threading.Thread(target=loop, name="note-left", daemon=True).start()

    def llm_waiting(self) -> int:
        """로컬 AI를 기다리는 자료 수(모든 공간의 받아쓰기와 1차 정리)."""
        with self._lock:
            apps = list(self._apps.values())
        return sum(len(app.llm_waiting()) for app in apps)

    def start_llm_watch(self, watch, every: float = 60) -> None:
        """로컬 AI가 답하는지와 기다리는 자료 수를 적어 둔다. 알리는 일은 watch가 한다."""
        s = self.settings
        if not (s.llm_url and s.llm_model):
            return
        checker = LocalChecker(s.llm_url, s.llm_model, s.llm_timeout)

        def loop():
            while True:
                try:
                    watch.llm(checker.ping(), self.llm_waiting())
                except Exception as e:  # noqa: BLE001 일꾼은 죽지 않는다
                    print(f"로컬 AI 확인 오류: {type(e).__name__}: {e}", flush=True)
                time.sleep(every)

        threading.Thread(target=loop, name="note-llm-watch", daemon=True).start()

    def sweep_left(self, now: float | None = None) -> int:
        """나간 회원: 지우기 사흘 전에 관리자에게 알리고, 보관 기간이 지나면 노트·비밀 노트·원본까지 지운다."""
        from ..gateway.logins import LoginAlerts
        from ..push import PushStore

        s = self.settings
        members = Members(self.accounts, self.spaces)
        push = PushStore(s.push_path, s.public_url)

        def warn(u) -> None:
            d = datetime.fromtimestamp(erase_at(u), ZoneInfo(s.tz))
            what = "노트가 모두 지워져요" if members.notes_go(u) else "계정이 지워져요"
            LoginAlerts(push, s.default_space, s.tz).admins(
                self.accounts, u.username, f"나간 회원 {u.username}의 {what}",
                f"{d.month}월 {d.day}일에 지워요. 그전에는 회원 관리에서 되살릴 수 있어요.", "/admin#left")

        return members.sweep(self._close_space, push, warn, now)

    def check_quotas(self) -> int:
        """용량 한도의 80%를 넘거나 다 찬 회원에게 알린다."""
        from ..gateway.logins import LoginAlerts
        from ..push import PushStore

        s = self.settings
        return Quotas(self.accounts, self.spaces).check(
            LoginAlerts(PushStore(s.push_path, s.public_url), s.default_space, s.tz).quota)

    def _close_space(self, name: str) -> bool:
        with self._lock:
            app = self._apps.get(name)
        if app is not None and not app.close():
            return False
        with self._lock:
            self._apps.pop(name, None)
        return True

    def _route(self, handler: str):
        async def endpoint(request: Request) -> Response:
            user = self.accounts.session_user(_sid(self.accounts, request))
            try:
                app = self.space_app(user.space if user else None)
            except NoteError as e:
                return self.space_app(None)._page(f'<p class="flash err">{html.escape(e.message)}</p>', 404)
            return await getattr(app, handler)(request)

        return endpoint

    async def shared(self, request: Request) -> Response:
        """로그인이 풀린 기기에서 온 공유도 그 기기 주인의 공간에 담아 둔다."""
        try:
            user = self.space_app(None)._share_owner(request)
            return await self.space_app(user.space if user else None).shared(request)
        except NoteError:
            return RedirectResponse("/collect?share=login", status_code=303)

    def app(self) -> Starlette:
        r = self._route
        return Starlette(routes=[
            Route("/collect", r("index"), methods=["GET"]),
            Route("/collect", r("submit"), methods=["POST"]),
            Route("/collect/share", self.shared, methods=["GET", "POST"]),
            Route("/collect/share/drop", r("share_drop"), methods=["POST"]),
            Route("/collect/status", r("status"), methods=["GET"]),
            Route("/collect/check", r("check"), methods=["GET", "POST"]),
            Route("/collect/swept", r("swept"), methods=["GET"]),
            Route("/collect/swept", r("swept_undo"), methods=["POST"]),
            Route("/collect/status.js", r("status_js"), methods=["GET"]),
            Route("/collect/queue", r("queue_post"), methods=["POST"]),
            Route("/collect/login", r("login"), methods=["POST"]),
            Route("/collect/logout", r("logout"), methods=["POST"]),
            Route("/collect/health", r("health"), methods=["GET"]),
            Route("/collect/collect.js", r("script"), methods=["GET"]),
            Route("/collect/form", r("form_part"), methods=["GET"]),
            Route("/collect/import", r("import_index"), methods=["GET"]),
            Route("/collect/import", r("import_submit"), methods=["POST"]),
            Route("/collect/import/retry", r("import_retry"), methods=["POST"]),
            Route("/collect/recheck", r("recheck"), methods=["GET", "POST"]),
            Route("/collect/audio", r("audio_info"), methods=["GET"]),
            Route("/collect/audio/file", r("audio_file"), methods=["GET"]),
            Route("/collect/secret", r("ws_index"), methods=["GET"]),
            Route("/collect/secret/new", r("ws_new"), methods=["POST"]),
            Route("/collect/secret/edit", r("ws_edit"), methods=["GET"]),
            Route("/collect/secret/save", r("ws_save"), methods=["POST"]),
            Route("/collect/secret/ai", r("ws_ai"), methods=["POST"]),
            Route("/collect/secret/ask", r("ws_ask"), methods=["POST"]),
            Route("/collect/secret/action", r("ws_action"), methods=["POST"]),
            Route("/collect/secret.js", r("ws_script"), methods=["GET"]),
        ], exception_handlers={405: back_to_page})


# 넣는 동안 로딩 가림막: 두 번 누르기를 막고, 지난 시간을 보여 준다(로컬 AI 확인이 길 수 있다).
COLLECT_JS = r"""'use strict';
(function () {
  const busy = document.querySelector('.busy');
  if (!busy) return;
  let timer = null;
  document.querySelectorAll('form.form').forEach(f => f.addEventListener('submit', ev => {
    if (f.dataset.sent) { ev.preventDefault(); return; }
    f.dataset.sent = '1';
    f.querySelectorAll('button').forEach(b => { b.disabled = true; });
    const imp = f.action.indexOf('/import') >= 0, re = f.action.indexOf('/recheck') >= 0;
    busy.querySelector('.bt').textContent = imp ? '올리는 중이에요' : re ? 'AI가 다시 확인하는 중이에요' : '올리는 중이에요';
    if (!imp && !re) busy.querySelector('.bm').textContent = '다 올라가면 바로 끝나요. 가리기와 받아쓰기는 뒤에서 이어져요.';
    if (imp) busy.querySelector('.bm').textContent = '파일을 올리고 있어요. 이관은 올린 뒤 한 건씩 차례로 처리돼요.';
    busy.hidden = false;
    const t0 = Date.now(), st = busy.querySelector('.bs');
    timer = setInterval(() => {
      const s = Math.floor((Date.now() - t0) / 1000);
      st.textContent = s + '초 지남' + (s >= 60 ? ' · 아직 처리 중이에요. 창을 닫지 말아 주세요' : '');
    }, 1000);
  }));
  window.addEventListener('pageshow', () => {  // 뒤로 가기로 돌아왔을 때 가림막이 남지 않게
    busy.hidden = true; if (timer) clearInterval(timer);
    document.querySelectorAll('form.form').forEach(f => { delete f.dataset.sent;
      f.querySelectorAll('button').forEach(b => { b.disabled = false; }); });
  });
})();
"""


# 알림 화면의 '확인 대기'와 '넣기 처리' 줄들(한 목록에 섞이고, 구분 필터는 /notes/push.js). 처음 한 번 불러오고, 진행 중인 것이 있는 동안만 5초마다 새로 고친다
STATUS_JS = r"""'use strict';
(function () {
  const $ = id => document.getElementById(id);
  const put = (id, h) => { const b = $(id); if (b) b.outerHTML = h; };
  const get = async u => { const r = await fetch(u, {credentials: 'same-origin'}); if (!r.ok) throw new Error(r.status); return r.text(); };
  const chip = (f, n) => { const c = document.querySelector('#afilt a[data-f=' + f + '] .n'); if (c) c.textContent = +n || ''; };
  const lost = (id, why) => { const b = $(id); if (!b) return; delete b.dataset.wait; b.innerHTML = '<p class="flash err"></p>'; b.firstChild.textContent = why; };
  // '본 알림 지우기'는 끝난 넣기 처리도 함께 지운다. 그 목록은 수집 쪽에 있어 먼저 비우고 이어서 보낸다
  const clr = $('clr'), had = clr && !clr.hidden;
  const done = () => { const f = $('feed').dataset.f; return ['all', 'put'].includes(f) && $('cstat') ? +$('cstat').dataset.done || 0 : 0; };
  if (clr) {
    new MutationObserver(() => { clr.hidden = !had && !done(); }).observe($('feed'), {childList: true, subtree: true, attributes: true, attributeFilter: ['data-f']});
    clr.addEventListener('submit', async ev => {
      const a = $('cstat') && $('cstat').querySelector('.putbar input[name=action][value=clear]'), n = done();
      if (clr.dataset.sent || !n || !a) return;
      ev.preventDefault(); clr.dataset.sent = '1';
      try { const r = await fetch('/collect/queue', {method: 'POST', body: new FormData(a.form), credentials: 'same-origin', headers: {'X-Part': '1'}});
        if (r.ok) clr.elements.put.value = n; } catch (e) { /* 알림만 지운다 */ }
      clr.requestSubmit(clr.querySelector('button'));
    });
  }
  async function load(first) {
    try {
      const was = $('cstat') && 'live' in $('cstat').dataset;
      put('cstat', await get('/collect/status')); chip('put', $('cstat').dataset.n);
      return was;
    } catch (e) { if (first) lost('cstat', '넣기 처리 상황을 불러오지 못했어요. 잠시 뒤 새로고침해 주세요.'); }
  }

  // --- 확인 대기 ---
  const boxes = () => [...document.querySelectorAll('#ckbox .ckc > input[type=checkbox]')];
  const picked = () => boxes().filter(x => x.checked);
  const editing = () => { const b = $('ckbox'); return b && (b.dataset.busy || b.querySelector('.ed:not([hidden]), .orig:not([hidden])')); };
  function count() {
    const b = $('ckbox'), go = b && b.querySelector('.ckgo');
    if (b) chip('check', b.dataset.n);
    if (!go) return;
    const n = picked().length;
    b.querySelector('.ckbar b').textContent = n + '건'; b.querySelector('.ckbar').classList.toggle('has', n > 0);
    go.disabled = !n; go.textContent = n ? n + '건 정리' : '정리';
    boxes().forEach(x => x.closest('.ckc').classList.toggle('on', x.checked));
    b.querySelector('[data-ck=all]').textContent = n && n === boxes().length ? '모두 풀기' : '모두 고르기';
  }
  function show(h, keep) {
    put('ckbox', h);
    const all = boxes();
    all.forEach(x => { x.checked = keep.includes(x.value); });
    count();
  }
  async function check(first) {
    try {
      const h = await get('/collect/check');
      if (!first && editing()) return;
      show(h, picked().map(x => x.value));
      if (first && boxes().length === 1 && $('feed').dataset.f === 'check') { boxes()[0].checked = true; count(); }
    } catch (e) { if (first) lost('ckbox', '확인할 자료를 불러오지 못했어요. 잠시 뒤 새로고침해 주세요.'); }
  }
  async function copy(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch (e) { /* 아래 방법으로 */ }
    const t = document.createElement('textarea'); t.value = text; t.style.position = 'fixed'; t.style.opacity = '0';
    document.body.appendChild(t); t.select();
    let ok = false; try { ok = document.execCommand('copy'); } catch (e) { /* 직접 복사 */ }
    t.remove(); return ok;
  }
  async function send(data, keep) {
    const b = $('ckbox'); b.dataset.busy = '1';
    b.querySelectorAll('button').forEach(x => { x.disabled = true; });
    try {
      const r = await fetch('/collect/check', {method: 'POST', body: data, credentials: 'same-origin'});
      if (r.ok) { show(await r.text(), keep); return ''; }
      let why = ''; try { why = (await r.json()).error; } catch (e) { /* 아래 문구 */ }
      throw new Error(why || '처리하지 못했어요. 다시 시도해 주세요.');
    } catch (e) {
      delete b.dataset.busy; b.querySelectorAll('button').forEach(x => { x.disabled = false; }); count();
      return e instanceof TypeError ? '서버에 연결하지 못했어요. 다시 시도해 주세요.' : e.message;
    }
  }
  const fail = why => { const b = $('ckbox'); let p = b.querySelector('.ckerr');
    if (!p) { p = document.createElement('p'); p.className = 'flash err ckerr'; p.setAttribute('role', 'alert'); b.querySelector('.ckbar').before(p); }
    p.textContent = why; p.scrollIntoView({block: 'center'}); };
  const form = (action, ids) => { const f = new FormData(); f.append('csrf', $('ckbox').dataset.csrf); f.append('action', action); ids.forEach(i => f.append('id', i)); return f; };
  document.addEventListener('change', ev => { if (ev.target.matches('#ckbox .ckc > input')) count(); });
  document.addEventListener('click', async ev => {
    const c = ev.target.closest('[data-copy]');
    if (c) { const ok = await copy(c.dataset.copy), was = c.textContent; c.textContent = ok ? '복사했어요' : '복사하지 못했어요';
      setTimeout(() => { c.textContent = was; }, 2000); return; }
    const t = ev.target.closest('#ckbox [data-ck]');
    if (!t) return;
    const card = t.closest('.ckc'), act = t.dataset.ck;
    if (act === 'all') { const on = picked().length !== boxes().length; boxes().forEach(x => { x.checked = on; }); count(); }
    else if (act === 'edit') { const f = card.querySelector('.ed'); f.hidden = !f.hidden; if (f.hidden) f.reset(); else f.querySelector('[name=title]').focus(); }
    else if (act === 'untodo') t.closest('.todo').remove();
    else if (act === 'orig') {
      const p = card.querySelector('.orig'); p.hidden = !p.hidden; t.textContent = p.hidden ? '원문 보기' : '원문 접기';
      if (!p.hidden && !p.textContent) { p.textContent = '불러오는 중…';
        try { p.textContent = await get('/collect/check?orig=' + card.dataset.id); } catch (e) { p.textContent = '원문을 불러오지 못했어요.'; } }
    } else if (act === 'drop') {
      const why = await send(form('drop', [card.dataset.id]), picked().map(x => x.value)); if (why) fail(why);
    } else if (act === 'go' || act === 'one') {  // 고른 것 모두, 또는 그 카드 하나
      const on = act === 'one' ? [card.querySelector('input[type=checkbox]')] : picked(), ask = $('ckbox').dataset.ask.replace('{n}', on.map(x => x.dataset.no).join(', '));
      const auto = 'auto' in $('ckbox').dataset;  // 내 Claude가 바로 정리한다
      const ok = auto ? null : copy(ask);  // 누른 순간에 복사해야 브라우저가 허락한다
      if (auto) t.textContent = '맡기는 중…';
      const why = await send(form('approve', on.map(x => x.value)), act === 'one' ? picked().map(x => x.value).filter(v => v !== card.dataset.id) : []);
      if (why) { t.textContent = act === 'one' ? '정리' : t.textContent; fail(why); return; }
      const m = document.querySelector('#ckbox .cpmsg');
      if (auto) ($('ckbox').querySelector('.flash') || $('ckbox')).scrollIntoView({block: 'center'});
      else if (m) { m.textContent = await ok ? '복사해 두었어요.' : '자동으로 복사하지 못했어요. 아래 글을 복사해 주세요.'; m.closest('.asked').scrollIntoView({block: 'nearest'}); }
      load(false);
    }
  });
  document.addEventListener('submit', async ev => {
    const f = ev.target;
    if (f.matches && f.matches('#ckbox .ed')) {
      ev.preventDefault(); ev.stopPropagation();
      const why = await send(new FormData(f), picked().map(x => x.value));
      if (why) { const p = f.querySelector('.cerr'); p.textContent = why; p.hidden = false; }
      return;
    }
    const b = f.closest && f.closest('#cstat');  // 취소·다시 시도·목록 지우기: 이 구획만 바꾼다
    if (!b) return;
    ev.preventDefault(); ev.stopPropagation(); b.dataset.busy = '1';
    f.querySelectorAll('button').forEach(x => { x.disabled = true; });
    try {
      const r = await fetch(f.getAttribute('action'), {method: 'POST', body: new FormData(f), credentials: 'same-origin', headers: {'X-Part': '1'}});
      if (!r.ok) throw new Error(r.status);
      put('cstat', await r.text()); chip('put', $('cstat').dataset.n);
    } catch (e) { delete b.dataset.busy; f.querySelectorAll('button').forEach(x => { x.disabled = false; }); }
  }, true);

  // --- 가린 비밀값 ---
  function masked(h) { put('mkbox', h); }
  (async () => {
    try { masked(await get('/collect/swept')); } catch (e) { /* 알림 줄은 그대로 보인다 */ }
  })();
  document.addEventListener('click', async ev => {
    const t = ev.target.closest('#mkbox [data-mk]');
    if (!t) return;
    const b = $('mkbox'), f = new FormData(); f.append('csrf', b.dataset.csrf); f.append('id', t.dataset.mk);
    const was = t.textContent, show = 'show' in t.dataset;
    if (show) {
      f.append('op', 'show');
      const v = t.closest('li').querySelector('.mkv');
      if (!v.hidden) { v.hidden = true; v.textContent = ''; t.textContent = '값 보기'; return; }
    }
    b.querySelectorAll('button').forEach(x => { x.disabled = true; }); if (!show) t.textContent = '되돌리는 중…';
    let d = {};
    try {
      const r = await fetch('/collect/swept', {method: 'POST', body: f, credentials: 'same-origin'});
      if (r.ok && !show) { masked(await r.text()); return; }
      d = await r.json();
    } catch (e) { /* 아래 문구 */ }
    b.querySelectorAll('button').forEach(x => { x.disabled = false; }); t.textContent = was;
    let p = b.querySelector('.err');
    if (show && d.value !== undefined) { if (p) p.remove(); const v = t.closest('li').querySelector('.mkv');
      v.textContent = d.value; v.hidden = false; t.textContent = '값 숨기기'; return; }
    if (!p) { p = document.createElement('p'); p.className = 'flash err'; p.setAttribute('role', 'alert'); b.prepend(p); }
    p.textContent = d.error || (show ? '값을 불러오지 못했어요.' : '되돌리지 못했어요.') + ' 다시 시도해 주세요.';
    if (d.unlock) { const a = document.createElement('a'); a.href = d.unlock; a.target = '_blank'; a.textContent = ' 인증하기'; p.append(a); }
  });

  load(true); check(true);
  setInterval(async () => {
    if (document.hidden) return;
    const s = $('cstat'), k = $('ckbox');
    const run = s && 'live' in s.dataset && !s.dataset.busy;
    if (run) await load(false);
    if ((run || (k && 'live' in k.dataset)) && !editing()) check(false);
  }, 5000);
})();
"""
