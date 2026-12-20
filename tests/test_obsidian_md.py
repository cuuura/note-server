from note_server.gateway.obsidian_md import code_html, render, section


def test_obsidian_syntax():
    md = (
        "- [ ] 할 일 ==중요== #업무/태그\n- [x] 끝남 [[A사|에이]]\n\n"
        "> [!warning]- 주의\n> 본문 **굵게**\n\n"
        "수식 $x^2$ 와 각주[^a] `==코드==` %%숨김%%\n\n"
        "![[다른 노트#요약]]\n\n![[표.base]]\n\n"
        "```\n- [ ] ==그대로== [[링크]]\n```\n\n[^a]: 각주 내용\n"
    )
    h = render(md, embed=lambda t, hd, sz, d: f'<div class="embed">{t}|{hd}</div>')
    assert '<li class="task todo"><input type="checkbox" disabled' in h
    assert '<li class="task done"><input type="checkbox" disabled checked' in h
    assert "<mark>중요</mark>" in h and '<span class="tag">#업무/태그</span>' in h
    assert '<details class="callout c-warn"' in h and "<strong>굵게</strong>" in h
    assert "<math" in h and 'href="#fn-a"' in h and '<li id="fn-a">각주 내용' in h
    assert "<code>==코드==</code>" in h and "숨김" not in h
    assert '<div class="embed">다른 노트|요약</div>' in h and "emb-base" in h
    assert "- [ ] ==그대로== [[링크]]" in h  # 코드 블록은 그대로
    assert 'href="/notes/open?title=A%EC%82%AC">에이</a>' in h


def test_unsafe_input_stays_escaped():
    h = render(r"$\text{<img src=x onerror=alert(1)>}$ <script>x</script> [[a|<b>]] ==<s>==")
    assert "<img" not in h and "<script" not in h and "<b>" not in h and "<s>" not in h


def test_section():
    body = "## 정의\n내용 ^blk1\n### 하위\n더\n## 다음\n끝"
    assert section(body, "정의") == "내용 ^blk1\n### 하위\n더"
    assert section(body, "^blk1") == "내용"
    assert section(body, "없음") is None


def test_code_blocks_have_language_and_copy():
    h = render("```sql\nselect '<x>' from t;\n```\n\n```sh\necho hi\n```\n\n```\n[[링크]]\n```\n")
    assert h.count('class="cbc"') == 3
    assert 'data-lang="sql"' in h and '<span class="cbn">SQL</span>' in h and '<span class="k">select</span>' in h
    assert "&#39;&lt;x&gt;&#39;" in h or "'&lt;x&gt;'" in h  # 코드 속 꺾쇠는 이스케이프
    assert 'data-lang="bash"' in h  # sh → bash
    assert 'data-lang="text"' in h and "[[링크]]" in h and "<a " not in h
    assert code_html("<b>", "모르는언어") == "&lt;b&gt;"


def test_sentence_glued_to_table_is_not_a_row():
    h = render("| a | b |\n|---|---|\n| 1 | 2 |\n이어지는 문장.\n")
    assert "<td>이어지는 문장.</td>" not in h
    assert "</table>\n<p>이어지는 문장.</p>" in h


def test_close_tables_leaves_code_and_quotes():
    from note_server.core.note import close_tables

    for src in ("```\n| a |\n|---|\nx\n```\n", "> | a |\n> |---|\n> 문장\n", "| a |\n|---|\n| 1 |\n\n끝\n"):
        assert close_tables(src) == src
    assert close_tables("| a |\n|---|\n| 1 |\n끝") == "| a |\n|---|\n| 1 |\n\n끝"


def test_render_hostile_input_is_safe_and_fast():
    import time

    from note_server.gateway.obsidian_md import MAX_RENDER, render

    assert "x" in render("x \ue000999\ue001 y \ue0000\ue001 #tag")  # 자리표시 문자가 글에 있어도 깨지지 않는다
    for md in ("[[a|" * 25_000, "`" * 150_000, "==a " * 40_000, "![[" * 30_000, "> [!note] x\n" * 15_000):
        t = time.monotonic()
        render(md)
        assert time.monotonic() - t < 5
    big = render("<b>" + "가" * MAX_RENDER)
    assert big.startswith("<pre") and "<b>" not in big


def test_links_only_known_schemes():
    h = render("[a](https://a.io/x) [b](mailto:a@b.c) [c](/notes/open?title=x) [d](#제목) [e](다른.md) [[노트]]\n\n"
               "<https://auto.io>")
    assert h.count("<a ") == 7
    bad = ("[a](obsidian://open?vault=x) [b](ms-msdt:/id) [c](file:///etc/passwd) [d](javascript:alert(1)) "
           "[e](data:text/html,x) [f](//evil.io/x) [g](JaVaScRiPt:x) [h](vbscript:x) [i](smb://h/s) [j](ftp://h/f)\n\n"
           "<obsidian://open>  ![그림](file:///c:/x.png) ![p](obsidian://x)")
    h = render(bad)
    assert "<a " not in h and "<img" not in h and "obsidian://open?vault=x" in h  # 링크가 아니라 글자로 남는다
