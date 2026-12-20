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
    assert kinds("- ID: 총무처2\n- PW: [[원격 PC 접속정보|<PASSWORD-1>]]") == []
    assert kinds("비밀번호: [[원격 PC 접속정보|<PASSWORD-1>]]") == []
    assert kinds("ID/PW: 총무처2 / [[원격 PC 접속정보|<PASSWORD-1>]]") == []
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
