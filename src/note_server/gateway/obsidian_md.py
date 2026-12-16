"""옵시디언 마크다운을 웹 화면용 HTML로 바꾼다(읽기 전용).

CommonMark(+표·취소선) 위에 옵시디언 기본 문법을 얹는다.
- [[위키링크]], [[노트#제목|별칭]]          → 노트 열기 링크
- ![[노트]], ![[노트#제목]], ![[그림.png|300]] → 노트 내용 끼워 넣기, 그림 보이기(embed 콜백)
- - [ ] / - [x] 할 일                        → 체크박스(표시만)
- > [!note] 제목, > [!tip]- 접힘              → 콜아웃
- ==강조==                                    → 형광펜
- [^1] 각주와 [^1]: 내용                      → 각주
- $수식$, $$수식$$                            → MathML(브라우저가 직접 그림)
- %%주석%%                                    → 숨김
- #태그                                       → 태그 표시
원문 HTML은 그대로 쓰지 않는다(html=False). 코드 블록·인라인 코드 안은 건드리지 않는다.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from urllib.parse import quote

from markdown_it import MarkdownIt

try:
    from latex2mathml.converter import convert as _latex
except ImportError:  # pragma: no cover - 의존성이 없으면 수식은 글자로
    _latex = None

_MD = MarkdownIt("commonmark", {"html": False}).enable("table").enable("strikethrough")

# 본문 안에 잠깐 끼워 두는 자리표시(사용자 글에 나올 일이 없는 문자)
_P0, _P1 = "", ""
_FENCE = re.compile(r"^( {0,3})(`{3,}|~{3,})[^\n]*\n.*?(?:^\1\2[`~]*[ \t]*$|\Z)", re.DOTALL | re.MULTILINE)
_INLINE_CODE = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)", re.DOTALL)
_WIKI = re.compile(r"(!?)\[\[([^\]|#^]*)((?:#[^\]|]*)?)(?:\|([^\]]*))?\]\]")
_COMMENT = re.compile(r"%%.*?%%", re.DOTALL)
_FN_DEF = re.compile(r"^\[\^([^\]\s]+)\]:[ \t]*(.*(?:\n(?:[ \t]{2,}|\t).*)*)", re.MULTILINE)
_FN_REF = re.compile(r"\[\^([^\]\s]+)\]")
_MATH_BLOCK = re.compile(r"\$\$(.+?)\$\$", re.DOTALL)
_MATH_INLINE = re.compile(r"(?<![\\$\w])\$(?=\S)([^$\n]+?)(?<=\S)\$(?![\w$])")
_HIGHLIGHT = re.compile(r"==(?=\S)(.+?)(?<=\S)==")
_TAG = re.compile(r"(?<![\w/&#])#([\w/-]*[^\W\d_][\w/-]*)")
_SLOT = re.compile(_P0 + r"(\d+)" + _P1)
_TASK = re.compile(r"<li>(\s*<p>)?\[([ xX/\-])\]\s")
_CALLOUT = re.compile(r"<blockquote>\s*<p>\[!([\w-]+)\]([+-]?)[ \t]*([^\n<]*)(\n|</p>)")

IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "avif"}
CALLOUT_KIND = {  # 옵시디언 콜아웃 이름 → 색 묶음, 기본 제목
    "note": ("info", "메모"), "info": ("info", "정보"), "todo": ("info", "할 일"),
    "abstract": ("teal", "요약"), "summary": ("teal", "요약"), "tldr": ("teal", "요약"),
    "tip": ("teal", "팁"), "hint": ("teal", "팁"), "important": ("teal", "중요"),
    "success": ("ok", "완료"), "check": ("ok", "확인"), "done": ("ok", "완료"),
    "question": ("warn", "질문"), "help": ("warn", "질문"), "faq": ("warn", "질문"),
    "warning": ("warn", "주의"), "caution": ("warn", "주의"), "attention": ("warn", "주의"),
    "failure": ("err", "실패"), "fail": ("err", "실패"), "missing": ("err", "없음"),
    "danger": ("err", "위험"), "error": ("err", "오류"), "bug": ("err", "버그"),
    "example": ("purple", "예시"), "quote": ("gray", "인용"), "cite": ("gray", "인용"),
}

# embed(target, heading, size, depth) → 끼워 넣을 HTML. None이면 링크만 둔다.
EmbedFn = Callable[[str, str, str, int], "str | None"]


def anchor(heading: str) -> str:
    """제목 → 문서 안 이동용 id(공백은 -)."""
    return re.sub(r"\s+", "-", heading.strip().lower())


def note_href(title: str, heading: str = "") -> str:
    return f"/notes/open?title={quote(title)}" + (f"#{quote(anchor(heading))}" if heading else "")


class _Ctx:
    def __init__(self, embed: EmbedFn | None, depth: int):
        self.slots: list[str] = []
        self.embed = embed
        self.depth = depth
        self.notes: dict[str, str] = {}
        self.order: list[str] = []

    def slot(self, html_: str) -> str:
        self.slots.append(html_)
        return f"{_P0}{len(self.slots) - 1}{_P1}"


_MATHML_TAGS = {"math", "mrow", "mi", "mn", "mo", "ms", "mtext", "mspace", "msup", "msub", "msubsup", "mfrac", "msqrt",
                "mroot", "mstyle", "mpadded", "mphantom", "menclose", "munder", "mover", "munderover", "mtable", "mtr",
                "mtd", "mlabeledtr", "semantics", "annotation", "mfenced", "merror", "mmultiscripts", "mprescripts",
                "none"}
_TAG_RE = re.compile(r"<\s*/?\s*([a-zA-Z][\w:-]*)([^>]*)>")


def _safe_mathml(out: str) -> bool:
    """변환 결과에 MathML 말고 다른 태그나 위험한 속성이 없는지(\\text{<img ...>} 같은 것을 막는다)."""
    for m in _TAG_RE.finditer(out):
        if m.group(1).lower() not in _MATHML_TAGS:
            return False
        if re.search(r"(?i)\b(on\w+|href|src|xlink:\w+|style)\s*=", m.group(2)):
            return False
    return "<" not in _TAG_RE.sub("", out)


def _math(tex: str, block: bool) -> str:
    tex = tex.strip()
    if _latex:
        try:
            out = _latex(tex, display="block" if block else "inline")
            if not _safe_mathml(out):
                raise ValueError("unsafe")
            return f'<div class="math">{out}</div>' if block else f'<span class="math">{out}</span>'
        except Exception:  # noqa: BLE001, S110 - 못 읽는 수식은 글자로
            pass
    code = html.escape(tex)
    return f'<pre class="math">{code}</pre>' if block else f'<code class="math">{code}</code>'


def _wiki(ctx: _Ctx, m: re.Match) -> str:
    bang, target, head, alias = m.group(1), m.group(2).strip(), m.group(3).lstrip("#").strip(), m.group(4)
    if bang and target.lower().endswith(".base"):  # Bases 표는 옵시디언에서만 그려진다
        name = html.escape(target.rsplit("/", 1)[-1].removesuffix(".base"))
        return ctx.slot(f'<div class="emb-base"><b>▦ {name}</b><span>Bases 표 · 옵시디언에서 보여요</span></div>')
    if bang:
        got = ctx.embed(target, head, (alias or "").strip(), ctx.depth) if ctx.embed else None
        if got is not None:
            return ctx.slot(got)
        alias = alias or target.rsplit("/", 1)[-1]
    label = (alias or (f"{target} › {head}" if head and target else head or target)).strip()
    href = note_href(target, head) if target else f"#{quote(anchor(head))}"
    return f"[{_esc_label(label)}]({href})"


def _esc_label(s: str) -> str:
    return re.sub(r"([\[\]\\*_`])", r"\\\1", s)


def _prep(text: str, ctx: _Ctx) -> str:
    """코드가 아닌 글에 옵시디언 문법을 자리표시로 바꿔 둔다."""
    text = _COMMENT.sub("", text)

    def defs(m: re.Match) -> str:
        key = m.group(1)
        ctx.notes[key] = re.sub(r"\n[ \t]+", "\n", m.group(2)).strip()
        return ""

    text = _FN_DEF.sub(defs, text)
    text = _MATH_BLOCK.sub(lambda m: "\n\n" + ctx.slot(_math(m.group(1), True)) + "\n\n", text)
    out, pos = [], 0
    for m in _INLINE_CODE.finditer(text):
        out.append(_inline(text[pos:m.start()], ctx))
        out.append(m.group(0))
        pos = m.end()
    out.append(_inline(text[pos:], ctx))
    return "".join(out)


def _inline(s: str, ctx: _Ctx) -> str:
    s = _MATH_INLINE.sub(lambda m: ctx.slot(_math(m.group(1), False)), s)
    s = _WIKI.sub(lambda m: _wiki(ctx, m), s)

    def ref(m: re.Match) -> str:
        key = m.group(1)
        if key not in ctx.order:
            ctx.order.append(key)
        n = ctx.order.index(key) + 1
        k = html.escape(key)
        return ctx.slot(f'<sup class="fnref"><a href="#fn-{k}" id="fnref-{k}">{n}</a></sup>')

    s = _FN_REF.sub(ref, s)
    s = _HIGHLIGHT.sub(lambda m: ctx.slot("<mark>") + m.group(1) + ctx.slot("</mark>"), s)
    s = re.sub(r"(?m)^(\s{0,3}#{1,6}\s)", lambda m: m.group(1).replace("#", ""), s)  # 제목 기호는 보호
    s = _TAG.sub(lambda m: ctx.slot(f'<span class="tag">#{html.escape(m.group(1))}</span>'), s)
    return s.replace("", "#")


def _callouts(h: str) -> str:
    """> [!type] 제목 형태의 인용문을 콜아웃 상자로."""
    while True:
        m = _CALLOUT.search(h)
        if not m:
            return h
        # 짝이 되는 </blockquote> 찾기
        depth, i = 1, m.end()
        tag = re.compile(r"<blockquote>|</blockquote>")
        end = len(h)
        for t in tag.finditer(h, m.end()):
            depth += 1 if t.group(0) == "<blockquote>" else -1
            if depth == 0:
                end = t.start()
                i = t.end()
                break
        kind = m.group(1).lower()
        color, default = CALLOUT_KIND.get(kind, ("info", m.group(1)))
        title = m.group(3).strip() or default
        rest = h[m.end():end]
        body = ("<p>" + rest) if m.group(4) == "\n" else rest
        body = body.strip()
        head = f'<span class="ci"></span>{title}'
        if m.group(2):
            box = (f'<details class="callout c-{color}" data-callout="{html.escape(kind)}"{" open" if m.group(2) == "+" else ""}>'
                   f'<summary class="ct">{head}</summary><div class="cb">{body}</div></details>')
        else:
            box = (f'<div class="callout c-{color}" data-callout="{html.escape(kind)}"><div class="ct">{head}</div>'
                   + (f'<div class="cb">{body}</div>' if body else "") + "</div>")
        h = h[:m.start()] + box + h[i:]


def _tasks(h: str) -> str:
    def rep(m: re.Match) -> str:
        mark = m.group(2)
        done = mark in "xX"
        state = {" ": "todo", "x": "done", "X": "done", "/": "doing", "-": "cancel"}[mark]
        box = (f'<input type="checkbox" disabled{" checked" if done else ""} aria-label="{"끝난 일" if done else "할 일"}">'
               if state in ("todo", "done") else f'<span class="tbox {state}" aria-hidden="true"></span>')
        return f'<li class="task {state}">{m.group(1) or ""}{box} '

    return _TASK.sub(rep, h)


def render(md: str, embed: EmbedFn | None = None, depth: int = 0) -> str:
    ctx = _Ctx(embed, depth)
    out, pos = [], 0
    for m in _FENCE.finditer(md):
        out.append(_prep(md[pos:m.start()], ctx))
        out.append(m.group(0))
        pos = m.end()
    out.append(_prep(md[pos:], ctx))
    h = _MD.render("".join(out))
    if ctx.order or ctx.notes:
        items = []
        for key in ctx.order:
            k = html.escape(key)
            txt = ctx.notes.get(key, "")
            items.append(f'<li id="fn-{k}">{_MD.renderInline(_prep(txt, ctx))} <a href="#fnref-{k}" class="fnback" '
                         f'aria-label="본문으로">↩</a></li>')
        if items:
            h += f'<section class="footnotes"><ol>{"".join(items)}</ol></section>'
    h = _tasks(h)
    # 혼자 있는 자리표시(끼워 넣은 노트·수식 블록)는 문단으로 감싸지 않는다
    h = re.sub(r"<p>\s*(" + _P0 + r"\d+" + _P1 + r")\s*</p>", r"\1", h)
    for _ in range(3):  # 각주 안의 자리표시 등 겹친 것까지
        h = _SLOT.sub(lambda m: ctx.slots[int(m.group(1))], h)
    return _callouts(h)


_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def section(body: str, heading: str) -> str | None:
    """노트 본문에서 제목(또는 ^블록 id) 부분만 떼어 낸다. 없으면 None."""
    lines = body.splitlines()
    if heading.startswith("^"):
        mark = " " + heading
        for i, ln in enumerate(lines):
            if ln.rstrip().endswith(mark):
                return ln.rstrip()[: -len(mark)]
        return None
    out: list[str] | None = None
    level = 0
    for ln in lines:
        m = _HEADING.match(ln)
        if out is None:
            if m and anchor(m.group(2)) == anchor(heading):
                out, level = [], len(m.group(1))
        elif m and len(m.group(1)) <= level:
            break
        else:
            out.append(ln)
    return "\n".join(out).strip() if out is not None else None
