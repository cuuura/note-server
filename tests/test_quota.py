"""용량 한도와 관리 기록."""

import re
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from note_server import __main__ as cli
from note_server.core.usage import save_raw
from note_server.gateway.audit import AdminLog
from note_server.gateway.members import DAY, KEEP_DAYS
from note_server.gateway.quota import FULL, GB, WARN, Quotas, Room, size_ko
from note_server.intake.app import IntakeRouter
from note_server.push import PushStore

from .test_members import _member, _new, srv  # noqa: F401
from .test_spaces import PW

MB = 1024 ** 2
JS = {"Accept": "application/json"}


def _log(srv, **kw):
    return [(r["actor"], r["text"].replace("{}", r["target"]), r["detail"]) for r in AdminLog(srv.accounts).rows(**kw)]


@pytest.fixture
def intake(srv):
    """엄마의 수집 화면. 원본 폴더에 넣은 만큼 쓴 양이 는다."""
    raw = _member(srv).raw
    data = srv.settings.auth_db.parent
    router = IntakeRouter(replace(srv.settings, private_dir=data / "private", raw_dir=data / "raw"), srv.accounts)
    c = TestClient(router.app(), base_url="http://localhost", follow_redirects=False)
    r = c.post("/collect/login", data={"username": "mom", "password": PW})
    assert r.status_code == 303, r.text

    def fill(n):
        (raw / "큰.bin").write_bytes(b"x" * n)

    def csrf():
        return re.search(r'name="csrf" value="([^"]+)"', c.get("/collect").text).group(1)

    return SimpleNamespace(c=c, router=router, raw=raw, fill=fill, csrf=csrf, q=Quotas(srv.accounts, srv.spaces),
                           app=router.space_app("mom"))


def test_room():
    assert [Room(100, n).level for n in (0, 79, 80, 99, 100, 130)] == [0, 0, WARN, WARN, FULL, FULL]
    assert Room(0, 10 ** 15).fits(10 ** 15) and not Room(0, 5).bar()
    assert Room(100, 90).fits(10) and not Room(100, 90).fits(11) and not Room(100, 100).fits(0)
    assert (size_ko(0), size_ko(5 * GB)) == ("무제한", "5GB")
    assert "width:100%" in Room(100, 130).bar()


def test_admin_sets_limits(srv):
    boss, tok, _ = srv.login("boss")
    p = _member(srv)
    page = boss.get("/admin/usage").text
    assert "새 회원의 기본 한도" in page and "/ 무제한" in page and '<div class="qbar">' not in page
    save_raw(srv.settings.auth_db.parent, "mom", p.raw)

    def post(**kw):
        return boss.post("/admin/usage", data={"csrf": tok, **kw}).text

    assert "mom의 한도: 1GB" in post(s="mom", limit=str(GB))
    assert '<div class="qbar">' in boss.get("/admin/usage").text and Quotas(srv.accounts, srv.spaces).limit("mom") == GB
    assert "한도를 골라" in post(s="mom", limit="7") and "없는 공간" in post(s="nope", limit=str(GB))
    assert "만료" in boss.post("/admin/usage", data={"csrf": "x", "s": "mom", "limit": "0"}).text
    # 기본 한도는 그 뒤에 들어온 회원에게만
    post(s="", limit=str(5 * GB))
    q = Quotas(srv.accounts, srv.spaces)
    assert (q.default, q.limit("mom"), q.limit("main")) == (5 * GB, GB, 0)
    srv.members.join(srv.members.invite("", "boss"), "dad", PW)
    boss.post("/admin/user/add", data={"csrf": tok, "username": "sis", "space": "__new__", "kind": "person"})
    assert (q.limit("dad"), q.limit("sis")) == (5 * GB, 5 * GB)
    assert _log(srv, kind="quota") == [("boss", "새 회원의 기본 한도를 바꿈", "무제한 → 5GB"),
                                       ("boss", "mom의 용량 한도를 바꿈", "무제한 → 1GB")]
    mom, mtok, _ = srv.login("mom")
    assert mom.post("/admin/usage", data={"csrf": mtok, "s": "mom", "limit": "0"}).status_code == 403


def test_member_sees_own_space(srv):
    _member(srv)
    mom, _, _ = srv.login("mom")
    page = mom.get("/notes/settings").text
    box = page[page.index('id="space"'):]
    assert "저장 공간" in box and "넣은 원본" in box and "더 필요하면" not in box
    Quotas(srv.accounts, srv.spaces).set("mom", GB)
    assert "1GB 중 0%" in mom.get("/notes/settings").text


def test_full_space_takes_text_only(srv, intake):
    c, tok = intake.c, intake.csrf()
    used = intake.q.measure("mom").total
    intake.q.set("mom", used + 2 * MB)

    def put(memo="", size=0):
        files = [("files", ("로그.log", b"a" * size))] if size else None
        return c.post("/collect", headers=JS, data={"csrf": tok, "memo": memo}, files=files)

    assert put(size=100).json()["ok"]
    r = put(size=3 * MB)
    assert r.status_code == 413 and "남은 저장 공간" in r.json()["html"]
    intake.fill(3 * MB)
    r = put("메모", 10)
    assert r.status_code == 413 and "가득 차서" in r.json()["html"]
    assert put("글은 들어간다").json()["ok"]
    intake.app.quotas._seen.clear()
    page = c.get("/collect").text
    assert "저장 공간이 가득 찼어요" in page and 'data-full="1"' in page and "multiple disabled" in page
    # 공유한 파일은 담지 않고, 공유한 긴 글은 담아서 넣을 수 있다
    r = c.post("/collect/share", files=[("files", ("사진.png", b"p" * 10))], data={"title": ""})
    assert r.headers["location"] == "/collect?share=full" and not intake.app._held("mom")
    assert c.post("/collect/share", files={"x": ("", b"")}, data={"text": "긴 글 " * 100}).headers["location"] == "/collect"
    (held, _), = intake.app._held("mom")
    assert c.post("/collect", headers=JS, data={"csrf": tok, "memo": "", "held": held.name}).json()["ok"]
    # 이관도 파일이라 막는다
    intake.app.checker = SimpleNamespace(ping=lambda: True)
    r = c.post("/collect/import", data={"csrf": tok}, files=[("files", ("a.md", b"# a"))])
    assert "이관할 수 없어요" in r.text and not intake.app.queue.batches()
    intake.app.checker = None
    # 한도를 늘리면 바로 풀린다
    intake.q.set("mom", 0)
    assert put(size=3 * MB).json()["ok"] and "nospace\"" not in c.get("/collect").text


def test_alert_once_per_level(srv, intake):
    q, base = intake.q, intake.q.measure("mom").total
    assert intake.router.check_quotas() == 0  # 무제한
    q.set("mom", 10 * MB + base)

    def alerts():
        return [a["title"] for a in PushStore(srv.settings.push_path).alerts("mom", username="mom")]

    for mb, n in ((1, 0), (9, 1), (9, 0), (7.8, 0), (8.5, 0), (11, 1), (11, 0), (9.8, 0), (11, 0), (5, 0), (9, 1)):
        intake.fill(int(mb * MB))
        assert intake.router.check_quotas() == n, mb
    assert sorted(alerts()) == ["저장 공간을 80% 넘게 썼어요"] * 2 + ["저장 공간이 가득 찼어요"]
    mom, tok, _ = srv.login("mom")
    assert "저장 공간이 가득 찼어요" in mom.get("/alerts").text
    aid = next(a["id"] for a in PushStore(srv.settings.push_path).alerts("mom", username="mom") if "가득" in a["title"])
    r = mom.post("/alerts", data={"csrf": tok, "id": aid, "action": "open"}, follow_redirects=False)
    assert r.headers["location"] == "/notes/settings#space"
    q.set("mom", 11 * MB + base)  # 한도를 바꾸면 새 한도로 다시 본다
    assert intake.router.check_quotas() == 1


def test_log_records_who_did_what(srv):
    boss, tok, _ = srv.login("boss")
    act = lambda **kw: boss.post("/admin/user", data={"csrf": tok, "u": "mom", **kw})  # noqa: E731
    r = boss.post("/admin/join", data={"csrf": tok, "action": "invite", "memo": "엄마"})
    path = re.search(r"/join/([\w-]+)", r.text).group(0)
    assert srv.client().post(path, data=_new(), follow_redirects=False).status_code == 303
    boss.post("/admin/join", data={"csrf": tok, "action": "apply_on"})
    act(action="perms", grade="draft", reviewer="1", admin="1", agent="mom")
    act(action="password", password="new secret password")
    act(action="delete", confirm="wrong")
    act(action="delete", confirm="mom")
    boss.post("/admin/left", data={"csrf": tok, "u": "mom", "action": "restore"})
    got = _log(srv)
    assert [(a, t) for a, t, _ in got] == [
        ("boss", "mom 님을 되살림"), ("boss", "mom 님을 내보냄"), ("boss", "mom의 비밀번호를 재설정함"),
        ("boss", "mom의 권한을 바꿈"), ("boss", "가입 신청 받기를 켬"), ("mom", "mom 님이 초대 링크로 들어옴"),
        ("boss", "초대 링크를 만듦")]
    assert got[3][2] == "관리자 꺼짐 → 켜짐, 등급 전체 → 초안 쓰기"
    assert got[1][2].endswith("에 모두 삭제") and got[5][2] == "boss 님이 만든 링크" and got[6][2] == "받는 사람: 엄마"
    assert "new secret" not in str(got) and path.split("/")[-1] not in str(got)

    page = boss.get("/admin/log").text
    assert "<b>mom</b> 님을 내보냄" in page and 'href="/admin/log"' in boss.get("/admin").text
    only = boss.get("/admin/log?u=mom&k=perm").text
    assert "권한을 바꿈" in only and "내보냄" not in only and "초대 링크를 만듦" not in only
    assert "로그인" in srv.client().get("/admin/log").text


def test_log_page_is_admin_only_and_escapes(srv):
    _member(srv)
    mom, _, _ = srv.login("mom")
    assert mom.get("/admin/log").status_code == 403
    log = AdminLog(srv.accounts)
    for i in range(205):
        log.add("boss", "perm", "{}의 권한을 바꿈", "mom", f"<i>{i}</i>")
    boss, _, _ = srv.login("boss")
    page = boss.get("/admin/log").text
    assert "&lt;i&gt;204" in page and "<i>204" not in page and page.count("<time>") == 200
    more = re.search(r'href="(/admin/log\?[^"]*before=\d+)"', page).group(1).replace("&amp;", "&")
    page = boss.get(more).text
    assert "&lt;i&gt;0&lt;" in page and "더 보기" not in page
    srv.accounts._x("update admin_log set at=? where detail='<i>0</i>'", (time.time() - 366 * DAY,))
    assert len(log.rows(limit=999)) == 205  # 1년이 지난 것은 지운다(남은 204건과 가입 기록)


def test_erase_drops_limit_and_logs(srv):
    _member(srv)
    q = Quotas(srv.accounts, srv.spaces)
    q.set("mom", GB)
    mom, tok, _ = srv.login("mom")
    mom.post("/notes/settings/leave", data={"csrf": tok, "password": PW})
    assert srv.members.sweep(lambda s: True, srv.push, lambda u: None, time.time() + (KEEP_DAYS + 1) * DAY) == 1
    assert q.limit("mom") == 0 and not srv.accounts._x("select 1 from quotas where space='mom'")
    assert [x[:2] for x in _log(srv)][:2] == [("자동", "mom 님의 계정과 노트를 모두 지움"), ("mom", "mom 님이 나감")]


def test_console_is_logged(srv, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_password", lambda: PW)
    Quotas(srv.accounts, srv.spaces).set_default(GB)

    def run(*rest, reviewer=False):
        assert cli._user(srv.settings, SimpleNamespace(rest=list(rest), space=None, reviewer=reviewer, agent=None)) == 0

    run("add", "kid", "full", reviewer=True)
    run("grade", "kid", "read")
    run("grade", "kid", "read")  # 바뀐 것이 없으면 남기지 않는다
    run("webdav", "kid")
    run("disable", "kid")
    assert cli._user(srv.settings, SimpleNamespace(rest=["del", "none"], space=None, reviewer=False, agent=None)) == 1
    got = _log(srv)
    assert {a for a, _, _ in got} == {"서버 콘솔"} and [t for _, t, _ in got] == [
        "kid 계정을 끔", "kid의 WebDAV 비밀번호를 만듦", "kid의 권한을 바꿈", "kid 계정을 만듦"]
    assert Quotas(srv.accounts, srv.spaces).limit("kid") == GB
    pw = re.search(r"WebDAV 비밀번호\(kid\): (\S+)", capsys.readouterr().out).group(1)
    assert pw not in str(got)
