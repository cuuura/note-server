"""검색창 미리보기(/notes/find)."""
import pytest

from .conftest import HOWTO_PROPS, HOWTO_SECTIONS
from .test_review import PW, _client


@pytest.fixture
def notes(vault, full):
    for i in range(6):
        vault.create(full, type="howto", title=f"이관 절차 {i}", properties=HOWTO_PROPS, sections=HOWTO_SECTIONS)
    vault.create(full, type="howto", title="적재 점검", properties=HOWTO_PROPS,
                 sections={**HOWTO_SECTIONS, "절차": "1. 건수 비교\n2. " + "가" * 60 + " 이관 뒤 확인"})
    return vault


def test_find_top_five_and_total(notes, tmp_path):
    c = _client(notes, tmp_path)
    assert c.get("/notes/find", params={"q": "이관"}).status_code == 401
    c.post("/review/login", data={"username": "me", "password": PW})
    r = c.get("/notes/find", params={"q": "이관"})
    d = r.json()
    assert r.headers["cache-control"] == "no-store" and "x-note-page" not in r.headers
    assert d["total"] == 7 and len(d["items"]) == 5
    assert [i["title"] for i in d["items"]] == [h["title"] for h in notes.search("이관", limit=5)["results"]]
    assert all(i["url"].startswith("/notes/n/") and i["kind"].startswith("#") for i in d["items"])
    assert c.get("/notes/find", params={"q": " "}).json() == {"total": 0, "items": [], "words": [], "partial": False}


def test_find_line_is_where_the_word_is(notes, tmp_path):
    c = _client(notes, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    [it] = c.get("/notes/find", params={"q": "뒤 확인"}).json()["items"]
    assert it["title"] == "적재 점검"
    assert it["line"].startswith("…") and it["line"].endswith("이관 뒤 확인")


def test_find_leaves_out_secret_notes(vault, tmp_path):
    c = _client(vault, tmp_path)
    c.post("/review/login", data={"username": "me", "password": PW})
    for q in ("WAS 1 접속", "10.1.2.3"):
        assert c.get("/notes/find", params={"q": q}).json()["total"] == 0
