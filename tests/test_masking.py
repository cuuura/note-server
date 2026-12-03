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
