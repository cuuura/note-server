"""표·접속 명령·토큰처럼 '키워드: 값' 꼴이 아닌 비밀값 가리기(2026-12-26). 예문의 값은 모두 지어낸 것."""

import time

import pytest

from note_server.masking.detect import detect
from note_server.masking.mask import Masker
from note_server.masking.shapes import shape_spans


@pytest.mark.parametrize("text,hidden", [
    ("| ID  | 총무과9 |\n| --- | --- |\n| PW  | Abcd!234 |", ["총무과9", "Abcd!234"]),
    ("| ID | 총무과9 |\n| --- | --- |\n| PW | [[A대 PC|<PASSWORD-1>]] |", ["총무과9"]),
    ("| 구분 | 계정 | 비밀번호 | 비고 |\n|---|---|---|---|\n| 개발 | admin7 | `Abcd!234` | x |\n| 운영 | 관리자 | 12345678 | y |",
     ["admin7", "Abcd!234", "관리자", "12345678"]),
    ("| ID/PW | admin7 / Abcd!234 |", ["admin7", "Abcd!234"]),
    ("ID: 총무과9", ["총무과9"]),
    ("아이디: 관리자\n비밀번호: q1w2e3r4", ["관리자", "q1w2e3r4"]),
    ("비밀번호가 Abcd!234 입니다", ["Abcd!234"]),
    ("비번 Abcd!234", ["Abcd!234"]),
    ("sqlplus scott/Tiger99@ORCL", ["scott", "Tiger99"]),
    ("exp scott/Tiger99 file=a.dmp", ["scott", "Tiger99"]),
    ("mysql -u appuser -pAbcd1234 db", ["appuser", "Abcd1234"]),
    ("curl -u bob:pa55word https://example.com", ["bob", "pa55word"]),
    ("alter user a identified by Tiger99;", ["Tiger99"]),
    ("Authorization: Bearer abcdef0123456789abcdef", ["abcdef0123456789abcdef"]),
    ("키 AKIAIOSFODNN7EXAMPLE 사용", ["AKIAIOSFODNN7EXAMPLE"]),
    ("OTP 시크릿 JBSWY3DPEHPK3PXP", ["JBSWY3DPEHPK3PXP"]),
])
def test_hidden(text, hidden):
    out = Masker().mask(text)
    for v in hidden:
        assert v not in out, out
    assert detect(text)


@pytest.mark.parametrize("text", [
    "| ID | 이름 | 부서 |\n|---|---|---|\n| REQ-01 | 로그인 | 총무 |",
    "| 컬럼 | 타입 |\n|---|---|\n| PASSWORD | VARCHAR2(100) |\n| USER_ID | VARCHAR2(20) |",
    "| 계정 | 금액 |\n|---|---|\n| 복리후생비 | 1000 |",
    "| 비밀번호 | 별도 보관 |",
    "| 비밀번호 | 초기화 방법 |",
    "비밀번호 SHA-256 해시",
    "비밀번호 AES256 암호화 적용",
    "비밀번호 TB_USER_1 참조",
    "mysqldump -p dbname",
    "mysql --port 3306",
    "sqlplus / as sysdba",
    "sqlplus -s /nolog",
    "sqlplus ${USER}/${PW}@ORCL",
    "cd exp docs/readme.txt",
    "계정: 미정",
    "계정: 담당자에게 문의",
    "Basic authentication 방식",
])
def test_stays(text):
    assert Masker().mask(text) == text


def test_detect_line_and_column():
    f = [x for x in detect("첫 줄\n| ID/PW | admin7 / Abcd!234 |") if x.kind == "password"]
    assert [(x.line, x.column) for x in f] == [(2, 20)]


@pytest.mark.parametrize("piece", ["| a ", "sqlplus a ", "비밀번호 a", "eyJaaaaaaaa.", "Bearer aaaaaaaa", "sk-aaaa", "[[a|", "ID: 가", "mysql -u "])
def test_long_text_is_fast(piece):
    text = (piece * (100_000 // len(piece)))
    t = time.perf_counter()
    Masker().spans(text)
    assert time.perf_counter() - t < 5


@pytest.mark.parametrize("text,hits", [
    ("| 서버 접속 정보 |\n| 구분 | 계정 | 비밀번호 | 비고 |\n| 운영 | scott | Tiger!99 | 매월 |\n| 개발 | dev1 | Abcd!234 |",
     {"scott", "Tiger!99", "dev1", "Abcd!234"}),
    ("| 이름 | 아이디 | 부서 |\n| 김가람 | garam1 | 전산 |", {"garam1"}),
    ("| ID | abc1 | PW | Tiger!99 |\n| 서버 | web1 | 비고 | 없음 |", {"abc1", "Tiger!99"}),
    ("| 계정 | scott |\n| 비밀번호 | Tiger!99 |\n| 포트 | 1521 |", {"scott", "Tiger!99"}),
])
def test_table_without_rule(text, hits):
    """문서·엑셀에서 옮긴 표에는 구분선이 없다."""
    assert {text[a:b] for a, b, _ in shape_spans(text)} == hits
