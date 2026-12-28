"""PDF·한글(hwp·hwpx)·워드·엑셀·파워포인트에서 글을 뽑는다. 표는 `| 칸 | 칸 |` 줄로 옮긴다(가리기 규칙이 표로 알아본다).

파일은 밖에서 받은 것일 수 있어, 읽는 일은 따로 띄운 프로세스에서 한다(시간·메모리 제한, 환경 변수 없이).
망가진 파일이 프로세스를 죽여도 서버는 까닭만 적고 계속한다. 형식은 확장자가 아니라 내용으로 알아본다.

글 없는 스캔 문서와 암호가 걸린 문서는 읽지 못한다. 긴 문서는 앞부분만 넣고 그 사실을 적는다.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import struct
import subprocess
import sys
import threading
import zipfile
import zlib
from collections import OrderedDict
from collections.abc import Iterator

DOC_EXT = {".pdf", ".hwp", ".hwpx", ".docx", ".doc", ".xlsx", ".xlsm", ".xls", ".pptx"}
MAX_CHARS = 40_000  # 로컬 AI가 3,000자씩 검사하므로 길수록 오래 걸린다
MAX_ROWS = 300  # 시트 하나
MAX_UNPACKED = 300 * 1024 * 1024
TIMEOUT = 90
MEMORY = 2 * 1024 * 1024 * 1024
LOCKED = "암호가 걸려 있음. 암호를 풀어 다시 넣어 주세요"
BROKEN = "파일이 깨졌거나 모르는 형식임"
SCAN = "글자 없는 스캔 문서임. 사진의 글자 인식은 아직 지원하지 않음"


class Unreadable(Exception):
    """글을 뽑지 못했다. 글은 화면과 노트에 그대로 보이는 까닭이다."""


# --- 서버 쪽: 따로 띄운 프로세스에 맡긴다 ---
_cache: OrderedDict[str, tuple[str, str, str]] = OrderedDict()  # 한 번 넣을 때 같은 파일을 여러 번 읽는다
_lock = threading.Lock()


def read_document(data: bytes) -> tuple[str, str]:
    """(글, 알릴 점). 알릴 점은 앞부분만 넣었거나 빠진 쪽·시트가 있을 때. 못 읽으면 Unreadable."""
    key = hashlib.sha256(data).hexdigest()
    with _lock:
        got = _cache.get(key)
    if got is None:
        got = _run(data)
        with _lock:
            _cache[key] = got
            while len(_cache) > 12:
                _cache.popitem(last=False)
    text, note, why = got
    if why:
        raise Unreadable(why)
    return text, note


def _run(data: bytes) -> tuple[str, str, str]:
    try:
        p = subprocess.run([sys.executable, "-I", "-m", "note_server.core.doctext"], input=data, capture_output=True,
                           timeout=TIMEOUT, env={"LANG": "C.UTF-8", "PATH": os.defpath}, cwd="/")
    except subprocess.TimeoutExpired:
        return "", "", "너무 오래 걸려 읽기를 멈춤"
    except OSError as e:
        print(f"문서 읽기를 시작하지 못함: {type(e).__name__}", flush=True)
        return "", "", "지금은 문서를 읽을 수 없음. 잠시 뒤 AI 재검토를 눌러 주세요"
    try:
        d = json.loads(p.stdout)
        return d["text"], d["note"], d["why"]
    except (ValueError, KeyError, TypeError):  # 읽다가 죽었다
        return "", "", BROKEN


# --- 읽는 프로세스 ---
class _Out:
    """글을 모으다 한도에 닿으면 멈춘다."""

    def __init__(self):
        self.lines: list[str] = []
        self.size = 0
        self.notes: list[str] = []

    def add(self, line: str) -> bool:
        line = re.sub(r"[^\S\n]+$", "", line.replace("\x00", "").replace("\r", ""))
        if self.size + len(line) > MAX_CHARS:
            self.lines.append(line[:MAX_CHARS - self.size])
            self.size = MAX_CHARS
            raise _Full
        self.lines.append(line)
        self.size += len(line) + 1
        return True

    def text(self) -> str:
        return re.sub(r"\n{3,}", "\n\n", "\n".join(self.lines)).strip()


class _Full(Exception):
    pass


def _row(cells: list[str]) -> str:
    cells = [re.sub(r"\s+", " ", c).strip().replace("|", "\\|") for c in cells]
    while cells and not cells[-1]:
        cells.pop()
    return "| " + " | ".join(cells) + " |" if cells else ""


def extract(data: bytes) -> tuple[str, str]:
    out = _Out()
    try:
        _dispatch(data, out)
    except _Full:
        out.notes.insert(0, f"글이 길어 앞부분 {MAX_CHARS:,}자만 넣음")
    text = out.text()
    if not text:
        raise Unreadable("글자가 없는 문서임")
    return text, ". ".join(out.notes)


def _dispatch(data: bytes, out: _Out) -> None:
    if b"%PDF-" in data[:1024]:
        return _pdf(data, out)
    if data.startswith(b"PK"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                raise Unreadable("풀었을 때 너무 큰 파일임")
            names = set(z.namelist())
            if "word/document.xml" in names:
                return _docx(z, names, out)
            if "xl/workbook.xml" in names:
                return _xlsx(data, out)
            if "ppt/presentation.xml" in names:
                return _pptx(names, z, out)
            if any(n.startswith("Contents/section") for n in names):
                return _hwpx(z, names, out)
        raise Unreadable(BROKEN)
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return _ole(data, out)
    if data.startswith(b"HWP Document File V"):
        raise Unreadable("옛 한글(3.0) 문서임. 한글에서 새 형식으로 저장해 다시 넣어 주세요")
    if re.match(rb"\s*(?:\xef\xbb\xbf)?\s*<", data[:200]) and re.search(rb"(?i)<table|<html", data[:20000]):
        return _html(data, out)  # 웹 시스템이 내려 주는 '엑셀'은 HTML 표인 경우가 많다
    raise Unreadable(BROKEN)


def _pdf(data: bytes, out: _Out) -> None:
    import pypdfium2 as pdfium

    try:
        doc = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as e:
        raise Unreadable(LOCKED if "assword" in str(e) else BROKEN) from None
    empty, total = [], len(doc)
    try:
        for i in range(total):
            text = _pdf_text(doc[i].get_textpage()).strip()
            odd = len(re.findall(r"[\ufffd\ue000-\uf8ff\x00-\x08\x0e-\x1f]", text))
            if len(re.sub(r"\s", "", text)) < 5 or odd * 3 > len(text):  # 글꼴 정보가 없어 뜻 없는 글자만 나오는 쪽
                empty.append(i + 1)
                continue
            if total > 1:
                out.add(f"[{i + 1}쪽]")
            for ln in text.split("\n"):
                out.add(ln)
            out.add("")
    finally:
        if empty and out.lines:
            out.notes.append(f"글자를 읽지 못한 쪽: {', '.join(map(str, empty[:20]))}" + (" 등" if len(empty) > 20 else ""))
    if not out.lines:
        raise Unreadable(SCAN)


def _pdf_text(page) -> str:
    """쪽의 글. PDF에는 표라는 표시가 없어 그대로 이으면 칸이 사라지고 가리기 규칙도 표를 못 알아본다.
    글자 사이가 넓게 벌어진 자리가 위아래 줄에서 겹치면 칸으로 본다(양쪽 맞춤 글의 벌어짐은 겹치지 않는다)."""
    import pypdfium2.raw as raw

    lines: list[tuple[str, list[tuple[int, float, float]]]] = []  # (글, [벌어진 자리: 글자 위치, 왼쪽, 오른쪽])
    text, gaps, prev, broke = "", [], None, False
    for i in range(page.count_chars()):
        code = raw.FPDFText_GetUnicode(page, i)
        c = chr(code) if code < 0x110000 and not 0xD800 <= code < 0xE000 else "\ufffd"
        if c in "\r\n":
            broke = True
            continue
        if c in "\x02\ufffe\x00":  # 줄 끝 붙임표 표시
            continue
        if c.isspace():
            text += "" if broke else " "
            continue
        left, bottom, right, top = page.get_charbox(i, loose=True)
        high = max(top - bottom, 1)
        if prev:
            level = abs((top + bottom) / 2 - (prev[1] + prev[3]) / 2) < 0.4 * high
            gap = left - prev[2]
            if broke and not (level and gap > 0):
                lines.append((text, gaps))
                text, gaps = "", []
            elif level and gap > 0.33 * high:
                gaps.append((len(text), prev[2], left))
            elif broke:
                text += " "
        text += c
        prev, broke = (left, bottom, right, top), False
    lines.append((text, gaps))
    out = []
    for i, (t, g) in enumerate(lines):
        near = [x for j in (i - 1, i + 1) if 0 <= j < len(lines) for x in lines[j][1]]
        cuts = [at for at, lo, hi in g if any(min(hi, h) - max(lo, x) > 2 for _, x, h in near)]
        cells = [t[x:y] for x, y in zip([0, *cuts], [*cuts, None])]
        out.append(_row(cells) if cuts else t.strip())
    return "\n".join(out)


# --- XML(워드·파워포인트·hwpx) ---
def _xml(z: zipfile.ZipFile, name: str):
    from xml.etree import ElementTree

    raw = z.read(name)
    if b"<!DOCTYPE" in raw[:2000] or b"<!ENTITY" in raw[:2000]:  # 정상 문서에는 없다
        raise Unreadable(BROKEN)
    return ElementTree.fromstring(raw)


def _tag(el) -> str:
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


_SKIP = {"Fallback", "delText", "instrText", "pPr", "rPr", "sectPr", "secPr", "ctrlHeader"}


def _inline(el) -> Iterator[str]:
    """문단 안의 글. 안에 든 표와 글상자는 뺀다(따로 옮긴다)."""
    for ch in el:
        t = _tag(ch)
        if t in _SKIP or t in ("tbl", "txbxContent", "subList"):
            continue
        if t == "t":
            yield ch.text or ""
            for x in ch:  # hwpx는 글 사이에 줄바꿈·탭이 끼어 있다
                yield {"lineBreak": "\n", "tab": "\t", "nbSpace": " ", "fwSpace": " "}.get(_tag(x), "")
                yield x.tail or ""
        elif t in ("tab", "ptab"):
            yield "\t"
        elif t in ("br", "cr", "lineBreak"):
            yield "\n"
        elif t in ("noBreakHyphen", "hyphen"):
            yield "-"
        else:
            yield from _inline(ch)


def _inner(el) -> Iterator:
    """문단 안에 든 표와 글상자."""
    for ch in el:
        t = _tag(ch)
        if t in _SKIP:
            continue
        if t in ("tbl", "txbxContent", "subList"):
            yield ch
        else:
            yield from _inner(ch)


def _flat(el) -> str:
    """표 칸 하나의 글. 칸 안의 표도 한 줄로 편다."""
    sub = _Out()
    try:
        _blocks(el, sub)
    except _Full:
        pass
    return " ".join(x.strip("| ") for x in sub.lines if x.strip())


def _blocks(el, out: _Out) -> None:
    for ch in el:
        t = _tag(ch)
        if t in _SKIP:
            continue
        if t == "p":
            text = "".join(_inline(ch))
            inner = list(_inner(ch))
            if text.strip() or not inner:
                out.add(text)
            for x in inner:
                _table(x, out) if _tag(x) == "tbl" else _blocks(x, out)
        elif t == "tbl":
            _table(ch, out)
        else:
            _blocks(ch, out)


def _table(tbl, out: _Out) -> None:
    out.add("")
    for tr in tbl:
        if _tag(tr) == "tr" and (row := _row([_flat(tc) for tc in tr if _tag(tc) == "tc"])):
            out.add(row)
    out.add("")


def _docx(z, names, out) -> None:
    _blocks(_xml(z, "word/document.xml"), out)
    for part, title in (("word/footnotes.xml", "각주"), ("word/endnotes.xml", "미주")):
        if part in names:
            sub = _Out()
            _blocks(_xml(z, part), sub)
            if sub.text():
                out.add(f"\n[{title}]")
                out.add(sub.text())


def _numbered(names, rx: str) -> list[str]:
    found = [(int(m.group(1)), n) for n in names if (m := re.fullmatch(rx, n))]
    return [n for _, n in sorted(found)]


def _pptx(names, z, out) -> None:
    for i, n in enumerate(_numbered(names, r"ppt/slides/slide(\d+)\.xml"), 1):
        out.add(f"[{i}번 슬라이드]")
        _blocks(_xml(z, n), out)
        out.add("")


def _hwpx(z, names, out) -> None:
    if "META-INF/manifest.xml" in names and b"encryption-data" in z.read("META-INF/manifest.xml"):
        raise Unreadable(LOCKED)
    for n in _numbered(names, r"Contents/section(\d+)\.xml"):
        _blocks(_xml(z, n), out)


# --- 엑셀 ---
def _cell(v) -> str:
    import datetime as dt

    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        return f"{v:.15g}" if abs(v) < 1e15 else str(v)
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d") if v.time() == dt.time() else v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, dt.time):
        return v.strftime("%H:%M")
    return str(v)


def _sheets(sheets, out: _Out) -> None:
    """sheets: (이름, 숨김, 줄들). 숨긴 시트는 넣은 사람이 모를 수 있어 빼고 알린다."""
    hidden, cut = 0, []
    try:
        for name, off, rows in sheets:
            if off:
                hidden += 1
                continue
            n = 0
            for cells in rows:
                if not (row := _row(cells)):
                    continue
                if not n:
                    out.add(f"\n[시트: {name}]")
                n += 1
                if n > MAX_ROWS:
                    cut.append(name)
                    break
                out.add(row)
    finally:
        if cut:
            out.notes.append(f"줄이 많아 앞 {MAX_ROWS}줄만 넣은 시트: {', '.join(cut[:10])}")
        if hidden:
            out.notes.append(f"숨긴 시트 {hidden}개는 뺌")


def _xlsx(data: bytes, out: _Out) -> None:
    import warnings

    import openpyxl

    warnings.simplefilter("ignore")
    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)

    def rows(ws):
        ws.reset_dimensions()  # 크기를 틀리게 적어 둔 파일이 있다
        return ([_cell(v) for v in r[:100]] for r in ws.iter_rows(values_only=True))

    _sheets(((ws.title, ws.sheet_state != "visible", rows(ws)) for ws in book.worksheets), out)


def _xls(data: bytes, out: _Out) -> None:
    import xlrd

    try:
        book = xlrd.open_workbook(file_contents=data, logfile=io.StringIO())
    except xlrd.XLRDError as e:
        raise Unreadable(LOCKED if "encrypted" in str(e) else BROKEN) from None

    def value(c) -> str:
        if c.ctype == xlrd.XL_CELL_DATE:
            try:
                return _cell(xlrd.xldate_as_datetime(c.value, book.datemode))
            except (ValueError, OverflowError):
                return _cell(c.value)
        if c.ctype == xlrd.XL_CELL_BOOLEAN:
            return _cell(bool(c.value))
        return "" if c.ctype == xlrd.XL_CELL_ERROR else _cell(c.value)

    _sheets(((s.name, s.visibility != 0, ([value(c) for c in s.row(i)[:100]] for i in range(s.nrows)))
             for s in book.sheets()), out)


def _html(data: bytes, out: _Out) -> None:
    from html.parser import HTMLParser

    from .textfile import read_text

    class P(HTMLParser):
        row: list[str] | None = None
        buf = ""
        skip = 0

        def flush(self):
            if self.row is None and self.buf.strip():
                out.add(re.sub(r"\s+", " ", self.buf).strip())
            if self.row is None:
                self.buf = ""

        def handle_starttag(self, tag, attrs):
            if tag in ("style", "script"):
                self.skip += 1
            elif tag == "tr":
                self.flush()
                self.row, self.buf = [], ""
            elif tag in ("td", "th") and self.row is not None:
                self.buf = ""
            elif tag in ("br", "p", "div", "table"):
                self.flush()
                self.buf += " "

        def handle_endtag(self, tag):
            if tag in ("style", "script"):
                self.skip = max(0, self.skip - 1)
            elif tag in ("td", "th") and self.row is not None:
                self.row.append(self.buf)
                self.buf = ""
            elif tag == "tr" and self.row is not None:
                if row := _row(self.row):
                    out.add(row)
                self.row, self.buf = None, ""

        def handle_data(self, d):
            if not self.skip:
                self.buf += d

    p = P()
    p.feed(read_text(data) or "")
    p.flush()


# --- 예전 형식(OLE): hwp, doc, xls ---
def _ole(data: bytes, out: _Out) -> None:
    import olefile

    with olefile.OleFileIO(io.BytesIO(data)) as ole:
        if ole.exists("EncryptedPackage"):  # 암호를 건 docx·xlsx·pptx
            raise Unreadable(LOCKED)
        if ole.exists("FileHeader") and ole.openstream("FileHeader").read(17) == b"HWP Document File":
            return _hwp(ole, out)
        if ole.exists("WordDocument"):
            return _doc(ole, out)
        if ole.exists("Workbook") or ole.exists("Book"):
            return _xls(data, out)
        if ole.exists("PowerPoint Document"):
            raise Unreadable("옛 파워포인트(ppt) 문서임. pptx로 저장해 다시 넣어 주세요")
    raise Unreadable(BROKEN)


def _doc(ole, out: _Out) -> None:
    """워드 97~2003: 조각 표(piece table)를 따라 본문을 잇는다."""
    w = ole.openstream("WordDocument").read()
    flags = struct.unpack_from("<H", w, 0x0A)[0]
    if flags & 0x0100:
        raise Unreadable(LOCKED)
    table = ole.openstream("1Table" if flags & 0x0200 else "0Table").read()
    main = struct.unpack_from("<I", w, 0x4C)[0]  # 본문 글자 수(머리글·각주는 그 뒤에 있다)
    at, size = struct.unpack_from("<II", w, 0x01A2)
    clx, i = table[at:at + size], 0
    while i < len(clx) and clx[i] == 1:
        i += 3 + struct.unpack_from("<H", clx, i + 1)[0]
    if i >= len(clx) or clx[i] != 2:
        raise Unreadable(BROKEN)
    size = struct.unpack_from("<I", clx, i + 1)[0]
    plc = clx[i + 5:i + 5 + size]
    n = (size - 4) // 12
    cps = struct.unpack_from(f"<{n + 1}I", plc)
    text = ""
    for k in range(n):
        fc = struct.unpack_from("<I", plc, 4 * (n + 1) + 8 * k + 2)[0]
        count = cps[k + 1] - cps[k]
        if fc & 0x40000000:
            start = (fc & 0x3FFFFFFF) // 2
            text += w[start:start + count].decode("cp1252", "replace")
        else:
            text += w[fc:fc + count * 2].decode("utf-16-le", "replace")
    text = text[:main]
    while re.search(r"\x13[^\x13\x15]*\x15", text):  # 필드: 명령은 버리고 보이는 결과만
        text = re.sub(r"\x13([^\x13\x15]*)\x15", lambda m: m.group(1).partition("\x14")[2], text)
    text = text.replace("\x0b", "\n").replace("\x0c", "\n").replace("\x1e", "-").replace("\xa0", " ")
    cells: list[str] = []
    for para, end in re.findall(r"([^\r\x07]*)([\r\x07]|$)", text):
        para = re.sub(r"[\x00-\x08\x0e-\x1f]", "", para)
        if end == "\x07":
            if not para and cells and cells[-1] is not None:  # 줄 끝 표시
                out.add(_row([c or "" for c in cells]))
                cells = []
            else:
                cells.append(para)
        else:
            for c in cells:
                out.add(c)
            cells = []
            out.add(para)


_HWP_WIDE = {*range(1, 10), *range(11, 13), *range(14, 24)}  # 8글자 자리를 차지하는 제어 문자


def _hwp(ole, out: _Out) -> None:
    flags = struct.unpack_from("<I", ole.openstream("FileHeader").read(), 36)[0]
    if flags & 0x02:
        raise Unreadable(LOCKED)
    if flags & 0x14:
        raise Unreadable("배포용·보안 문서라 읽을 수 없음. 한글에서 일반 문서나 PDF로 저장해 다시 넣어 주세요")
    names = {"/".join(p) for p in ole.listdir()}
    for name in _numbered(names, r"BodyText/Section(\d+)"):
        raw = ole.openstream(name).read()
        if flags & 1:
            d = zlib.decompressobj(-15)
            raw = d.decompress(raw, MAX_UNPACKED)
        _hwp_blocks(_hwp_tree(raw), out)


def _hwp_tree(raw: bytes) -> list:
    """기록(record)을 깊이대로 묶는다: [종류, 내용, [아래 기록]]."""
    root: list = [0, b"", []]
    stack, i = [(-1, root)], 0
    while i + 4 <= len(raw):
        h = struct.unpack_from("<I", raw, i)[0]
        i += 4
        size = h >> 20
        if size == 0xFFF:
            size = struct.unpack_from("<I", raw, i)[0]
            i += 4
        level, node = (h >> 10) & 0x3FF, [h & 0x3FF, raw[i:i + size], []]
        i += size
        while stack[-1][0] >= level:
            stack.pop()
        stack[-1][1][2].append(node)
        stack.append((level, node))
    return root[2]


def _hwp_text(data: bytes) -> str:
    codes = struct.unpack(f"<{len(data) // 2}H", data[:len(data) // 2 * 2])
    units, i = [], 0
    while i < len(codes):
        c = codes[i]
        if c in _HWP_WIDE:
            if c == 9:
                units.append(9)
            i += 8
            continue
        if c >= 32:
            units.append(c)
        elif c == 10:
            units.append(10)
        elif c == 24:
            units.append(ord("-"))
        elif c in (30, 31):
            units.append(32)
        i += 1
    return struct.pack(f"<{len(units)}H", *units).decode("utf-16-le", "replace")


def _hwp_blocks(nodes: list, out: _Out) -> None:
    for tag, data, kids in nodes:
        if tag == 66:  # 문단
            text = "".join(_hwp_text(d) for t, d, _ in kids if t == 67)
            ctrls = [k for k in kids if k[0] == 71]
            if text.strip() or not ctrls:
                out.add(text)
            _hwp_blocks(ctrls, out)
        elif tag == 71 and data[:4] == b" lbt":
            _hwp_table(kids, out)
        elif tag == 71 and data[:4] in (b"daeh", b"toof"):  # 쪽마다 되풀이되는 머리말·꼬리말
            continue
        else:
            _hwp_blocks(kids, out)


def _hwp_table(kids: list, out: _Out) -> None:
    cells: list[tuple[int, int, list]] = []  # (줄, 칸, 문단들)
    seen = False
    for node in kids:
        if node[0] == 77:
            seen = True
        elif node[0] == 72:
            if seen and len(node[1]) >= 12:
                col, row = struct.unpack_from("<HH", node[1], 8)
                cells.append((row, col, list(node[2])))
            else:  # 표 제목
                _hwp_blocks(node[2], out)
        elif cells:
            cells[-1][2].append(node)
        else:
            _hwp_blocks([node], out)
    out.add("")
    rows: dict[int, dict[int, str]] = {}
    for row, col, paras in cells:
        sub = _Out()
        try:
            _hwp_blocks(paras, sub)
        except _Full:
            pass
        rows.setdefault(row, {})[col] = " ".join(x.strip("| ") for x in sub.lines if x.strip())
    for _, r in sorted(rows.items()):
        if line := _row([t for _, t in sorted(r.items())]):
            out.add(line)
    out.add("")


def _main() -> None:
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (TIMEOUT, TIMEOUT))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    stdout, sys.stdout = sys.stdout, sys.stderr  # 라이브러리가 찍는 말이 결과에 섞이지 않게
    text = note = why = ""
    try:
        text, note = extract(sys.stdin.buffer.read())
    except Unreadable as e:
        why = str(e)
    except Exception as e:  # noqa: BLE001 어떤 파일이든 까닭 한 줄로 끝낸다
        print(type(e).__name__, file=sys.stderr)
        why = BROKEN
    json.dump({"text": text, "note": note, "why": why}, stdout, ensure_ascii=True)


if __name__ == "__main__":
    _main()
