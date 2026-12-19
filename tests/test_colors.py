import json
import shutil
import subprocess

import pytest

from note_server.core.colors import CARD_BG, MIN_CONTRAST, SUGGEST_JS, _dist, _hex_to_lab, candidates, contrast, suggest

DEFAULTS = ["#2f5d50", "#6f8fb8", "#c9a56a"]


def test_same_name_same_color_and_differs_by_name():
    assert suggest("점검", DEFAULTS) == suggest("점검", DEFAULTS) == suggest(" 점검 ", DEFAULTS)
    assert len({suggest(n, DEFAULTS) for n in ("점검", "회의록", "출장", "교육", "개발")}) == 5


@pytest.mark.parametrize("mode", ["light", "dark", "both"])
def test_candidates_readable_in_theme_and_away_from_taken(mode):
    cs = candidates("점검", DEFAULTS, mode, 8)
    assert len(cs) == 8 and len(set(cs)) == 8
    bgs = CARD_BG.values() if mode == "both" else [CARD_BG[mode]]
    for c in cs:
        assert all(contrast(c, bg) >= MIN_CONTRAST for bg in bgs)
        assert all(_dist(_hex_to_lab(c), _hex_to_lab(t)) >= 0.09 for t in DEFAULTS)


def test_light_and_dark_give_different_suggestions():
    assert candidates("점검", DEFAULTS, "light")[0] != candidates("점검", DEFAULTS, "dark")[0]


def test_many_unsaved_rows_do_not_collide_and_full_list_still_gets_colors():
    taken = list(DEFAULTS)
    for i in range(27):  # 30개 꽉 채우기
        taken.append(suggest(f"구분{i}", taken))
    assert len(set(taken)) == 30
    assert all(c.startswith("#") and len(c) == 7 for c in taken)
    assert len(candidates("하나 더", taken, "both", 8)) == 8


def test_set_categories_fills_blank_colors_without_overlap(vault):
    out = vault.sched.set_categories([
        {"name": "업무", "color": "#2f5d50"}, {"name": "점검", "color": ""}, {"name": "출장", "color": ""}])
    a, b = out[1]["color"], out[2]["color"]
    assert a and b and a != b and "#2f5d50" not in (a, b)
    assert a == suggest("점검", ["#2f5d50"]) and b == suggest("출장", ["#2f5d50", a])
    # 이미 있는 색은 바꾸지 않는다
    again = vault.sched.set_categories(out)
    assert [c["color"] for c in again] == [c["color"] for c in out]


@pytest.mark.skipif(not shutil.which("node"), reason="node 없음")
def test_js_matches_python():
    cases = [("점검", DEFAULTS, "light"), ("출장", DEFAULTS, "dark"), ("", [], "both"),
             ("Meeting 회의", DEFAULTS + ["#5161b3", "#0b7c75"], "both"), ("x", [], "nope")]
    script = ("globalThis.window = globalThis;" + SUGGEST_JS
              + f"const cs = {json.dumps(cases, ensure_ascii=False)};"
              + "console.log(JSON.stringify(cs.map(c => window.suggestColors(c[0], c[1], c[2], 8))));")
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [candidates(n, t, m, 8) for n, t, m in cases]


def test_settings_form_new_rows_get_suggested_color(vault, tmp_path):
    import re

    from .test_review import PW, _client

    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW, "next": "/notes/settings"})
    page = c.get("/notes/settings").text
    assert "data-cats" in page and "cdice" in page and "cadd" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    # 저장 안 한 새 줄 둘(색을 안 고름 = 회색) + 직접 고른 새 줄 하나
    c.post("/schedule/settings", data={
        "csrf": csrf, "action": "categories", "old": ["업무", "회의", "개인", "", "", ""],
        "name": ["업무", "회의", "개인", "점검", "출장", "교육"],
        "color": ["#2f5d50", "#6f8fb8", "#c9a56a", "#8a948f", "#8a948f", "#123456"]})
    cats = {x["name"]: x["color"] for x in vault.sched.categories()}
    assert cats["교육"] == "#123456"
    assert cats["점검"] != "#8a948f" and cats["출장"] != "#8a948f" and cats["점검"] != cats["출장"]
    assert "window.suggestColors" in c.get("/notes/app.js").text
