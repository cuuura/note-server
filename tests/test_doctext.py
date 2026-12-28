"""문서에서 글 뽑기(PDF·한글·워드·엑셀)와 수집에 잇기. tests/docs의 파일은 모두 지어낸 내용이다."""

import io
import subprocess
import zipfile
from pathlib import Path

import openpyxl
import pytest

from note_server.core import doctext
from note_server.core.doctext import MAX_CHARS, MAX_ROWS, Unreadable, extract, read_document

from .test_check import LONG, _start
from .test_intake import _app

DOCS = Path(__file__).parent / "docs"


def _doc(name: str) -> bytes:
    return (DOCS / name).read_bytes()


def _xlsx(fill) -> bytes:
    book = openpyxl.Workbook()
    fill(book)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


@pytest.mark.parametrize("name", ["a.doc", "a.docx", "a.pdf", "k.hwp", "k.hwpx"])
def test_text_and_table(name):
    text, note = read_document(_doc(name))
    assert "점검 결과" in text and "| 구분 | 계정 | 비밀번호 |\n| 운영 | scott | Tiger!99 |" in text and "끝" in text
    assert "HYPERLINK" not in text and note == ""


def test_excel():
    text, note = read_document(_doc("x.xls"))
    assert "[시트: 접속]" in text and "| 운영 | scott | Tiger!99 | 2026-12-24 | 1200.5 |" in text
    assert "몰래" not in text and note == "숨긴 시트 1개는 뺌"

    def fill(book):
        ws = book.active
        ws.title = "접수"
        for i in range(MAX_ROWS + 50):
            ws.append([i, f"접수|{i}", None])

    text, note = read_document(_xlsx(fill))
    assert text.count("\n| ") == MAX_ROWS and "| 0 | 접수\\|0 |" in text and "앞 300줄만 넣은 시트: 접수" in note


def test_html_named_xls():
    text, _ = extract("<html><style>td{}</style><table><tr><th>계정</th><td>a<br>b</td></tr></table></html>".encode("cp949"))
    assert text == "| 계정 | a b |"


def test_long_document_is_cut():
    text, note = read_document(_xlsx(lambda b: [b.active.append(["가" * 1000]) for _ in range(60)]))
    assert len(text) <= MAX_CHARS + 60 and f"앞부분 {MAX_CHARS:,}자만" in note


def _hwp_flag(bit: int) -> bytes:
    data = _doc("k.hwp")
    at = data.index(b"HWP Document File") + 36
    return data[:at] + bytes([data[at] | bit]) + data[at + 1:]


def _zip(**files) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in files.items():
            z.writestr(n.replace("__", "/") + ".xml", d)
    return out.getvalue()


@pytest.mark.parametrize("data,why", [
    (_doc("scan.pdf"), "스캔 문서"), (_doc("locked.pdf"), "암호"), (_hwp_flag(2), "암호"), (_hwp_flag(4), "배포용"),
    (b"HWP Document File V3.00 \x1a", "옛 한글"), (b"%PDF-1.4 broken", "깨졌거나"), (b"\x00" * 50, "깨졌거나"),
    (_doc("k.hwp")[:3000], "깨졌거나"), (_zip(other="x"), "깨졌거나"),
    (_zip(word__document='<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>'), "깨졌거나")])
def test_unreadable(data, why):
    with pytest.raises(Unreadable, match=why):
        read_document(data)


def test_reader_is_isolated(monkeypatch):
    """멈춘 파일은 끊고, 읽는 프로세스에는 서버의 환경 변수(비밀값)를 주지 않는다."""
    seen = {}

    def slow(cmd, **kw):
        seen.update(kw)
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setenv("NOTE_SECRET", "x")
    monkeypatch.setattr(doctext.subprocess, "run", slow)
    with pytest.raises(Unreadable, match="오래 걸려"):
        read_document(b"%PDF-slow")
    assert "NOTE_SECRET" not in seen["env"] and seen["timeout"]


def test_collect_masks_documents(vault, full, tmp_path):
    app, _ = _app(vault, tmp_path)
    many = _xlsx(lambda b: [b.active.append([f"r{i}"]) for i in range(MAX_ROWS + 1)])
    rel = app.process("me", "점검 결과를 정리해줘", "", [("결과.hwp", _doc("k.hwp")), ("스캔.pdf", _doc("scan.pdf")),
                                                  ("사진.png", b"\x89PNG"), ("묶음.zip", b"PK"), ("목록.xlsx", many)])["path"]
    text = (vault.root / rel).read_text(encoding="utf-8")
    assert "Tiger!99" not in text and "scott" not in text and "| 구분 | 계정 | 비밀번호 |" in text
    assert "스캔.pdf (원본은 서버에만 있음. 글자 없는 스캔 문서임" in text
    assert "사진.png (원본은 서버에만 있음. 사진의 글자 인식은" in text and "묶음.zip (원본은 서버에만 있음. 이 형식은" in text
    assert "문서에서 뽑은 글. 줄이 많아 앞 300줄만 넣은 시트: Sheet. 전체는 서버의 원본에만 있음" in text
    assert [p.name for p in (tmp_path / "raw").rglob("스캔.pdf")]


def test_check_card_says_why(vault, full, tmp_path):
    app, _, c = _start(vault, tmp_path)
    roster = "\n".join(f"담당{i} 010-0000-{i:04d}" for i in range(25))
    app.process("me", LONG, "", [("스캔.pdf", _doc("scan.pdf")), ("명단.txt", roster.encode())])
    page = c.get("/collect/check").text
    assert "읽지 못한 파일 스캔.pdf: 글자 없는 스캔 문서임" in page and "25개 들어 있어요" in page


def test_logic_keeps_document_original(vault, full, tmp_path):
    app, _ = _app(vault, tmp_path)
    assert "스캔 문서" in app.add_logic("me", "", "", [("스캔.pdf", _doc("scan.pdf"))])["error"]
    assert "raw" in app.add_logic("me", "A사 계산 로직", "", [("로직.docx", _doc("a.docx")), ("스캔.pdf", _doc("scan.pdf"))])
    assert {p.name for p in (tmp_path / "raw").rglob("*") if p.is_file()} >= {"logic.txt", "로직.docx", "스캔.pdf"}
