import re
import time

import pytest

from note_server.core.errors import NoteError, Problems
from note_server.core.merge import apply_edit

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS
from .test_review import PW, _client


def test_apply_edit_keeps_untouched_lines():
    ours = ["- 하나 [[A]]", "", "|---|---|", "| a | b_c |", "", "끝 줄"]
    base = ["* 하나 [[A]]", "", "| --- | --- |", "| a | b\\_c |", "", "끝 줄"]  # 편집기가 바꿔 쓴 표기
    theirs = ["* 하나 [[A]]", "", "| --- | --- |", "| a | b\\_c |", "", "끝 줄 고침", "새 줄"]
    assert apply_edit(base, ours, theirs) == ["- 하나 [[A]]", "", "|---|---|", "| a | b_c |", "", "끝 줄 고침", "새 줄"]
    # 편집기가 바꿔 쓴 줄을 사람이 고쳤으면 고친 쪽을 따른다
    theirs2 = ["* 둘 [[A]]", *base[1:]]
    assert apply_edit(base, ours, theirs2) == ["* 둘 [[A]]", *ours[1:]]
    assert apply_edit(base, ours, list(base)) == ours


def _howto(vault, full):
    return vault.create(full, type="howto", title="DB 이관 절차", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)


def test_edit_body_human_can_edit_verified(vault, full, drafter):
    r = _howto(vault, full)
    vault.review("me", path=r["path"], base_hash=r["version"], action="approve")
    note = vault.read(r["path"])
    body = note["body"].replace(HOWTO_SECTIONS["절차"].splitlines()[0], "1. 고친 첫 단계", 1)
    with pytest.raises(NoteError):
        vault.edit_body(drafter, path=r["path"], base_hash=note["version"], base=note["body"], body=body)
    out = vault.edit_body(full, path=r["path"], base_hash=note["version"], base=note["body"], body=body)
    after = vault.read(r["path"])
    assert "1. 고친 첫 단계" in after["body"] and after["properties"]["status"] == "verified"
    assert after["number"] == note["number"] and out["version"] == after["version"]
    with pytest.raises(NoteError) as e:  # 옛 버전으로 다시 저장
        vault.edit_body(full, path=r["path"], base_hash=note["version"], base=note["body"], body=body + "\n더")
    assert e.value.code == "conflict"
    with pytest.raises(NoteError) as e:
        vault.edit_body(full, path=r["path"], base_hash=after["version"], base=after["body"], body=after["body"])
    assert e.value.code == "no_change"


def test_edit_body_rejects_new_problems(vault, full):
    r = _howto(vault, full)
    note = vault.read(r["path"])
    body = re.sub(r"## 절차\n\n[\s\S]*?(?=\n## |\Z)", "", note["body"])
    with pytest.raises((Problems, NoteError)):
        vault.edit_body(full, path=r["path"], base_hash=note["version"], base=note["body"], body=body)


def test_web_edit_flow(vault, full, tmp_path):
    r = _howto(vault, full)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    assert "/notes/edit?n=" in c.get("/notes/view", params={"path": r["path"]}).text
    page = c.get("/notes/edit", params={"path": r["path"]})
    assert page.status_code == 200 and "toastui-editor.js" in page.text and "style-src 'self'" in page.headers[
        "content-security-policy"]
    csrf = re.search(r'data-csrf="([^"]+)"', page.text).group(1)
    version = re.search(r'data-version="([^"]+)"', page.text).group(1)
    note = vault.read(r["path"])
    payload = {"path": r["path"], "version": version, "base": note["body"], "body": note["body"] + "\n\n추가한 문단"}
    assert c.post("/notes/edit", json=payload).status_code == 403  # CSRF 없음
    res = c.post("/notes/edit", json=payload, headers={"X-CSRF": csrf})
    assert res.status_code == 200 and res.json()["ok"]
    assert "추가한 문단" in vault.read(r["path"])["body"]
    again = c.post("/notes/edit", json=payload, headers={"X-CSRF": csrf})
    assert again.status_code == 409
    for name in ("toastui-editor.js", "toastui-editor.css", "note-edit.js"):
        assert c.get(f"/notes/static/{name}").status_code == 200
    assert c.get("/notes/static/..%2Fviewer.py").status_code == 404


def test_web_edit_force_and_lint_rules(vault, full, tmp_path):
    """웹 편집: 규칙에 걸리면 어떤 규칙인지 알려 주고, '무시하고 저장'(force)이면 저장한다.
    볼트 점검의 '저장 규칙 설정'에서 규칙을 끄면 저장 때도 막지 않는다."""
    from note_server.linter import LintOptions, run

    r = _howto(vault, full)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/edit", params={"path": r["path"]})
    csrf = re.search(r'data-csrf="([^"]+)"', page.text).group(1)
    note = vault.read(r["path"])
    body = re.sub(r"## 절차\n\n[\s\S]*?(?=\n## |\Z)", "", note["body"])
    payload = {"path": r["path"], "version": note["version"], "base": note["body"], "body": body}
    res = c.post("/notes/edit", json=payload, headers={"X-CSRF": csrf})
    assert res.status_code == 422
    d = res.json()
    assert d["can_force"] and d["problems"][0]["rule"] == "필수 섹션 없음" and "[필수 섹션 없음]" in d["error"]
    res = c.post("/notes/edit", json={**payload, "force": True}, headers={"X-CSRF": csrf})
    assert res.status_code == 200 and "## 절차" not in vault.read(r["path"])["body"]

    run(vault, LintOptions(), now=time.time() + 3600)
    lint = c.get("/notes/lint").text
    assert "빈 항목" in lint and "저장 규칙 설정" in lint
    lcsrf = re.search(r'name="csrf" value="([^"]+)"[^>]*>\s*<p class="desc">체크한', lint)
    assert lcsrf
    bad = c.post("/notes/lint/rules", data={"ignore": ["missing_section"]}, follow_redirects=False)
    assert bad.headers["location"].startswith("/notes/lint?err=")  # CSRF 없음
    res = c.post("/notes/lint/rules", data={"csrf": lcsrf.group(1), "ignore": ["missing_section"]},
                 follow_redirects=False)
    assert res.status_code == 303 and "ok=" in res.headers["location"]
    assert vault.profile.ignored_rules() == {"missing_section"}
    lint = c.get("/notes/lint").text  # 린터가 다시 돌기 전에도 화면에서 빠진다
    assert "rtag\">빈 항목" not in lint
    r2 = vault.create(full, type="howto", title="섹션 빠진 절차", properties=HOWTO_PROPS, sections={"절차": "1. 끝"})
    assert r2["ok"]


def test_web_edit_blocks_inbox(vault, full, tmp_path):
    r = _howto(vault, full)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    csrf = re.search(r'data-csrf="([^"]+)"', c.get("/notes/edit", params={"path": r["path"]}).text).group(1)
    res = c.post("/notes/edit", json={"path": "00-inbox/x.md", "version": "v", "base": "", "body": "x"},
                 headers={"X-CSRF": csrf})
    assert res.status_code == 403


def test_export_and_public_share(vault, full, tmp_path):
    r = _howto(vault, full)
    note = vault.read(r["path"])
    vault.edit_body(full, path=r["path"], base_hash=note["version"], base=note["body"],
                    body=note["body"] + "\n\n비밀 [[A사 운영 WAS 1 접속]] 과 고객 [[A사]]")
    c = _client(vault, tmp_path)
    assert c.get("/notes/export", params={"path": r["path"]}).status_code == 401
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/view", params={"path": r["path"]}).text
    assert "내보내기" in page and "<summary class=\"gh\">공유</summary>" in page and "data-sens" not in page
    note = vault.read(r["path"])
    vault.edit_body(full, path=r["path"], base_hash=note["version"], base=note["body"],
                    body=note["body"] + "\n\n담당 010-1234-5678")
    page = c.get("/notes/view", params={"path": r["path"]}).text
    assert 'data-sens="전화번호 1곳"' in page and "민감 정보로 보이는 값" not in page  # 노트엔 경고 없고 공개할 때만 확인
    md = c.get("/notes/export", params={"path": r["path"]})
    assert md.status_code == 200 and md.text.startswith("---") and "attachment" in md.headers["content-disposition"]
    cp = c.get("/notes/export", params={"path": r["path"], "as": "copy"})
    assert cp.text.startswith("# DB 이관 절차") and "---" not in cp.text.splitlines()[0]
    sec = c.get("/notes/export", params={"path": "80-private/A사 운영 WAS 1 접속.md"})
    assert sec.status_code in (403, 404)

    csrf = re.search(r'class="expx shx"[^>]*data-csrf="([^"]+)"', page).group(1)
    payload = {"path": r["path"], "on": True}
    assert c.post("/notes/share", json=payload).status_code == 403
    url = c.post("/notes/share", json=payload, headers={"X-CSRF": csrf}).json()["url"]
    assert "/share/" in url
    assert c.post("/notes/share", json=payload, headers={"X-CSRF": csrf}).json()["url"] == url  # 같은 노트는 같은 링크
    tok = url.rsplit("/", 1)[-1]
    assert c.post("/notes/share", json={"path": "80-private/A사 운영 WAS 1 접속.md", "on": True},
                  headers={"X-CSRF": csrf}).status_code in (403, 404)

    anon = c
    c.cookies.clear()
    pub = anon.get(f"/share/{tok}")
    assert pub.status_code == 200 and "DB 이관 절차" in pub.text and "noindex" in pub.headers["x-robots-tag"]
    assert 'href="/notes' not in pub.text and "<script" not in pub.text
    assert re.search(r'class="shfoot"><svg.*?</svg><span>NeuroNote', pub.text, re.DOTALL)
    assert "A사 운영 WAS 1 접속" not in pub.text
    assert anon.get("/share/" + "x" * 24).status_code == 404
    assert anon.get(f"/share/{tok}/file", params={"name": "../index.sqlite3"}).status_code == 404

    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/view", params={"path": r["path"]}).text
    assert "공유 중 1" in page and url not in page  # 주소는 공유 창을 열 때 받아 온다(기기 사본에 안 남게)
    got = c.get("/notes/share", params={"path": r["path"]})
    assert got.json()["links"][0]["url"] == url and got.headers["cache-control"] == "no-store"
    csrf = re.search(r'class="expx shx"[^>]*data-csrf="([^"]+)"', page).group(1)
    assert c.post("/notes/share", json={"path": r["path"], "on": False}, headers={"X-CSRF": csrf}).json()["ok"]
    c.cookies.clear()
    assert anon.get(f"/share/{tok}").status_code == 404


def test_share_settings_list_and_guess_limit(vault, full, tmp_path):
    r = _howto(vault, full)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/view", params={"path": r["path"]}).text
    csrf = re.search(r'class="expx shx"[^>]*data-csrf="([^"]+)"', page).group(1)
    url = c.post("/notes/share", json={"path": r["path"], "on": True}, headers={"X-CSRF": csrf}).json()["url"]
    tok = url.rsplit("/", 1)[-1]
    assert len(tok) >= 24
    st = c.get("/notes/settings").text
    assert "DB 이관 절차" in st and tok in st
    form_csrf = re.search(r'action="/notes/share/off"><input type="hidden" name="csrf" value="([^"]+)"', st).group(1)
    assert c.post("/notes/share/off", data={"csrf": "x", "token": tok}).status_code in (200, 303)
    assert c.get(f"/share/{tok}").status_code == 200  # CSRF 틀리면 그대로
    c.post("/notes/share/off", data={"csrf": form_csrf, "token": tok})
    assert c.get(f"/share/{tok}").status_code == 404
    # 틀린 주소를 계속 넣으면 그 IP는 잠시 막힌다(정상 주소도)
    url2 = c.post("/notes/share", json={"path": r["path"], "on": True}, headers={"X-CSRF": csrf}).json()["url"]
    assert url2 != url
    for i in range(25):
        c.get(f"/share/guess{i:020d}")
    assert c.get("/share/" + url2.rsplit("/", 1)[-1]).status_code == 429


def test_share_expiry(vault, full, tmp_path):
    import json
    from datetime import UTC, datetime, timedelta

    r = _howto(vault, full)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/view", params={"path": r["path"]}).text
    assert '<option value="30" selected>' in page and '<option value="0">무제한' in page
    csrf = re.search(r'class="expx shx"[^>]*data-csrf="([^"]+)"', page).group(1)
    h = {"X-CSRF": csrf}
    j = c.post("/notes/share", json={"path": r["path"], "on": True}, headers=h).json()  # 기본 30일
    exp = datetime.fromisoformat(j["expires"])
    assert timedelta(days=29) < exp - datetime.now(UTC) <= timedelta(days=30)
    j2 = c.post("/notes/share", json={"path": r["path"], "on": True, "days": 0}, headers=h).json()
    assert j2["url"] == j["url"] and j2["expires"] is None and "무제한" in j2["until"]
    assert c.post("/notes/share", json={"path": r["path"], "on": True, "days": 3}, headers=h).status_code == 400
    tok = j["url"].rsplit("/", 1)[-1]
    # 기간이 지나면 열리지 않는다
    f = vault.root / ".note-server" / "shares.json"
    data = json.loads(f.read_text(encoding="utf-8"))
    data["links"][tok]["expires"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    f.write_text(json.dumps(data), encoding="utf-8")
    assert c.get(f"/share/{tok}").status_code == 404
    assert tok not in c.get("/notes/settings").text
    j3 = c.post("/notes/share", json={"path": r["path"], "on": True, "days": 7}, headers=h).json()
    assert j3["url"] != j["url"]  # 만료된 뒤 다시 켜면 새 주소


def _share_setup(vault, full, tmp_path):
    r = _howto(vault, full)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/view", params={"path": r["path"]}).text
    h = {"X-CSRF": re.search(r'class="expx shx"[^>]*data-csrf="([^"]+)"', page).group(1)}
    return r, c, lambda **kw: c.post("/notes/share", json={"path": r["path"], "on": True, **kw}, headers=h).json()


def test_share_link_per_person(vault, full, tmp_path):
    r, c, send = _share_setup(vault, full, tmp_path)
    a, b, none = send(to="A사 김하늘"), send(to="개발팀"), send()
    assert len({a["url"], b["url"], none["url"]}) == 3
    again = send(to="  a사   김하늘 ", days=7)  # 같은 사람은 주소 그대로, 기간만 새로
    assert again["url"] == a["url"] and again["expires"] != a["expires"]
    assert len(again["links"]) == 3 and again["people"][0].casefold() == "a사 김하늘"
    tok = a["url"].rsplit("/", 1)[-1]
    left = send(on=False, token=tok)
    assert [x["to"] for x in left["links"]] == ["", "개발팀"] and "개발팀" in left["people"]
    assert c.get(f"/share/{tok}").status_code == 404
    assert c.get("/share/" + b["url"].rsplit("/", 1)[-1]).status_code == 200
    st = c.get("/notes/settings").text
    assert "개발팀 ·" in st and "이름 없음 ·" in st


def test_share_old_file_still_opens(vault, full, tmp_path):
    """받는 사람 칸이 없던 때 만든 링크: 주소가 그대로 열리고 '이름 없음'으로 이어 쓴다."""
    import json

    r, c, send = _share_setup(vault, full, tmp_path)
    f = vault.root / ".note-server" / "shares.json"
    f.parent.mkdir(exist_ok=True)
    f.write_text(json.dumps({"links": {"o" * 24: {"path": r["path"], "number": r["number"], "by": "me",
                                                  "created": "2026-12-20T00:00:00+00:00", "expires": None}}}), encoding="utf-8")
    assert c.get("/share/" + "o" * 24).status_code == 200
    assert send()["url"].endswith("/" + "o" * 24)


def test_share_password(vault, full, tmp_path):
    r, c, send = _share_setup(vault, full, tmp_path)
    assert "error" in send(to="A", password="1234")
    j = send(to="A", password="7KQ4-M2XP")
    tok = j["url"].rsplit("/", 1)[-1]
    assert j["links"][0]["password"] == "7KQ4-M2XP"
    assert "7KQ4" not in c.get("/notes/settings").text and "비밀번호 있음" in c.get("/notes/settings").text
    c.cookies.clear()
    p = c.get(f"/share/{tok}")
    assert "비밀번호 입력" in p.text and "DB 이관" not in p.text and "덤프" not in p.text
    assert c.get(f"/share/{tok}/file", params={"name": "a.png"}).status_code == 404
    bad = c.post(f"/share/{tok}", data={"password": "AAAA-AAAA"})
    assert bad.status_code == 403 and "DB 이관" not in bad.text
    assert c.post(f"/share/{tok}", data={"password": "x" * 3000}).status_code == 413
    ok = c.post(f"/share/{tok}", data={"password": "7kq4m2xp"}, follow_redirects=False)
    assert ok.status_code == 303 and f"Path=/share/{tok}" in ok.headers["set-cookie"] and "HttpOnly" in ok.headers["set-cookie"]
    assert "덤프" in c.get(f"/share/{tok}").text
    c.cookies.clear()
    for _ in range(8):
        c.post(f"/share/{tok}", data={"password": "AAAA-AAAA"})
    assert c.post(f"/share/{tok}", data={"password": "7KQ4-M2XP"}).status_code == 429  # 맞아도 잠시 막는다


def test_share_password_change_locks_again(vault, full, tmp_path):
    r, c, send = _share_setup(vault, full, tmp_path)
    tok = send(to="A", password="7KQ4-M2XP")["url"].rsplit("/", 1)[-1]
    c.post(f"/share/{tok}", data={"password": "7KQ4-M2XP"})
    assert "덤프" in c.get(f"/share/{tok}").text
    send(to="A", password="7KQ4-M2XQ")
    assert "덤프" not in c.get(f"/share/{tok}").text
    send(to="A")
    assert "덤프" in c.get(f"/share/{tok}").text


def test_share_watch_new_sensitive_value(vault, full, tmp_path):
    from note_server.core.shares import Shares, ShareWatch, resolver

    r = _howto(vault, full)
    w = ShareWatch(tmp_path / "w" / "share-watch.json")

    def add(text):
        n = vault.read(r["path"])
        vault.edit_body(full, path=r["path"], base_hash=n["version"], base=n["body"], body=n["body"] + "\n\n" + text)

    assert w.check(vault) == []
    sh = Shares(vault.root)
    for to in ("A", "B"):
        sh.create(resolver(vault), r["path"], r["number"], "me", to=to)
    assert w.check(vault) == []
    add("그냥 글")
    assert w.check(vault) == []
    add("담당 010-1234-5678")
    assert w.check(vault) == [(r["path"], {"phone": 1}, 2)]
    assert w.check(vault) == []  # 한 번만
    assert "010-1234" not in w.path.read_text(encoding="utf-8")
    add("담당 010-1111-2222")
    sh.create(resolver(vault), r["path"], r["number"], "me", to="A")  # 넣은 뒤 다시 보냈으면 알고 보낸 것
    assert w.check(vault) == []


def test_sensitive_warning_on_note_and_lint(vault, full, vault_dir, tmp_path):
    """민감 정보는 막지 않고(기본) 노트 화면과 볼트 점검에 경고로 보인다. 값 자체는 경고에 안 나온다."""
    from note_server.linter import LintOptions, run

    vault.reject_sensitive = False
    secs = {**HOWTO_SECTIONS, "절차": "접속 10.1.2.3 비밀번호: Abcd1234!"}
    r = vault.create(full, type="howto", title="접속 절차", properties=HOWTO_PROPS, sections=secs)
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    page = c.get("/notes/view", params={"path": r["path"]}, follow_redirects=True).text
    assert "민감 정보로 보이는 값이 있어요: " in page and "IP 주소 1곳" in page and "비밀번호 1곳" in page
    run(vault, LintOptions(), now=time.time() + 3600)
    lint = c.get("/notes/lint").text
    assert 'id="sensitive"' in lint and "IP 주소 1곳" in lint
    assert "Abcd1234!" not in lint
    # '문제 아님'을 누르면 노트 화면의 경고도 사라진다
    form = {"csrf": re.search(r'name="csrf" value="(\w+)"', lint).group(1), "k": re.search(r'name="k" value="(sensitive:[^"]+)"', lint).group(1)}
    assert "문제 아님으로 뒀어요" in c.post("/notes/lint/ok", data=form).text
    page = c.get("/notes/view", params={"path": r["path"]}, follow_redirects=True).text
    assert "민감 정보로 보이는 값이 있어요" not in page
