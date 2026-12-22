"""공간(회원)별 설정: 민감정보 필터 정책과 노트 작성 요령."""


import pytest

from note_server.core.guidelines import GENERAL, guidelines
from note_server.core.space_profile import SpaceProfile, parse_allow
from note_server.masking.llm import FIND_PROMPT, find_prompt
from note_server.masking.mask import Masker, Secret

from .test_admin import _csrf, _login, _setup
from .test_intake import _app


def test_profile_defaults_and_save(tmp_path):
    p = SpaceProfile(tmp_path)
    prof = p.load()
    assert prof.filter.off_kinds == {"contact"} and prof.filter.ai_find and prof.filter.logic_judge
    assert prof.guide.preset == "work" and prof.guide.extra == ""
    p.set_filter(off_kinds=["ip", "contact", "id"], allow=parse_allow("집공유기, 192.168.0.1\n집공유기"), ai_extra="  추가  ",
                 logic_judge=False, ai_find=False)
    f = SpaceProfile(tmp_path).load().filter
    assert f.off_kinds == {"ip", "contact", "id"} and f.allow == {"집공유기", "192.168.0.1"} and f.ai_extra == "추가"
    assert not f.logic_judge and not f.ai_find
    with pytest.raises(ValueError):
        p.set_filter(off_kinds=["password"], allow=[], ai_extra="", logic_judge=True)
    p.set_guide(preset="personal", extra="레시피는 재료와 순서를 나눈다")
    assert SpaceProfile(tmp_path).load().guide.preset == "personal"
    with pytest.raises(ValueError):
        p.set_guide(preset="nope", extra="")
    (tmp_path / ".note-server" / "profile.json").write_text("{broken", encoding="utf-8")
    assert SpaceProfile(tmp_path).load().guide.preset == "work"  # 깨진 파일은 기본값


def test_masker_off_kinds_keeps_passwords_rrn_and_dictionary():
    text = "공유기 192.168.0.1 계정명: admin 비밀번호: s3cret!! 전화 010-1234-5678 주민 900101-1234567"
    strict = Masker().mask(text)
    assert "192.168.0.1" not in strict and "010-1234-5678" not in strict
    loose = Masker(off_kinds=frozenset({"ip", "account", "contact", "id"}))
    out = loose.mask(text)
    assert "192.168.0.1" in out and "admin" in out and "010-1234-5678" in out
    assert "s3cret!!" not in out and "900101-1234567" not in out
    assert loose.add(out, {"admin": "account", "zz-secret-1": "password"}) == out  # 끈 종류는 AI가 찾아도 그대로


def test_find_prompt_reflects_policy():
    assert find_prompt() == FIND_PROMPT
    p = find_prompt({"ip"}, "ABC-로 시작하는 코드도 계정")
    assert "뽑지 마라: ip(IP 주소)" in p and "ABC-로 시작하는" in p and p.endswith("텍스트:\n")


def test_guidelines_preset_and_extra():
    assert guidelines()["rules"] == GENERAL
    r = guidelines(None, None, "personal", "회의록엔 참석자를 꼭 적는다")["rules"]
    assert r.startswith("# 이 공간은 개인·일상용") and GENERAL.strip() in r
    assert r.rstrip().endswith("회의록엔 참석자를 꼭 적는다") and "이 회원 전용 안내" in r


def test_intake_follows_space_filter(vault, full, vault_dir, tmp_path):
    app, _ = _app(vault, tmp_path)
    vault.profile.set_filter(off_kinds=[], allow=[], ai_extra="", logic_judge=True)
    memo = "집 메모\n공유기 192.168.0.1, 엄마 전화 010-1234-5678, 와이파이 비밀번호: s3cret!!"
    body = vault.read(app.process("me", memo, "", [])["path"])["body"]
    assert "192.168.0.1" not in body and "010-1234-5678" not in body
    vault.profile.set_filter(off_kinds=["ip", "contact"], allow=[], ai_extra="", logic_judge=True)
    memo2 = "집 메모 2\n공유기 192.168.0.2, 아빠 전화 010-9876-5432, 와이파이 비밀번호: other!!pw"
    body = vault.read(app.process("me", memo2 + "\n예전 값 192.168.0.1", "", [])["path"])["body"]
    assert "192.168.0.2" in body and "010-9876-5432" in body and "other!!pw" not in body
    assert "192.168.0.1" not in body  # 비밀 노트 사전에 이미 있는 값은 계속 가린다

    class Spy:
        def __init__(self):
            self.calls = []

        def find(self, text, allow, **kw):
            self.calls.append(kw)
            return {}

        def classify(self, *a):
            return {}

        def judge_logic(self, text):
            raise AssertionError("핵심 로직 판단을 껐는데 불렸다")

    spy = Spy()
    app.checker = spy
    vault.profile.set_filter(off_kinds=["ip", "contact"], allow=[], ai_extra="사내 코드", logic_judge=False)
    app.process("me", "메모 3", "", [])
    assert spy.calls[-1] == {"off": frozenset({"ip", "contact"}), "extra": "사내 코드"}
    assert app.judge_kind("정산 로직", []) == ("note", "")
    n = len(spy.calls)
    vault.profile.set_filter(off_kinds=[], allow=[], ai_extra="", logic_judge=True, ai_find=False)
    app.process("me", "메모 4", "", [])
    assert len(spy.calls) == n  # AI 검사 꺼짐


def test_admin_space_settings_and_guidelines(vault, tmp_path):
    c, _, _ = _setup(vault, tmp_path)
    _login(c, "boss")
    page = c.get("/admin").text
    assert 'href="/admin/space?s=main"' in page
    sp = c.get("/admin/space", params={"s": "main"}).text
    assert "민감정보 필터" in sp and "노트 작성 요령" in sp
    tok = _csrf(sp)
    r = c.post("/admin/space", data={"csrf": tok, "s": "main", "action": "filter", "mask": ["account"],
                                     "allow": "집공유기", "ai_extra": "x", "ai_find": "1"}, follow_redirects=True)
    assert "필터를 저장했어요" in r.text
    f = vault.profile.load().filter
    assert f.off_kinds == {"ip", "contact", "id"} and f.allow == {"집공유기"} and f.ai_find and not f.logic_judge
    r = c.post("/admin/space", data={"csrf": tok, "s": "main", "action": "guide", "preset": "personal",
                                     "extra": "가족 일정은 owner에 이름"}, follow_redirects=True)
    assert "작성 요령을 저장했어요" in r.text and 'value="personal" checked' in r.text
    assert c.post("/admin/space", data={"csrf": "bad", "s": "main", "action": "guide", "preset": "work"},
                  follow_redirects=True).text.count("만료") == 1
    assert vault.profile.load().guide.preset == "personal"
    assert c.get("/admin/space", params={"s": "nope"}).status_code == 404
    _login(c, "me")
    assert c.get("/admin/space", params={"s": "main"}).status_code == 403


def test_contacts_are_kept_by_default_but_ids_and_logins_masked(tmp_path):
    p = SpaceProfile(tmp_path)
    assert p.contact_allowed() and p.load().filter.off_kinds == {"contact"}
    m = Masker(off_kinds=p.load().filter.off_kinds)
    out = m.mask("담당 010-1234-5678 02-123-4567 hong@a.com 주민 900101-1234567 계정명: kim@a.com 비밀번호: pw12!x")
    out += m.mask("전화는 공일공 일이삼사 오육칠팔")
    for v in ("010-1234-5678", "02-123-4567", "hong@a.com", "공일공 일이삼사 오육칠팔"):
        assert v in out
    for v in ("900101-1234567", "kim@a.com", "pw12!x"):
        assert v not in out
    # 로컬 AI가 연락처를 식별 번호나 계정이라고 해도 두고, 사번은 가린다
    text = "hong@a.com 010.1234.5678 사번 A20231234"
    out = m.add(text, {"hong@a.com": "account", "010.1234.5678": "id", "A20231234": "id"})
    assert "hong@a.com 010.1234.5678" in out and "A20231234" not in out
    assert "전화번호와 이메일 주소는 뽑지 마라" in find_prompt(frozenset({"contact"}))
    # 비밀 노트에 등록된 연락처는 계속 가린다
    known = Masker([Secret("010-1234-5678", "id", "가족 연락처")], off_kinds=frozenset({"contact"}))
    assert "010-1234-5678" not in known.mask("전화 010-1234-5678")
    # 예전에 저장한 설정 파일에도 새 기본값이 적용되고, 켜면 다시 가린다
    p.path.parent.mkdir(exist_ok=True)
    p.path.write_text('{"filter": {"off_kinds": ["ip"]}}', encoding="utf-8")
    assert p.load().filter.off_kinds == {"ip", "contact"}
    p.set_filter(off_kinds=["ip"], allow=[], ai_extra="", logic_judge=True)
    assert SpaceProfile(tmp_path).load().filter.off_kinds == {"ip"} and not SpaceProfile(tmp_path).contact_allowed()


def test_contact_setting_drives_rules_and_warnings(vault):
    text = "담당 010-1234-5678 hong@a.com 서버 10.1.2.3"
    assert vault.sensitive_kinds(text) == {"ip": 1}
    assert vault.sensitive_kinds(text, contacts=True) == {"ip": 1, "phone": 1, "email": 1}
    vault.profile.set_filter(off_kinds=[], allow=[], ai_extra="", logic_judge=True)
    assert vault.sensitive_kinds(text) == {"ip": 1, "phone": 1, "email": 1}
    ok, no = guidelines()["rules"], guidelines(contact=False)["rules"]
    assert "전화번호·이메일은 써도 된다" in ok and "전화번호·이메일은 쓰지 않는다" in no
    assert "써도 된다. 사람 노트" not in no and "명단 같은 데이터는" in ok
