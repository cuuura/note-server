from note_server.masking import detect


def kinds(text, **kw):
    return [f.kind for f in detect(text, **kw)]


def test_detects_formats():
    assert kinds("접속 192.168.10.5") == ["ip"]
    assert "connection_string" in kinds("jdbc:oracle:thin:@db:1521/ORCL?user=app&password=x1")
    assert kinds("postgres://app:s3cret@db/app") == ["connection_string"]
    assert kinds("-----BEGIN OPENSSH PRIVATE KEY-----") == ["private_key"]
    assert kinds("비밀번호: abc123!") == ["password"]
    assert kinds("연락처 010-1234-5678") == ["phone"]
    assert kinds("메일 someone@example.com") == ["email"]
    assert kinds("주민번호 900101-1234567") == ["resident_number"]


def test_ignores_harmless():
    assert kinds("Oracle 19c 패치, 버전 1.2.3") == []
    assert kinds("<IP-1> 와 <IP-2>") == []
    assert kinds("password: <PW-1>") == []
    assert kinds("비밀번호 정책을 확인한다") == []
    assert kinds("127.0.0.1 로 바인딩") == []


def test_allow_list():
    assert kinds("10.0.0.1", allow={"10.0.0.1"}) == []


def test_four_part_versions_are_masked_conservatively():
    # 판단이 갈리는 값은 가린다. 19.3.0.0 같은 버전은 "19c RU 3"처럼 쓰게 한다.
    assert kinds("Oracle 19.3.0.0") == ["ip"]


def test_detects_account_ids():
    assert kinds("원격 PC 계정명 : jspark") == ["account"]
    assert kinds("user=oracle") == ["account"]
    assert kinds("로그인 ID는 admin01") == ["account"]
    assert kinds("계정(CORP\\jspark)") == ["account"]
    assert sorted(kinds("ID/PW: admin / 1234")) == ["account", "password"]
    assert kinds("PW: Qwer1234!") == ["password"]


def test_account_harmless():
    assert kinds("계정: <ACCOUNT-1>") == []
    assert kinds("계정은 담당자에게 신청한다") == []
    assert kinds("계정 잠금 해제 절차") == []
    assert kinds("uid=568") == []
    assert kinds("계정: TBD") == []
    assert kinds("valid: true, userdata: x") == []


def test_masker_accounts():
    from note_server.masking.mask import Masker

    m = Masker()
    out = m.mask("원격 PC 192.168.0.9 계정명: jspark 비밀번호: pw!1234\nID/PW: sa / Secr3t\n계정 tester로 접속")
    assert "jspark" not in out and "pw!1234" not in out
    assert "sa " not in out and "Secr3t" not in out and "tester" not in out
    kinds_ = {k for k, _ in m.mapping.values()}
    assert {"ip", "account", "password"} <= kinds_
    assert [v for k, v in m.mapping.values() if k == "account"] == ["jspark", "sa", "tester"]


def test_masker_add_respects_word_boundaries():
    from note_server.masking.mask import Masker

    m = Masker()
    out = m.add("sa 계정으로 sales 테이블 조회", {"sa": "account"})
    assert out.startswith("<ACCOUNT-1> ") and "sales" in out


def test_masked_links_and_prose_are_not_passwords():
    # 이미 비밀 노트 링크로 가린 값, 설명 문장은 비밀번호가 아니다
    # (한글 계정 이름은 2026-12-26부터 계정으로 가린다)
    assert kinds("- ID: 행정실7\n- PW: [[원격 PC 접속정보|<PASSWORD-1>]]") == ["account"]
    assert kinds("비밀번호: [[원격 PC 접속정보|<PASSWORD-1>]]") == []
    assert kinds("ID/PW: 행정실7 / [[원격 PC 접속정보|<PASSWORD-1>]]") == []
    assert kinds("비밀번호는 비밀 노트 참고") == []
    assert kinds("PW: 별도 보관") == []
    assert kinds("ID/PW: <ACCOUNT-1> / x1234") == ["password"]


def test_detect_long_single_line_is_fast():
    """공백 없는 긴 한 줄(base64·한 줄 JSON)에서 검사 시간이 제곱으로 늘지 않는다."""
    import time

    from note_server.masking import detect

    for body in ("가" * 200_000, "a" * 200_000, "jdbc:a:" * 30_000, "a://" * 50_000, "a.b+c-" * 30_000):
        t = time.monotonic()
        detect(body)
        assert time.monotonic() - t < 3
    found = detect("x " * 1500 + "메일 a@b.com 그리고 pw: hunter22")
    assert {f.kind for f in found} == {"email", "password"} and all(f.column > 3000 for f in found)


def test_spoken_values_in_call_script():
    """통화 받아쓰기: 말로 불러 준 값과 조사가 바로 붙은 값도 가린다."""
    from note_server.masking.mask import Masker, Secret

    def run(t, secrets=()):
        m = Masker(list(secrets))
        return m.mask(t), list(m.new_values().values())

    assert run("비밀번호 알려드릴게요.\n화자 1\n네\n화자 2\n에이비씨 일이삼 골뱅이예요")[1] == [("password", "에이비씨 일이삼 골뱅이")]
    assert run("비번은 abc 123 골뱅이요")[1] == [("password", "abc 123 골뱅이")]
    assert run("아이디는 에이디엠아이엔 이고")[1] == [("account", "에이디엠아이엔")]
    assert run("서버는 십 점 이십 점 삼 점 십오이고")[1] == [("ip", "십 점 이십 점 삼 점 십오")]
    assert run("공일공 일이삼사 오육칠팔이에요")[1] == [("id", "공일공 일이삼사 오육칠팔")]
    assert run("010 1234 5678로 전화")[1] == [("id", "010 1234 5678")]
    for t in ("비밀번호를 바꿔 주세요", "비밀번호는 다음 주에 바꿀게요", "계정 신청 이 일 이후 오 일 이내 회신",
              "비밀번호 정책은 이사님이 이번 주 오후 두 시에 공유 드린다고 하셨어요. 이 디비 이관은 구 일이에요",
              "비밀번호 변경은 SQL 2019 이후로 유지합니다. 이 일 오전에 공지 하나 더 드릴게요", "버전 1.2.3.4.5"):
        assert run(t) == (t, []), t
    # 조사가 바로 붙은 값
    known = [Secret("appadmin", "account", "n"), Secret("에이비씨 일이삼", "password", "n")]
    assert run("appadmin으로 10.9.9.9에서, 에이비씨 일이삼이에요. appadmin2", known)[0] == (
        "<ACCOUNT-1>으로 <IP-1>에서, <PASSWORD-1>이에요. appadmin2")
    assert run("비번은 abc123!이에요")[1] == [("password", "abc123!")]
    m = Masker([])
    assert m.add("비번 말고 Qw12로", {"Qw12": "password"}) == "비번 말고 <PASSWORD-1>로"
