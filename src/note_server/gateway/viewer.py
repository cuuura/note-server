"""노트 보기 웹 앱 (/notes). 사람 계정(검토자)만, 자기 공간의 노트만 본다.

- 읽기 전용: 검색, 최근 노트, 폴더 트리, 노트 본문(링크 이동, 목차, 백링크), 연결 그래프.
- PC는 3단(폴더 트리 · 본문 · 그래프·목차·백링크), 휴대폰은 1단 + 아래 탭(노트·검색·그래프·일정·승인).
- 연결 그래프(/notes/graph): 이 노트 주변(1·2단계) 또는 전체. 점을 누르면 미리보기 뒤 열기.
  그래프 데이터는 페이지에 JSON으로 넣고 /notes/viewer.js가 그린다(CSP: 같은 출처 스크립트만).
- 비밀 노트(80-private)는 링크를 따라가면 /notes/secret에서 열린다. 창구 컨테이너에 비밀 노트 폴더를
  읽기 전용으로 마운트했을 때만(NOTE_PRIVATE_DIR·NOTE_SPACES_PRIVATE_DIR). 이 폴더는 볼트 밖이라
  MCP 도구·색인·검색은 여전히 이름만 알고 본문은 못 읽는다. 비밀 노트 화면은 기기 사본을 남기지 않는다(no-store).
- 홈 화면에 설치할 수 있다(manifest). 한 번 연 노트는 기기에 사본을 두어 오프라인에서도 열린다.
  로그아웃하면 기기 사본을 지운다(로그아웃 응답의 Clear-Site-Data).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
import threading
import time
from collections import deque
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, unquote, urlencode

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)

from ..core import graph_check
from ..linter.dismissed import Dismissed
from ..linter.findings import sensitive_key
from ..core.checks import rule_label, sensitive_summary
from ..core.colors import SUGGEST_JS, candidates
from ..core.errors import NoteError, Problems
from ..core.knowledge import RUN_WAIT
from ..core.note import body_links, link_targets
from ..core.numbers import title_key
from ..core.repeat import rule_ko
from ..core.relate import as_links
from ..core.schema import (
    AREAS,
    CHECK,
    CONCEPTS,
    CUSTOMERS,
    HUBS,
    INBOX,
    LOGS,
    META,
    NOTES,
    PRIVATE,
    PROJECTS,
    READ_ONLY_FOLDERS,
    SCHEDULE,
    SEALED_FOLDERS,
    UNCHECKED,
    tucked,
)
from ..core.shares import DAY_CHOICES, DEFAULT_DAYS, PASSWORD, Shares, clean_name, password_ok, resolver, unlock_key
from ..core.templates import FORM_LABELS, KINDS, TYPE_KIND, label_of
from ..core.upload_guard import magic_mime, request_too_big
from ..core.usage import human
from ..core.vault import TRASH_DAYS, Agent
from ..masking.private import KIND_LABEL, OLD, _split
from . import ask_view, issue_view, knowledge_view, missing_view, settings_page
from .links import note_url, ref_q, target
from .obsidian_md import CODE_LANGS, IMAGE_EXT, code_css, code_html, section
from .obsidian_md import anchor as md_anchor
from .obsidian_md import render as md_render
from .areas_page import AREAS_JS
from .review import APP_HEAD, COOKIE, TYPE_KO, ReviewApp, _csrf
from .review import BRAND_ICON as ICON
from .secret_lock import unlock_url

_WIKI = re.compile(r"(!?)\[\[([^\]|#\n]{1,300})(#[^\]|\n]{0,300})?(?:\|([^\]\n]{1,300}))?\]\]")
FOLDERS = [
    (AREAS, "영역"), (NOTES, "노트"), (CONCEPTS, "개념"), (PROJECTS, "프로젝트"), (CUSTOMERS, "고객사"), (HUBS, "허브"),
    (LOGS, "기록"), (SCHEDULE, "일정"), (INBOX, "수집함"), (META, "관리"),
]
FOLDER_KO = dict(FOLDERS)
STATUS_KO = {"draft": "초안", "verified": "검증됨", "outdated": "지난 내용", "new": "새 수집", "done": "정리됨",
             "check": "확인 대기", "waiting": "받아쓰는 중", "proposed": "승인 대기", "merged": "병합됨"}


# 그래프 표시 항목: 키 → (그 폴더, 이름). 폴더가 없으면 노트 종류가 아닌 선·점 종류.
GRAPH_FILTERS = {
    "log": (LOGS, "기록"), "task": (SCHEDULE, "일정"), "inbox": (INBOX, "수집함"), "meta": (META, "관리 노트"),
    "source": ("", "출처(원본) 링크"), "missing": ("", "아직 없는 노트"), "orphan": ("", "연결 없는 노트"),
}
GRAPH_DEFAULT = frozenset({"log", "task", "missing", "orphan"})


def _tucked(it: dict) -> bool:
    """목록·트리·그래프에서는 숨기고, 폴더 화면의 '정리된 노트 보기'로만 보는 노트."""
    return tucked(it["path"], it.get("status"))


def _in_tree(it: dict, current: str) -> bool:
    """왼쪽 목록에 보일 노트. 지난 내용은 지금 보는 것이면 보이고, 정리된 수집함 노트는 열어 두어도 보이지 않는다(아직 남은 것처럼 보여서)."""
    return not _tucked(it) or it["path"] == current and not current.startswith(INBOX + "/")


KIND_KO = {**TYPE_KO, "task": "일정", "inbox": "수집함", "meta": "관리 노트"}
# 노트 목록 '고객사·프로젝트로 묶기'에서 '지정 안 됨'에 넣을 종류. 허브·개념·사람·참고 자료·영역처럼
# 고객사·프로젝트보다 위에 있어 소속될 필요가 없는 노트(일정 포함)는 빈 칸이어도 넣지 않는다(2026-12-21 사용자 요청).
BELONGS = {"customer": {"project", "entity"}, "project": {"log", "meeting"}}
# 노트 목록의 모드. 노트는 영역에 따라 개인·업무로 나뉘고, 영역이 없는 노트는 업무로 본다.
MODES = {"personal": "개인", "work": "업무"}
MODE_COOKIE = "note_mode"
MORE_KIND = "그 밖"  # 다섯 종류에 들지 않는 노트(수집함·영역)
# 그래프 점 색 묶음(CSS 클래스 g-<묶음>)
FOLDER_GROUP = {AREAS: "hub", NOTES: "note", CONCEPTS: "note", PROJECTS: "project", CUSTOMERS: "customer", HUBS: "hub",
                LOGS: "log", SCHEDULE: "task", INBOX: "inbox", META: "inbox"}

# 설정 화면에 보여 줄 단축키 목록(실제 동작은 각 요소의 data-key)
SHORTCUTS = [
    ("새로 넣기", "Ctrl", "Space"), ("노트 검색", "Ctrl", "K"), ("노트", "Alt", "N"), ("그래프", "Alt", "G"),
    ("일정", "Alt", "S"), ("승인", "Alt", "R"), ("알림", "Alt", "A"), ("계정 메뉴(설정·점검·로그아웃)", "Alt", ","),
    ("일정: 월간·주간·일간·칸반", "Ctrl", "Alt", "1~4"), ("일정: 이전·다음", "Ctrl", "Alt", "← →"),
    ("일정: 오늘", "Ctrl", "Alt", "0"), ("일정 추가", "Alt", "T"),
    ("노트 목록: 개인·업무", "Alt", "1·2"),
    ("업무 목록: 폴더·종류·고객사·프로젝트", "Ctrl", "Alt", "F·T·C·P"),
    ("개인 목록: 날짜·종류·주제·사람", "Ctrl", "Alt", "D·T·S·U"),
    ("승인 화면: 의견 칸", "Alt", "C"), ("승인 화면: 의견 남기기", "Ctrl", "Enter"), ("승인 화면: 확인했어요", "Ctrl", "Alt", "A"),
    ("노트 편집", "Ctrl", "E"), ("편집 화면: 저장", "Ctrl", "S"),
    ("새로 넣기 창: 넣기", "Ctrl", "Enter"), ("새로 넣기 창: 파일 넣기", "Ctrl", "Alt", "U"),
]

APP_JS = r"""'use strict';
if ('serviceWorker' in navigator) {
  // 알림(웹 푸시)을 위해 서비스 워커 범위를 사이트 전체로. 예전 /notes 범위 등록은 지운다.
  navigator.serviceWorker.getRegistrations().then(rs => rs.forEach(r => {
    if (new URL(r.scope).pathname !== '/') r.unregister(); }));
  navigator.serviceWorker.register('/notes/sw.js', {scope: '/'});
}
// 프로필 사진: 고르면 맞추기 창을 연다. 처음엔 가운데에 꽉 차게 놓고, 끌어서 옮기거나
// 막대·휠·두 손가락으로 확대·축소한다. 적용하면 동그라미 크기(256px)로 잘라, 화질을 단계적으로 낮춰 가며
// 가장 작은 파일(목표 40KB)로 만들어 올린다. 다시 그려서 올리므로 사진 속 위치 정보 등은 빠진다.
(function () {
  const OUT = 256, VIEW = 300, GOAL = 40 * 1024, MAXB = 290 * 1024;
  function blobOf(c, type, q) { return new Promise(r => c.toBlob(b => r(b), type, q)); }
  async function smallest(c) {
    let best = null;
    for (const type of ['image/webp', 'image/jpeg']) {
      for (const q of [0.92, 0.85, 0.78, 0.7, 0.6, 0.5, 0.4]) {
        const b = await blobOf(c, type, q);
        if (!b || b.type !== type) break;  // 이 형식을 못 만드는 브라우저
        if (!best || b.size < best.size) best = b;
        if (b.size <= GOAL) { if (b.size <= best.size || q >= 0.7) best = b; break; }
      }
    }
    return best && best.size <= MAXB ? best : null;
  }
  function open(inp, img) {
    const dlg = document.createElement('dialog');
    dlg.className = 'cropdlg';
    dlg.innerHTML = '<h3>사진 맞추기</h3><div class="cropbox"><canvas></canvas></div>' +
      '<div class="zrow"><span aria-hidden="true">−</span><input type="range" min="1" max="5" step="0.01" value="1" aria-label="확대">' +
      '<span aria-hidden="true">+</span></div><p class="tiny">끌어서 옮기고, 막대나 휠·두 손가락으로 확대·축소해요.</p>' +
      '<p class="tiny cmsg" hidden></p><div class="row"><button type="button" class="gh c-reset">가운데로</button><span class="sp"></span>' +
      '<button type="button" class="gh c-cancel">취소</button><button type="button" class="pri c-ok">적용</button></div>';
    document.body.appendChild(dlg);
    const cv = dlg.querySelector('canvas'), ctx = cv.getContext('2d'), range = dlg.querySelector('input[type=range]');
    const dpr = Math.min(window.devicePixelRatio || 1, 3);
    cv.width = cv.height = VIEW * dpr; cv.style.width = cv.style.height = VIEW + 'px';
    const W = img.naturalWidth, H = img.naturalHeight, base = Math.max(VIEW / W, VIEW / H);
    let z = 1, cx = VIEW / 2, cy = VIEW / 2;
    const R = VIEW / 2 - 8;  // 잘리는 동그라미(정사각형 안쪽)
    function clamp() {
      const s = base * z, hw = W * s / 2, hh = H * s / 2;
      cx = Math.min(Math.max(cx, VIEW - hw), hw); cy = Math.min(Math.max(cy, VIEW - hh), hh);
    }
    function draw() {
      clamp();
      const s = base * z;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, VIEW, VIEW);
      ctx.drawImage(img, cx - W * s / 2, cy - H * s / 2, W * s, H * s);
      ctx.fillStyle = 'rgba(0,0,0,.5)';
      ctx.beginPath(); ctx.rect(0, 0, VIEW, VIEW); ctx.arc(VIEW / 2, VIEW / 2, R, 0, Math.PI * 2, true); ctx.fill();
      ctx.strokeStyle = 'rgba(255,255,255,.9)'; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(VIEW / 2, VIEW / 2, R, 0, Math.PI * 2); ctx.stroke();
    }
    function zoomTo(nz, px = VIEW / 2, py = VIEW / 2) {
      nz = Math.min(5, Math.max(1, nz));
      cx = px - (px - cx) * nz / z; cy = py - (py - cy) * nz / z; z = nz; range.value = z; draw();
    }
    const pts = new Map(); let pinch = 0;
    function local(e) { const r = cv.getBoundingClientRect(), k = VIEW / (r.width || VIEW); return [(e.clientX - r.left) * k, (e.clientY - r.top) * k]; }
    cv.addEventListener('pointerdown', e => { cv.setPointerCapture(e.pointerId); pts.set(e.pointerId, local(e)); });
    cv.addEventListener('pointermove', e => {
      if (!pts.has(e.pointerId)) return;
      const p = local(e), old = pts.get(e.pointerId);
      pts.set(e.pointerId, p);
      if (pts.size === 1) { cx += p[0] - old[0]; cy += p[1] - old[1]; draw(); return; }
      const [a, b] = [...pts.values()], d = Math.hypot(a[0] - b[0], a[1] - b[1]);
      if (pinch) zoomTo(z * d / pinch, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2);
      pinch = d;
    });
    const up = e => { pts.delete(e.pointerId); if (pts.size < 2) pinch = 0; };
    cv.addEventListener('pointerup', up); cv.addEventListener('pointercancel', up);
    cv.addEventListener('wheel', e => { e.preventDefault(); const p = local(e); zoomTo(z * Math.exp(-e.deltaY / 400), p[0], p[1]); }, {passive: false});
    range.addEventListener('input', () => zoomTo(parseFloat(range.value)));
    dlg.querySelector('.c-reset').addEventListener('click', () => { z = 1; cx = cy = VIEW / 2; range.value = 1; draw(); });
    const close = () => { dlg.close(); dlg.remove(); inp.value = ''; };
    dlg.querySelector('.c-cancel').addEventListener('click', close);
    dlg.addEventListener('cancel', e => { e.preventDefault(); close(); });
    dlg.querySelector('.c-ok').addEventListener('click', async () => {
      const s = base * z, k = (VIEW / 2 - R) / s;  // 동그라미에 닿는 정사각형만 잘라 낸다
      const sx = (0 - (cx - W * s / 2)) / s + k, sy = (0 - (cy - H * s / 2)) / s + k, sw = VIEW / s - 2 * k;
      const out = document.createElement('canvas'); out.width = out.height = OUT;
      const o = out.getContext('2d'); o.imageSmoothingQuality = 'high';
      o.fillStyle = '#fff'; o.fillRect(0, 0, OUT, OUT);
      o.drawImage(img, sx, sy, sw, sw, 0, 0, OUT, OUT);
      const b = await smallest(out), msg = dlg.querySelector('.cmsg');
      if (!b) { msg.hidden = false; msg.textContent = '사진을 줄이지 못했어요. 다른 사진으로 해 보세요.'; return; }
      const ext = b.type === 'image/webp' ? 'webp' : 'jpg';
      const dt = new DataTransfer(); dt.items.add(new File([b], 'avatar.' + ext, {type: b.type}));
      inp.files = dt.files;
      dlg.close(); dlg.remove();
      const btn = inp.form.querySelector('button[value=upload]'); if (btn) inp.form.requestSubmit(btn);
    });
    dlg.showModal(); draw();
  }
  // 맞추기 창이 뜨는 브라우저면 '올리기'는 적용 때 자동으로 눌리므로 숨긴다(창이 안 뜨는 브라우저·스크립트 꺼짐에서만 보임).
  const canCrop = typeof DataTransfer !== 'undefined' && !!window.HTMLDialogElement;
  if (canCrop) document.querySelectorAll('form.avform button[value=upload]').forEach(b => { b.style.display = 'none'; });
  document.querySelectorAll('form.avform input[type=file]').forEach(inp => inp.addEventListener('change', () => {
    const f = inp.files && inp.files[0];
    if (!f || !canCrop) return;
    const url = URL.createObjectURL(f), img = new Image();
    img.onload = () => { URL.revokeObjectURL(url); open(inp, img); };
    img.onerror = () => { URL.revokeObjectURL(url); inp.value = ''; alert('그림 파일이 아니에요.'); };
    img.src = url;
  }));
})();
// 프로필 메뉴: 바깥을 누르거나 Esc면 닫는다
document.addEventListener('click', e => {
  document.querySelectorAll('details.umenu[open]').forEach(d => { if (!d.contains(e.target)) d.open = false; });
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') document.querySelectorAll('details.umenu[open]').forEach(d => { d.open = false; });
});
// 왼쪽 목록의 묶는 기준을 모드(개인·업무)마다 기억한다. 휴대폰 첫 화면에서는 누른 기준의 목록만 펼치고, 다시 누르면 접는다.
(function () {
  const rs = document.querySelectorAll('input.tvr');
  if (!rs.length) return;
  const tree = rs[0].closest('.tree'), key = tree.dataset.mode === 'personal' ? 'tree-view-personal' : 'tree-view';
  let saved = null; try { saved = localStorage.getItem(key); } catch (e) {}
  if (saved) { const r = document.getElementById(saved); if (r) r.checked = true; }
  rs.forEach(r => r.addEventListener('change', () => {
    tree.classList.add('open'); try { localStorage.setItem(key, r.id); } catch (e) {} }));
  tree.querySelectorAll('.tswitch label').forEach(l => l.addEventListener('click', () => {
    if (document.getElementById(l.htmlFor).checked) tree.classList.toggle('open'); }));
})();
// 고르기 칸(일정 편집의 프로젝트): 글자를 넣으면 목록을 거르고, 설정에 따라 고객사별로 묶어 보인다.
// 데이터: <script type="application/json" id="..."> {items:[{t:제목, c:[고객사]}], group:true|false}
(function () {
  document.querySelectorAll('input.combo-in[data-combo]').forEach(inp => {
    const src = document.getElementById(inp.dataset.combo); if (!src) return;
    let data; try { data = JSON.parse(src.textContent); } catch (e) { return; }
    const items = data.items || [], group = !!data.group, form = inp.form;
    const cust = form && form.querySelector('input[name=customer]');
    const box = document.createElement('ul'); box.className = 'combo-list'; box.setAttribute('role', 'listbox');
    box.id = inp.dataset.combo + '-list'; inp.setAttribute('aria-controls', box.id); box.hidden = true;
    inp.parentNode.appendChild(box);
    let opts = [], cur = -1;
    const norm = v => (v || '').toLowerCase().replace(/\s+/g, '');
    function match(it, terms) {
      const hay = norm(it.t) + '\n' + norm(it.c.join(' '));
      return terms.every(t => hay.includes(t));
    }
    function li(cls, text) { const el = document.createElement('li'); el.className = cls; el.textContent = text; return el; }
    function render() {
      const terms = (inp.value || '').toLowerCase().split(/\s+/).filter(Boolean).map(norm);
      // 이미 고른 값과 똑같으면 전체를 보여 준다(다른 걸 고르려고 열었을 때)
      const exact = items.some(it => it.t === inp.value);
      const hit = (exact ? items : items.filter(it => match(it, terms)));
      box.innerHTML = ''; opts = []; cur = -1;
      let groups;
      if (group) {
        const m = new Map();
        hit.forEach(it => (it.c.length ? it.c : ['']).forEach(c => { if (!m.has(c)) m.set(c, []); m.get(c).push(it); }));
        const mine = cust ? cust.value.trim() : '';
        groups = [...m.entries()].sort((a, b) =>
          (b[0] === mine) - (a[0] === mine) || (!a[0]) - (!b[0]) || a[0].localeCompare(b[0], 'ko'));
      } else groups = [[null, hit]];
      let n = 0;
      for (const [c, list] of groups) {
        if (n >= 300) break;
        if (c !== null) box.appendChild(li('combo-g', c || '고객사 없음'));
        for (const it of list) {
          if (n++ >= 300) break;
          const el = li('combo-o', ''), nm = document.createElement('span'); nm.textContent = it.t; el.appendChild(nm);
          el.setAttribute('role', 'option'); el.id = box.id + '-' + opts.length;
          if (c === null && it.c.length) { const s = document.createElement('small'); s.textContent = it.c.join(', '); el.appendChild(s); }
          el.addEventListener('mousedown', ev => { ev.preventDefault(); pick(it); });
          box.appendChild(el); opts.push([el, it]);
        }
      }
      if (!opts.length) box.appendChild(li('combo-none', items.length ? '맞는 프로젝트가 없어요. 적은 이름 그대로 저장돼요.' : '프로젝트 노트가 아직 없어요.'));
      open(true);
    }
    function open(on) { box.hidden = !on; inp.setAttribute('aria-expanded', on ? 'true' : 'false'); if (!on) inp.removeAttribute('aria-activedescendant'); }
    function move(d) {
      if (!opts.length) return;
      if (cur >= 0) opts[cur][0].classList.remove('on');
      cur = (cur + d + opts.length) % opts.length;
      const el = opts[cur][0]; el.classList.add('on'); el.scrollIntoView({block: 'nearest'});
      inp.setAttribute('aria-activedescendant', el.id);
    }
    function pick(it) {
      inp.value = it.t; open(false);
      if (cust && !cust.value.trim() && it.c.length === 1) cust.value = it.c[0];
    }
    inp.addEventListener('focus', render);
    inp.addEventListener('click', () => { if (box.hidden) render(); });
    inp.addEventListener('input', render);
    inp.addEventListener('blur', () => open(false));
    inp.addEventListener('keydown', ev => {
      if (ev.ctrlKey || ev.altKey || ev.metaKey) return;
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        ev.preventDefault(); if (box.hidden) render(); move(ev.key === 'ArrowDown' ? 1 : -1);
      } else if (ev.key === 'Enter' && !box.hidden && cur >= 0) {
        ev.preventDefault(); pick(opts[cur][1]);
      } else if (ev.key === 'Escape' && !box.hidden) { ev.preventDefault(); ev.stopPropagation(); open(false); }
    });
  });
})();
// 단축키: data-key="Ctrl+Space" 같은 표시가 붙은 요소를 누르거나 고른다.
// Ctrl·Alt·Ctrl+Alt를 누르고 있으면 지금 화면에 보이는 요소 옆에 그 조합의 단축키를 띄운다.
(function () {
  const ARROW = {ArrowLeft: '←', ArrowRight: '→', ArrowUp: '↑', ArrowDown: '↓'};
  function keyName(e) {
    const c = e.code || '';
    if (c.startsWith('Key')) return c.slice(3);
    if (c.startsWith('Digit')) return c.slice(5);
    if (ARROW[c]) return ARROW[c];
    if (c === 'Space' || c === 'Enter' || c === 'Escape' || c === 'Comma') return c;
    return '';
  }
  function mods(e) { return (e.ctrlKey ? 'Ctrl+' : '') + (e.altKey ? 'Alt+' : ''); }
  function visible(el) {
    if (!el.getClientRects().length) return false;
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) return false;
    return r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth;
  }
  function scope() { return document.querySelector('dialog[open]') || document; }
  function targets() {
    return [...scope().querySelectorAll('[data-key]')].filter(el => !el.disabled && visible(el));
  }
  function run(el) {
    const tag = el.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') {
      el.focus(); if (el.select && el.type !== 'file' && tag !== 'SELECT') el.select(); return;
    }
    const inp = tag === 'LABEL' && el.querySelector('input[type=file]');
    (inp || el).click();
  }
  let hintTimer = null, shown = [];
  function hide() { clearTimeout(hintTimer); shown.forEach(h => h.remove()); shown = []; }
  function hintsOn() { try { return localStorage.getItem('key-hints') !== 'off'; } catch (e) { return true; } }
  function show(prefix) {
    hide();
    if (!hintsOn()) return;
    const boxes = [];
    targets().forEach(el => {
      const k = el.dataset.key;
      if (!k.startsWith(prefix) || k.slice(prefix.length).includes('+')) return;
      const r = el.getBoundingClientRect(), h = document.createElement('span');
      h.className = 'kh'; h.textContent = k.replace(/\+/g, '-').replace('Comma', ',');
      h.style.left = '0px'; h.style.top = '0px'; (document.querySelector('dialog[open]') || document.body).appendChild(h);
      const w = h.offsetWidth, ht = h.offsetHeight;
      // 위 → 아래 → 더 위·아래 순서로, 이미 띄운 표시와 겹치지 않는 자리를 찾는다
      const xs = [r.left, r.left + r.width / 2 - w / 2], ys = [r.top - ht + 3, r.bottom - 3, r.top - 2 * ht + 2, r.bottom + ht - 2];
      let pos = null;
      for (const y of ys) { for (const x0 of xs) {
        const x = Math.min(Math.max(4, x0), innerWidth - w - 4), yy = Math.min(Math.max(4, y), innerHeight - ht - 4);
        if (!boxes.some(b => x < b[2] && x + w > b[0] && yy < b[3] && yy + ht > b[1])) { pos = [x, yy]; break; } }
        if (pos) break; }
      if (!pos) pos = [Math.min(Math.max(4, r.left), innerWidth - w - 4), Math.max(4, r.top - ht - 2)];
      boxes.push([pos[0], pos[1], pos[0] + w, pos[1] + ht]);
      h.style.left = pos[0] + 'px'; h.style.top = pos[1] + 'px'; shown.push(h);
    });
  }
  document.addEventListener('keydown', e => {
    if (e.key === 'Control' || e.key === 'Alt') {
      const m = mods(e);
      clearTimeout(hintTimer);
      if (m) hintTimer = setTimeout(() => show(m), 300);
      return;
    }
    hide();
    if (e.repeat || e.isComposing && !(e.ctrlKey || e.altKey)) return;
    const k = keyName(e), m = mods(e);
    if (!k || !m) return;
    const combo = m + k, el = targets().find(x => x.dataset.key === combo);
    if (!el) return;
    e.preventDefault(); e.stopPropagation();
    run(el);
  }, true);
  document.addEventListener('keyup', e => {
    if (e.key === 'Control' || e.key === 'Alt') {
      if (shown.length && e.key === 'Alt') e.preventDefault();  // 알트만 눌렀다 뗄 때 브라우저 메뉴로 가지 않게
      const m = mods(e);
      if (m) { hide(); hintTimer = setTimeout(() => show(m), 300); } else hide();
    }
  }, true);
  window.addEventListener('blur', hide);
  const opt = document.getElementById('opt-khint');  // 설정 화면의 켜기·끄기
  if (opt) { opt.checked = hintsOn();
    opt.addEventListener('change', () => { try { localStorage.setItem('key-hints', opt.checked ? 'on' : 'off'); } catch (e) {} }); }
  window.addEventListener('scroll', hide, true);
})();
// 새로 넣기: 메모 칸에 붙여넣기·끌어놓기·+ 버튼으로 파일 넣기(작은 목록으로 보여 줌)
function initCollect(form) {
  if (form.dataset.ready) return; form.dataset.ready = '1';
  const ta = form.querySelector('textarea'), pick = form.querySelector('.fpick'),
    list = form.querySelector('.chips'), box = form.querySelector('.cbox'), err = form.querySelector('.cerr');
  const MAX = 10, MAXB = 5 * 1048576, MAXD = 30 * 1048576, MAXA = 100 * 1048576;  // 문서는 30MB, 녹음은 100MB까지
  const isAudio = n => /\.(m4a|mp3|wav|aac|amr|3ga|ogg|oga|opus|flac)$/i.test(n);
  const isDoc = n => /\.(pdf|hwpx?|docx?|xls[xm]?|pptx)$/i.test(n);
  let files = [];
  const shared = new Map();  // 공유하기로 받은 파일 -> 기기에 잠시 둔 자리
  function dropShared(f) { const k = shared.get(f); if (k) { shared.delete(f); caches.open('shared-v1').then(c => c.delete(k)); } }
  function say(m) { if (err) { err.textContent = m || ''; err.hidden = !m; } }
  function sync() {
    try { const dt = new DataTransfer(); files.forEach(f => dt.items.add(f)); pick.files = dt.files; } catch (e) {}
    list.textContent = '';
    files.forEach((f, i) => {
      const li = document.createElement('li');
      if (f.type.startsWith('image/')) { const im = document.createElement('img'); im.alt = ''; im.src = URL.createObjectURL(f); li.appendChild(im); }
      else { const fi = document.createElement('span'); fi.className = 'fi'; fi.textContent = (f.name.split('.').pop() || '').slice(0, 4); li.appendChild(fi); }
      const nm = document.createElement('span'); nm.className = 'nm'; nm.textContent = f.name; li.appendChild(nm);
      const sz = document.createElement('span'); sz.className = 'sz';
      sz.textContent = f.size < 1024 * 1024 ? Math.max(1, Math.round(f.size / 1024)) + 'KB' : (f.size / 1048576).toFixed(1) + 'MB';
      li.appendChild(sz);
      const x = document.createElement('button'); x.type = 'button'; x.textContent = '×'; x.setAttribute('aria-label', f.name + ' 빼기');
      x.addEventListener('click', () => { dropShared(f); files.splice(i, 1); sync(); }); li.appendChild(x);
      list.appendChild(li);
    });
  }
  function add(fs, keep) {
    if (form.dataset.full) { say('저장 공간이 가득 차서 파일은 넣을 수 없어요.'); return; }
    if (!keep) say('');  // 공유한 파일은 하나씩 담으므로 앞 파일의 오류를 지우지 않는다
    for (let f of fs) {
      if (files.length >= MAX) { say('파일은 ' + MAX + '개까지 넣을 수 있어요.'); break; }
      const cap = isAudio(f.name) ? MAXA : isDoc(f.name) ? MAXD : MAXB;
      if (f.size > cap) { say(f.name + ': ' + cap / 1048576 + 'MB를 넘어요.'); dropShared(f); continue; }
      if (!f.name || /^image\.(png|jpe?g|gif|webp)$/i.test(f.name)) {
        const d = new Date(), p = n => String(n).padStart(2, '0');
        const ext = (f.type.split('/')[1] || 'png').replace('jpeg', 'jpg');
        const key = shared.get(f); shared.delete(f);
        f = new File([f], '붙여넣은 그림 ' + p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds()) + '-' + (files.length + 1) + '.' + ext, {type: f.type});
        if (key) shared.set(f, key);
      }
      files.push(f);
    }
    sync();
  }
  form.reset_files = () => { files = []; sync(); };
  const held = form.querySelector('.held');  // 서버가 직접 받아 둔 공유 파일
  if (held) held.addEventListener('click', async e => {
    const b = e.target.closest('button'); if (!b) return;
    const li = b.closest('li'), d = new FormData(); d.append('csrf', form.csrf.value); d.append('id', li.querySelector('input').value);
    b.disabled = true;
    try { const r = await fetch('/collect/share/drop', {method: 'POST', body: d, credentials: 'same-origin'}); if (!r.ok) throw 0; li.remove(); }
    catch (x) { b.disabled = false; say('빼지 못했어요. 잠시 뒤 다시 해 주세요.'); }
  });
  form.file_count = () => files.length + (held ? held.children.length : 0);
  form.add_shared = (f, key) => { shared.set(f, key); add([f], true); };
  form.say = say;
  pick.addEventListener('change', () => add([...pick.files]));
  box.addEventListener('paste', e => {
    const fs = [...((e.clipboardData && e.clipboardData.files) || [])];
    if (!fs.length) return;
    const txt = e.clipboardData.getData('text/plain');
    if (txt && !fs.some(f => txt.includes(f.name))) return;  // 글과 그림이 같이 오면 글을 넣는다
    e.preventDefault(); add(fs);
  });
  box.addEventListener('dragover', e => {
    if (e.dataTransfer && [...e.dataTransfer.types].includes('Files')) { e.preventDefault(); box.classList.add('over'); }
  });
  box.addEventListener('dragleave', e => { if (!box.contains(e.relatedTarget)) box.classList.remove('over'); });
  box.addEventListener('drop', e => {
    box.classList.remove('over');
    if (e.dataTransfer && e.dataTransfer.files.length) { e.preventDefault(); add([...e.dataTransfer.files]); }
  });
  ta.addEventListener('input', () => say(''));
}
document.querySelectorAll('form.cform').forEach(initCollect);
// 휴대폰 공유하기로 받은 것(서비스 워커가 기기에 잠시 둠)을 새로 넣기 칸에 담는다. 녹음과 스크립트를 따로 공유해도 모인다.
// 넣기가 끝나면 지우고, 1시간이 지난 것도 버린다.
(async function () {
  const form = document.querySelector('form.cform');
  if (location.pathname !== '/collect' || !('caches' in window)) return;
  const done = document.querySelector('.okbox');
  if (!form && !done) return;  // 로그인 화면이면 로그인할 때까지 그대로 둔다
  try {
    if (done) { await caches.delete('shared-v1'); return; }
    if (!(await caches.has('shared-v1'))) return;
    const c = await caches.open('shared-v1');
    for (const k of await c.keys()) {
      const r = await c.match(k), at = Number(r.headers.get('X-At'));
      if (!(Date.now() - at < 3600e3)) { await c.delete(k); continue; }
      const name = decodeURIComponent(r.headers.get('X-Name') || ''), b = await r.blob();
      if (name) form.add_shared(new File([b], name, {type: r.headers.get('Content-Type') || ''}), k);
      else { const t = await b.text(); if (!form.memo.value.includes(t)) form.memo.value = (form.memo.value + '\n' + t).trim(); await c.delete(k); }
    }
  } catch (e) { if (form) form.say('공유한 파일을 꺼내지 못했어요. 아래 버튼으로 파일을 골라 넣어 주세요.'); }
})();
if (document.querySelector('form.cform')) {  // 칸 밖에 떨어뜨려도 파일이 열리지 않게
  window.addEventListener('dragover', e => e.preventDefault());
  window.addEventListener('drop', e => { e.preventDefault(); const f = document.querySelector('form.cform');
    if (f && e.dataTransfer && e.dataTransfer.files.length) f.querySelector('.cbox').dispatchEvent(new DragEvent('drop', {dataTransfer: e.dataTransfer})); });
}
// 새로 넣기 팝업: 어느 화면에서나 Ctrl+Space나 '새로 넣기' 버튼으로 연다. 닫아도 적던 내용은 남는다.
(function () {
  const onPage = location.pathname === '/collect';
  let dlg = null, timer = null;
  function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; }
  async function load() {
    let r;
    try { r = await fetch('/collect/form', {credentials: 'same-origin'}); } catch (e) { return false; }
    if (!r.ok) return false;
    const body = dlg.querySelector('.mb');
    body.innerHTML = await r.text();
    const wait = el('div', 'mwait'); wait.hidden = true;
    wait.innerHTML = '<span class="spin" aria-hidden="true"></span><b>올리는 중이에요</b><p>다 올라가면 바로 끝나요. 가리기와 받아쓰기는 뒤에서 이어져요.</p><p class="ws"></p>';
    body.appendChild(wait);
    const form = body.querySelector('form.cform');
    initCollect(form);
    form.addEventListener('submit', ev => { ev.preventDefault(); send(form, wait); });
    return true;
  }
  async function send(form, wait) {
    const err = form.querySelector('.cerr');
    if (!form.memo.value.trim() && !form.file_count()) { err.textContent = '메모나 파일을 넣어 주세요.'; err.hidden = false; form.memo.focus(); return; }
    if (form.dataset.sent) return;
    form.dataset.sent = '1'; wait.hidden = false;
    const t0 = Date.now(), ws = wait.querySelector('.ws');
    timer = setInterval(() => { const s = Math.floor((Date.now() - t0) / 1000);
      ws.textContent = s + '초 지남' + (s >= 60 ? ' · 아직 처리 중이에요. 창을 닫지 말아 주세요' : ''); }, 1000);
    let data = null, status = 0;
    try {
      const r = await fetch('/collect', {method: 'POST', body: new FormData(form), credentials: 'same-origin',
        headers: {Accept: 'application/json'}});
      status = r.status; data = await r.json();
    } catch (e) { data = null; }
    clearInterval(timer); wait.hidden = true; delete form.dataset.sent;
    if (!data) { err.textContent = status ? '넣지 못했어요(' + status + '). 잠시 뒤 다시 해 주세요.' : '서버에 닿지 못했어요. 연결을 확인해 주세요.'; err.hidden = false; return; }
    if (!data.ok) { const t = el('div'); t.innerHTML = data.html; err.textContent = t.textContent; err.hidden = false; return; }
    const done = el('div', 'mdone'); done.innerHTML = data.html;
    const row = el('div', 'row'), more = el('button', '', '하나 더 넣기'), close = el('button', 'pri', '닫기');
    more.type = close.type = 'button'; more.dataset.key = 'Ctrl+Enter';
    more.addEventListener('click', async () => { if (await load()) dlg.querySelector('textarea').focus(); });
    close.addEventListener('click', () => dlg.close());
    row.append(more, close); done.appendChild(row);
    const body = dlg.querySelector('.mb'); body.textContent = ''; body.appendChild(done); close.focus();
  }
  async function open() {
    if (onPage) { const m = document.getElementById('memo'); if (m) m.focus(); return; }
    if (!dlg) {
      dlg = el('dialog', 'cmodal'); dlg.setAttribute('aria-label', '새로 넣기');
      dlg.innerHTML = '<div class="mh"><h2>새로 넣기</h2><a href="/collect">전체 화면으로</a>' +
        '<button type="button" class="x" aria-label="닫기">×</button></div><div class="mb"></div>';
      dlg.querySelector('.x').addEventListener('click', () => dlg.close());
      dlg.addEventListener('click', e => { if (e.target === dlg) dlg.close();  // 바깥(배경) 누르면 닫기
        // 알림 화면에서 '대기열 확인'처럼 지금 화면 안으로 가는 링크는 화면이 바뀌지 않으므로 창을 닫아야 보인다
        const a = e.target.closest('a[href]');
        if (a && a.hash && a.pathname === location.pathname) dlg.close(); });
      document.body.appendChild(dlg);
    }
    if (!dlg.querySelector('form.cform') && !(await load())) { location.href = '/collect'; return; }
    dlg.showModal();
    const t = dlg.querySelector('textarea'); if (t) t.focus();
  }
  document.querySelectorAll('a.newbtn, a.newm').forEach(a => a.addEventListener('click', e => {
    if (e.button || e.ctrlKey || e.metaKey || e.shiftKey) return;
    e.preventDefault(); open();
  }));
})();
// 휴대폰 아래 메뉴: 누른 순간 표시한다. 설치한 앱에는 주소창이 없어 다음 화면이 늦으면 안 눌린 것처럼 보인다
(function () {
  const tabs = [...document.querySelectorAll('.tabs a')], clear = () => tabs.forEach(a => a.classList.remove('going'));
  tabs.forEach(a => a.addEventListener('click', e => {
    if (e.button || e.ctrlKey || e.metaKey || e.shiftKey) return;
    clear(); a.classList.add('going');
  }));
  window.addEventListener('pageshow', clear);  // 뒤로 가기로 돌아왔을 때 남지 않게
})();
// 설정 '자동 정리': 지시문 복사(누른 버튼 옆 글상자의 내용)
document.querySelectorAll('[data-cpfrom]').forEach(b => b.addEventListener('click', async () => {
  const t = document.getElementById(b.dataset.cpfrom), was = b.textContent;
  let ok = false;
  try { await navigator.clipboard.writeText(t.value); ok = true; } catch (e) { t.select(); try { ok = document.execCommand('copy'); } catch (x) { /* 직접 복사 */ } }
  b.textContent = ok ? '복사했어요' : '글을 길게 눌러 복사해 주세요'; setTimeout(() => { b.textContent = was; }, 2000);
}));
// 볼트 점검: 버튼에 담긴 글(AI에 줄 말) 복사
document.querySelectorAll('button[data-copy]').forEach(b => b.addEventListener('click', async () => {
  const was = b.textContent; let ok = false;
  try { await navigator.clipboard.writeText(b.dataset.copy); ok = true; } catch (e) {
    const t = document.createElement('textarea'); t.value = b.dataset.copy; t.style.position = 'fixed'; t.style.opacity = '0';
    document.body.appendChild(t); t.select(); try { ok = document.execCommand('copy'); } catch (x) { /* 실패로 알림 */ } t.remove(); }
  b.textContent = ok ? '복사했어요' : '복사하지 못했어요'; b.disabled = true;
  setTimeout(() => { b.textContent = was; b.disabled = false; }, 1800);
}));
// 코드 블록: 복사 버튼, 언어 고르기(고른 언어로 서버가 색을 다시 입힘, 이 기기에 기억)
(function () {
  const blocks = [...document.querySelectorAll('.cb')].filter(b => b.querySelector('.cbc'));  // 할 일 체크박스 등 다른 .cb 제외
  if (!blocks.length) return;
  const LANGS = __LANGS__;
  function legacy(text) {  // http 접속이나 권한 거절 때
    const t = document.createElement('textarea'); t.value = text; t.setAttribute('readonly', '');
    t.style.position = 'fixed'; t.style.opacity = '0'; document.body.appendChild(t); t.select();
    let ok = false; try { ok = document.execCommand('copy'); } finally { t.remove(); }
    return ok ? Promise.resolve() : Promise.reject(new Error('copy'));
  }
  function copy(text) {
    if (navigator.clipboard && window.isSecureContext)
      return navigator.clipboard.writeText(text).catch(() => legacy(text));
    return legacy(text);
  }
  function flash(btn, msg, cls) {
    btn.textContent = msg; if (cls) btn.classList.add(cls);
    setTimeout(() => { btn.textContent = '복사'; btn.classList.remove('ok'); }, 1500);
  }
  async function paint(code, lang) {
    try {
      const r = await fetch('/notes/hl', {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({code: code.textContent, lang: lang})});
      if (r.ok) { code.innerHTML = await r.text(); code.dataset.lang = lang; }
    } catch (e) {}
  }
  blocks.forEach((b, i) => {
    const code = b.querySelector('code'), btn = b.querySelector('.cbc'), name = b.querySelector('.cbn');
    const key = 'cb:' + location.pathname + location.search + ':' + i;
    btn.addEventListener('click', () => copy(code.textContent).then(
      () => flash(btn, '복사됨', 'ok'), () => flash(btn, '복사 실패')));
    const sel = document.createElement('select'); sel.className = 'cbl'; sel.setAttribute('aria-label', '코드 언어');
    const cur = code.dataset.lang || 'text';
    const opts = LANGS.some(l => l[0] === cur) ? LANGS : [[cur, name.textContent]].concat(LANGS);
    opts.forEach(l => { const o = document.createElement('option'); o.value = l[0]; o.textContent = l[1];
      if (l[0] === cur) o.selected = true; sel.appendChild(o); });
    name.replaceWith(sel);
    sel.addEventListener('change', () => { paint(code, sel.value);
      try { localStorage.setItem(key, sel.value); } catch (e) {} });
    let saved = null; try { saved = localStorage.getItem(key); } catch (e) {}
    if (saved && saved !== cur && opts.some(l => l[0] === saved)) { sel.value = saved; paint(code, saved); }
  });
})();
""".replace("__LANGS__", json.dumps([list(x) for x in CODE_LANGS], ensure_ascii=False))

# 설정 > 업무 구분: 줄 늘리기, 새 줄은 이름을 쓰는 대로 추천 색, 🎲로 다음 후보.
# 추천은 지금 테마(밝음/어두움) 배경에서 잘 보이고, 화면의 다른 줄(저장 안 한 줄 포함) 색과 겹치지 않는 것만 고른다.
# 색을 직접 고른 줄(🎲 포함)은 이름을 바꿔도 다시 건드리지 않는다.
CATS_JS = r"""
(function () {
  const form = document.querySelector('form[data-cats]');
  if (!form || !window.suggestColors) return;
  const box = form.querySelector('.crows'), add = form.querySelector('.cadd'), MAX = 30;
  const theme = () => matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  const rows = () => Array.from(box.querySelectorAll('.crow'));
  const live = r => { const d = r.querySelector('input[name=del]'); return !(d && d.checked); };
  const others = r => rows().filter(x => x !== r && live(x)).map(x => x.querySelector('input[type=color]').value);
  const nameOf = r => r.querySelector('input[name=name]').value;
  const cands = r => window.suggestColors(nameOf(r), others(r), theme(), 8);
  function autoPaint(r) { if (r.dataset.auto === '1' && nameOf(r).trim()) r.querySelector('input[type=color]').value = cands(r)[0]; }
  function wire(r) {
    const color = r.querySelector('input[type=color]'), dice = r.querySelector('.cdice');
    r.querySelector('input[name=name]').addEventListener('input', () => autoPaint(r));
    color.addEventListener('input', () => { r.dataset.auto = '0'; });
    if (dice) { dice.hidden = false;
      dice.addEventListener('click', () => {
        // 누를 때마다 지금 조건(테마·다른 줄 색)으로 후보를 다시 뽑아, 지금 색 다음 후보로 넘어간다.
        const c = cands(r), i = c.indexOf(color.value.toLowerCase());
        color.value = c[(i + 1) % c.length]; r.dataset.auto = '0'; }); }
  }
  rows().forEach(wire);
  const blank = rows().find(r => r.dataset.auto === '1');
  if (!blank) return;
  const tpl = blank.cloneNode(true);
  const fit = () => { add.hidden = rows().length >= MAX; };
  add.addEventListener('click', () => {
    const r = tpl.cloneNode(true); r.querySelector('input[name=name]').value = '';
    box.appendChild(r); wire(r); fit(); r.querySelector('input[name=name]').focus(); });
  fit();
})();
"""
# 노트 검색창: 글자를 치면 맞는 노트를 5개까지 미리 보여 주고, 맨 아래 '더보기'로 검색 결과 화면에 간다.
FIND_JS = r"""
(function () {
  document.querySelectorAll('form.search, form.msearch').forEach((form, no) => {
    const inp = form.querySelector('input[name=q]'); if (!inp) return;
    const box = document.createElement('div'); box.className = 'qs'; box.id = 'qs-' + no; box.hidden = true;
    box.setAttribute('role', 'listbox'); box.setAttribute('aria-label', '검색 미리보기'); form.appendChild(box);
    inp.autocomplete = 'off'; inp.setAttribute('role', 'combobox'); inp.setAttribute('aria-autocomplete', 'list');
    inp.setAttribute('aria-controls', box.id); inp.setAttribute('aria-expanded', 'false');
    let timer = 0, ctl = null, shown = '', opts = [], cur = -1;
    // 한글을 치는 중간의 낱자(백ㅇ)는 빼고 찾는다
    const query = () => inp.value.trim().replace(/[ㄱ-ㅎㅏ-ㅣ]+$/, '').trim();
    function open(on) {
      box.hidden = !on; inp.setAttribute('aria-expanded', on ? 'true' : 'false');
      if (!on) select(-1);
    }
    function stop() { clearTimeout(timer); if (ctl) ctl.abort(); ctl = null; }
    function select(i) {
      if (opts[cur]) { opts[cur].classList.remove('on'); opts[cur].setAttribute('aria-selected', 'false'); }
      cur = i;
      if (opts[cur]) { opts[cur].classList.add('on'); opts[cur].setAttribute('aria-selected', 'true');
        inp.setAttribute('aria-activedescendant', opts[cur].id); }
      else inp.removeAttribute('aria-activedescendant');
    }
    function el(tag, cls, text) { const x = document.createElement(tag); x.className = cls; if (text) x.textContent = text; return x; }
    function marked(cls, text, words) {
      const x = el('div', cls), low = text.toLowerCase(); let i = 0;
      while (i < text.length) {
        let at = -1, len = 0;
        for (const w of words) { const p = low.indexOf(w, i); if (p >= 0 && (at < 0 || p < at || (p === at && w.length > len))) { at = p; len = w.length; } }
        if (at < 0) break;
        x.append(text.slice(i, at)); x.appendChild(el('mark', '', text.slice(at, at + len))); i = at + len;
      }
      x.append(text.slice(i)); return x;
    }
    function link(cls, href) {
      const a = el('a', cls); a.href = href; a.id = box.id + '-' + opts.length; a.tabIndex = -1;
      a.setAttribute('role', 'option'); a.setAttribute('aria-selected', 'false'); opts.push(a); box.appendChild(a); return a;
    }
    function render(q, d) {
      select(-1); box.textContent = ''; opts = []; shown = q;
      if (d.partial && !(d.items[0] || {}).meaning) box.appendChild(el('div', 'no', '일부만 맞는 노트예요'));
      let near = false;
      d.items.forEach(it => {
        if (it.meaning && !near) { near = true; box.appendChild(el('div', 'no', '뜻이 비슷한 노트')); }
        const words = it.meaning ? [] : d.words;
        const a = link('', it.url), r = el('div', 'r');
        r.append(marked('t', it.title, words), el('span', 'k', it.kind)); a.appendChild(r);
        if (it.line) a.appendChild(marked('s', it.line, words));
      });
      if (!d.items.length) box.appendChild(el('div', 'no', '맞는 노트가 없어요'));
      const more = link('all', '/notes?q=' + encodeURIComponent(q));
      more.append(el('span', '', d.total ? '검색 결과 더보기 (' + (d.total > 50 ? '50건 이상' : d.total + '건') + ')' : '검색 결과 창 열기'),
        el('small', '', 'Enter'));
      open(true);
    }
    async function find(q) {
      const c = ctl = new AbortController();
      try {
        const r = await fetch('/notes/find?q=' + encodeURIComponent(q), {signal: c.signal, headers: {Accept: 'application/json'}});
        if (!r.ok) throw new Error(r.status);
        const d = await r.json();
        if (c !== ctl || document.activeElement !== inp) return;
        // '백업'을 치는 도중의 '백어'처럼 잠깐 안 맞는 때에 목록이 깜빡이지 않게, 없다는 말은 조금 늦게 한다
        if (d.items.length) render(q, d); else timer = setTimeout(() => render(q, d), 400);
      } catch (e) { if (c === ctl) open(false); }
    }
    inp.addEventListener('input', () => {
      const q = query();
      if (q && q === shown && !box.hidden) { stop(); return; }
      stop();
      if (!q) { shown = ''; open(false); return; }
      timer = setTimeout(() => find(q), 150);
    });
    const again = () => { if (box.hidden && shown && shown === query()) open(true); };
    inp.addEventListener('focus', again); inp.addEventListener('click', again);
    inp.addEventListener('blur', () => { stop(); open(false); });
    box.addEventListener('mousedown', e => e.preventDefault());  // 누르는 동안 입력칸이 초점을 잃어 목록이 닫히지 않게
    form.addEventListener('submit', () => { stop(); open(false); });
    inp.addEventListener('keydown', e => {
      if (e.isComposing || e.ctrlKey || e.altKey || e.metaKey || e.shiftKey || box.hidden) return;
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        const n = opts.length + 1;  // 한 칸은 '고르지 않음'(입력칸)
        select((cur + 1 + (e.key === 'ArrowDown' ? 1 : -1) + n) % n - 1);
      } else if (e.key === 'Enter' && opts[cur]) { e.preventDefault(); opts[cur].click(); }
      else if (e.key === 'Escape') { e.preventDefault(); stop(); open(false); }
    });
  });
})();
"""
APP_JS += SUGGEST_JS + CATS_JS + FIND_JS
APP_JS += AREAS_JS + settings_page.JS
# 노트 화면의 '공유'·'내보내기'와 설정의 '링크 복사'. 복사는 받아 오는 동안에도 클릭 권한이 유지되게 ClipboardItem(약속)을 먼저 쓴다.
SHARE_JS = r"""
(function () {
  function copyFrom(promise) {
    if (navigator.clipboard && window.ClipboardItem) {
      const item = new ClipboardItem({'text/plain': promise.then(t => new Blob([t], {type: 'text/plain'}))});
      return navigator.clipboard.write([item]).catch(() => promise.then(t => navigator.clipboard.writeText(t)));
    }
    return promise.then(t => {
      if (navigator.clipboard) return navigator.clipboard.writeText(t);
      const ta = document.createElement('textarea'); ta.value = t; document.body.appendChild(ta); ta.select();
      const ok = document.execCommand('copy'); ta.remove(); if (!ok) throw new Error('copy');
    });
  }
  document.querySelectorAll('.ex-copy').forEach(b => b.addEventListener('click', () => {
    const msg = b.parentNode.querySelector('.msg');
    const text = fetch(b.dataset.src, {credentials: 'same-origin'}).then(r => { if (!r.ok) throw new Error(); return r.text(); });
    copyFrom(text).then(() => { msg.textContent = '내용을 복사했어요.'; }, () => { msg.textContent = '복사하지 못했어요.'; });
  }));
  document.querySelectorAll('[data-shcopy]').forEach(b => { const name = b.textContent; b.addEventListener('click', () => {
    copyFrom(Promise.resolve(b.dataset.shcopy)).then(() => { b.textContent = '복사했어요'; }, () => { b.textContent = '복사 실패'; });
    setTimeout(() => { b.textContent = name; }, 2000);
  }); });
  document.querySelectorAll('[data-shsend]').forEach(b => {  // 앱 고르는 창이 있는 기기에서만 보인다
    if (!navigator.share) return;
    b.hidden = false;
    b.addEventListener('click', () => navigator.share({title: b.dataset.title || '', url: b.dataset.shsend}).catch(() => {}));
  });
  const phone = !!navigator.share && matchMedia('(pointer:coarse)').matches;  // 휴대폰·태블릿은 앱 고르는 창, PC는 복사
  document.querySelectorAll('details.shx').forEach(box => {
    const $ = s => box.querySelector(s), d = box.dataset;
    const chips = $('.ch'), name = $('.n'), days = $('.days'), pwon = $('.pwon'), pw = $('.pw'), go = $('.go'), list = $('.w');
    const goText = phone ? '보내기' : '링크 만들고 복사';
    let links = [], people = [], code = '';
    const say = t => { $('.msg').textContent = t; };
    const clean = s => s.trim().replace(/\s+/g, ' ');
    const same = (a, b) => a.toLowerCase() === b.toLowerCase();
    const mine = () => links.find(l => same(l.to, clean(name.value)));
    const make = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls;
      if (tag === 'button') e.type = 'button'; e.textContent = text || ''; return e; };
    function newCode() {
      const abc = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789', r = crypto.getRandomValues(new Uint8Array(8));  // 32글자라 치우침이 없다
      const s = Array.from(r, x => abc[x % 32]).join('');
      return s.slice(0, 4) + '-' + s.slice(4);
    }
    function showPw() { pw.hidden = !pwon.checked; pw.querySelector('b').textContent = pwon.checked ? code : ''; }
    function sync() {  // 이미 보낸 사람이면 그 링크의 비밀번호를 그대로 둔다
      const l = mine();
      code = l && l.password || newCode();
      pwon.checked = !!(l && l.password);
      chips.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(same(b.textContent, clean(name.value)))));
      showPw();
    }
    function draw(j) {
      links = j.links; people = j.people;
      $('summary').textContent = links.length ? '공유 중 ' + links.length : '공유';
      chips.textContent = '';
      people.forEach(p => { const b = make('button', '', p);
        b.addEventListener('click', () => { name.value = same(clean(name.value), p) ? '' : p; sync(); }); chips.append(b); });
      list.textContent = ''; list.hidden = !links.length;
      if (links.length) list.append(make('p', 'l', '공유 중 ' + links.length + '명'));
      links.forEach(l => {
        const row = make('div', 'p'), who = make('div', '', l.to || '이름 없음');
        who.append(make('small', '', l.until + (l.password ? ' · 비밀번호 있음' : '')));
        const again = make('button', 'lk', phone ? '다시 보내기' : '링크 복사'), off = make('button', 'lk x', '끄기');
        again.addEventListener('click', () => give(l));
        off.addEventListener('click', () => {
          if (!confirm((l.to || '이름 없음') + ' 링크를 끌까요? 이 주소로는 더 이상 열리지 않아요.')) return;
          call({on: false, token: l.token}).then(j => { draw(j); sync(); say('링크를 껐어요.'); }, e => say(e.message));
        });
        row.append(who, again, off); list.append(row);
      });
    }
    const read = r => r.json().then(j => { if (!r.ok) throw new Error(j.error || '실패했어요.'); return j; });
    const call = b => fetch('/notes/share', {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-CSRF': d.csrf}, body: JSON.stringify({path: d.path, ...b})}).then(read);
    const tail = l => l.password ? ' 비밀번호는 따로 알려 주세요.' : '';
    function give(l) {
      if (!phone) return copyFrom(Promise.resolve(l.url)).then(() => say('링크를 복사했어요.' + tail(l)), () => say('복사하지 못했어요.'));
      // 비밀번호를 건 링크는 제목도 숨긴다
      return navigator.share(l.password ? {url: l.url} : {title: d.title, url: l.url}).then(() => say('보냈어요.' + tail(l)), e =>
        say(e.name === 'AbortError' ? '링크는 켜 두었어요. 안 쓰면 꺼 주세요.' : '링크를 만들었어요. 아래 다시 보내기를 눌러 주세요.'));
    }
    go.textContent = goText;
    name.addEventListener('input', sync);
    pwon.addEventListener('change', showPw);
    $('.pwcp').addEventListener('click', () => copyFrom(Promise.resolve(code)).then(() => say('비밀번호를 복사했어요.'), () => say('복사하지 못했어요.')));
    box.addEventListener('toggle', () => {
      if (!box.open) return;
      go.disabled = true; say('');
      fetch('/notes/share?' + d.q, {credentials: 'same-origin'}).then(read)
        .then(j => { draw(j); sync(); go.disabled = false; }, e => say(e instanceof TypeError || e instanceof SyntaxError ? '연결이 안 돼요. 잠시 뒤 다시 열어 주세요.' : e.message));
    });
    go.addEventListener('click', () => {
      if (d.sens && !pwon.checked && !confirm('이 노트에 ' + d.sens + '이 들어 있어요. 링크를 아는 사람은 누구나 볼 수 있어요. 그래도 보낼까요?')) return;
      go.disabled = true;
      const to = clean(name.value), req = call({on: true, to, days: Number(days.value), password: pwon.checked ? code : ''});
      const done = req.then(j => { draw(j); sync(); return links.find(l => l.url === j.url); });
      const sent = phone ? done.then(give)
        : copyFrom(done.then(l => l.url)).then(() => done.then(l => say('링크를 복사했어요.' + tail(l))),
          () => done.then(() => say('링크를 만들었어요. 아래 링크 복사를 눌러 주세요.')));
      sent.catch(e => say(e.message)).then(() => { go.disabled = false; });
    });
  });
})();
"""
APP_JS += SHARE_JS + missing_view.JS
# '모두 고르기': data-checkall="이름" 체크박스가 같은 이름의 체크박스를 모두 켜고 끈다(휴지통)
APP_JS += r"""
document.addEventListener('change', ev => {
  const all = ev.target.closest && ev.target.closest('input[data-checkall]');
  if (all) { document.querySelectorAll('input[type=checkbox][name="' + all.dataset.checkall + '"]')
    .forEach(c => { c.checked = all.checked; }); }
});
"""

# 네트워크 우선. 실패(오프라인)할 때만 기기 사본을 보여 준다. 로그인 화면으로 돌려보내진 응답은 저장하지 않는다.
SW_JS = """'use strict';
const CACHE = 'notes-v2';
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (url.origin !== location.origin) return;
  if (e.request.method === 'POST' && url.pathname === '/collect/share') {
    // 삼성 인터넷은 서비스 워커에서 공유 파일을 읽으면 실패한다(구분선 앞에 0바이트가 끼어 있음). 건드리지 않고 서버가 바로 받게 둔다
    if (!/SamsungBrowser/.test(navigator.userAgent)) e.respondWith(keepShared(e.request));
    return;
  }
  if (e.request.method !== 'GET' || !url.pathname.startsWith('/notes')) return;
  e.respondWith(fetch(e.request).then(r => {
    if (r.ok && !r.redirected && r.headers.get('X-Note-Page') === '1') {
      const copy = r.clone();
      caches.open(CACHE).then(c => c.put(e.request, copy));
    }
    return r;
  }).catch(() => caches.match(e.request).then(r => r || new Response(
    '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">' +
    '<p style="font:16px system-ui;padding:16px">오프라인입니다. 이 노트는 기기에 사본이 없습니다.</p>',
    {headers: {'Content-Type': 'text/html; charset=utf-8'}}))));
});
// 휴대폰 공유하기: 받은 파일·글을 서버로 바로 보내지 않고 기기에 잠시 두었다가 새로 넣기 칸에 담는다.
// 다른 사이트가 이 주소로 보내도 사람이 '넣기'를 눌러야 들어간다. 긴 글은 스크립트로 보고 파일로 담는다.
// 이름에 확장자가 없으면 녹음인지 글인지 알 수 없어(크기 한도·받아쓰기) 형식을 보고 붙인다
function sharedName(f) {
  const name = f.name || '공유한 파일', t = (f.type || '').split(';')[0].toLowerCase();
  if (/\\.[a-z0-9]{2,5}$/i.test(name)) return name;
  const ext = {'audio/mp4': 'm4a', 'audio/x-m4a': 'm4a', 'audio/m4a': 'm4a', 'audio/mp4a-latm': 'm4a', 'audio/mpeg': 'mp3',
    'audio/wav': 'wav', 'audio/x-wav': 'wav', 'audio/aac': 'aac', 'audio/amr': 'amr', 'audio/3gpp': '3ga', 'audio/ogg': 'ogg',
    'audio/flac': 'flac', 'text/plain': 'txt'}[t];
  return ext ? name + '.' + ext : name;
}
async function keepShared(req) {
  const spare = req.clone(), lost = /Chrome\\/153\\./.test(navigator.userAgent);
  try {
    const form = await req.formData(), c = await caches.open('shared-v1'), now = Date.now();
    const put = (i, body, name, type) => c.put('/collect/share/' + now + '-' + i, new Response(body, {headers: {
      'Content-Type': type || 'application/octet-stream', 'X-Name': encodeURIComponent(name), 'X-At': String(now)}}));
    const got = form.getAll('files').filter(f => typeof f !== 'string' && (f.name || f.size)), files = got.filter(f => f.size);
    for (let i = 0; i < files.length; i++) await put(i, files[i], sharedName(files[i]), files[i].type);
    const text = ['title', 'text', 'url'].map(k => String(form.get(k) || '').trim()).filter((t, i, a) => t && a.indexOf(t) === i).join('\\n');
    if (text) await put('t', text, text.length > 300 ? '공유한 글.txt' : '', 'text/plain');
    // Chrome 153은 공유한 파일을 모두 빼고 넘긴다(154에서 고침). 조용히 빈 화면을 보이지 않고 까닭을 알린다
    if (files.length < got.length) return Response.redirect('/collect?share=zero', 303);
    if (!files.length && (!text || lost)) return Response.redirect('/collect?share=empty', 303);
  } catch (e) {
    if (lost) return Response.redirect('/collect?share=empty', 303);
    try { return await fetch(spare); }  // 기기에서 못 읽으면 서버로 바로 보내 본다
    catch (_) { return Response.redirect('/collect?share=error', 303); }
  }
  return Response.redirect('/collect', 303);
}
// 웹 푸시: 알림 표시, 누르면 해당 화면 열기. 버튼(완료·1시간 뒤)은 알림에 든 서명으로 처리한다.
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) { d = {title: '알림', body: e.data ? e.data.text() : ''}; }
  const opts = {body: d.body || '', tag: d.tag || undefined, icon: '/notes/icon-192.png', badge: '/notes/badge-96.png',
    data: {url: d.url || '/alerts', token: d.token || ''}};
  // 같은 tag 알림이 이미 떠 있으면 조용히 바뀌기만 한다(시험 알림을 두 번째 누르면 반응이 없어 보임) → 다시 울리게
  if (d.tag) opts.renotify = true;
  if (d.token) opts.actions = [{action: 'done', title: '완료'}, {action: 'later', title: '1시간 뒤'}];
  e.waitUntil(self.registration.showNotification(d.title || '알림', opts)
    .catch(() => { delete opts.actions; return self.registration.showNotification(d.title || '알림', opts); }));
});
self.addEventListener('notificationclick', e => {
  const n = e.notification, data = n.data || {};
  n.close();
  if ((e.action === 'done' || e.action === 'later') && data.token) {
    e.waitUntil(fetch('/push/act', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({token: data.token, action: e.action})}).then(r => r.json()).then(j =>
      self.registration.showNotification(j.ok ? '처리했어요' : '처리하지 못했어요', {body: j.message || '',
        tag: 'act-result', icon: '/notes/icon-192.png', badge: '/notes/badge-96.png'})).catch(() => {}));
    return;
  }
  const url = new URL(data.url || '/alerts', location.origin).href;
  e.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true}).then(list => {
    for (const c of list) {
      if (new URL(c.url).origin === location.origin && 'focus' in c) {
        return c.focus().then(w => (w && 'navigate' in w) ? w.navigate(url) : clients.openWindow(url));
      }
    }
    return clients.openWindow(url);
  }));
});
"""

STATIC = Path(__file__).parent / "static"
# 본문 편집기(Toast UI Editor 번들, 저장소에 넣어 둠: 바깥 CDN 없이 동작)
EDITOR_FILES = {"toastui-editor.js": "text/javascript", "toastui-editor.css": "text/css",
                "note-edit.js": "text/javascript"}
PNGS = ("icon-180.png", "icon-192.png", "icon-512.png", "icon-maskable-512.png", "badge-96.png")



def _svg(path: str, size: int = 22) -> str:
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{path}</svg>')


I_FOLDER = _svg('<path d="M3 7h7l2 2h9v10H3z"/>')
I_SEARCH = _svg('<circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/>')
# 가운데 점에서 사방으로 뻗은 모양. 점 세 개를 이은 모양은 흔한 '공유' 아이콘과 같아 헷갈린다
I_GRAPH = _svg('<circle cx="12" cy="12" r="3"/><circle cx="4.5" cy="5.5" r="2"/><circle cx="19" cy="4.5" r="2"/>'
               '<circle cx="5.5" cy="19.5" r="2"/><circle cx="19.5" cy="17.5" r="2"/>'
               '<path d="M6 6.8l3.7 3.3M17.6 5.9l-3.5 4M7 18.2l2.9-3.9M17.7 16.4l-3-2.7"/>')
I_CAL = _svg('<rect x="4" y="5" width="16" height="15" rx="2"/><path d="M4 10h16M9 3v4M15 3v4"/>')
I_PLUS = _svg('<path d="M12 5v14M5 12h14"/>', 18)
I_TRASH = _svg('<path d="M3 6h18M8 6V4h8v2M6 6l1 14h10l1-14M10 11v6M14 11v6"/>')
I_GEAR = _svg('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1'
              'a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3'
              'l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1'
              'a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9'
              'a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1'
              'a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1'
              'a1.7 1.7 0 0 0-1.5 1z"/>', 18)
I_OUT = _svg('<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/>', 18)
I_CHECK = _svg('<path d="M5 12l5 5L20 7"/>')
I_BACK = _svg('<path d="M15 5l-7 7 7 7"/>')
I_LOCK = _svg('<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>', 12)
I_LOCK_L = _svg('<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>')
I_BELL = _svg('<path d="M6 16V11a6 6 0 0 1 12 0v5l2 2H4z"/><path d="M10 20a2 2 0 0 0 4 0"/>', 20)
I_USERS = _svg('<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.8-3.6 3.4-5.5 6.5-5.5s5.7 1.9 6.5 5.5"/>'
               '<path d="M16 4.8a3.5 3.5 0 0 1 0 6.4M18.5 14.8c1.6.8 2.6 2.6 3 5.2"/>', 20)
I_TARGET = _svg('<circle cx="12" cy="12" r="3"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4"/>')

CSS = """
:root{color-scheme:light dark;--bg:#f6f6f4;--panel:#fbfbfa;--card:#fff;--fg:#1f2421;--mut:#5b625e;--line:#e2e4df;
--acc:#2f5d50;--acc-fg:#fff;--soft:#eef1ed;--ok-bg:#dcefe4;--ok-fg:#1d5b3c;--draft-bg:#fbead6;--draft-fg:#8a4a0f;
--sec-bg:#f3efe6;--sec-fg:#7a4b12;--miss:#9a3412;--code-bg:#1f2421;--code-fg:#e7ece9;--quote:#eef4f1;
--g-note:#8fb3a5;--g-customer:#6f8fb8;--g-log:#c9a56a;--g-hub:#b9a6d8;--g-project:#d39a8a;--g-task:#9fb0bd;
--g-inbox:#bfc4c0;--g-edge:#c9cfca}
@media (prefers-color-scheme:dark){:root{--bg:#161716;--panel:#1b1c1b;--card:#212321;--fg:#e9ece9;--mut:#a3aaa6;
--line:#333633;--acc:#7fb8a6;--acc-fg:#10201a;--soft:#2a2d2a;--ok-bg:#1f3a2c;--ok-fg:#9fd8b8;--draft-bg:#3d2c18;
--draft-fg:#f0c08a;--sec-bg:#3a2f1e;--sec-fg:#e8c58e;--miss:#f0a47a;--code-bg:#0f100f;--quote:#1f2a25;--g-edge:#454a46}}
*{box-sizing:border-box}html,body{margin:0}
body{background:var(--bg);color:var(--fg);font:16px/1.6 "Pretendard","Noto Sans KR",system-ui,sans-serif}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
button{font:inherit;cursor:pointer}
.top{display:flex;align-items:center;gap:16px;padding:8px 20px;background:var(--card);border-bottom:1px solid var(--line);
position:sticky;top:0;z-index:5}
.brand{display:flex;align-items:center;gap:10px;color:var(--fg);font-weight:700}.brand:hover{text-decoration:none}
.brand svg{width:28px;height:28px}
.chip{font-size:12px;color:var(--mut);background:var(--soft);padding:2px 10px;border-radius:99px;font-weight:400}
.search{flex:1 1 320px;max-width:560px;margin:0 auto;position:relative}
.search svg{position:absolute;left:12px;top:11px;color:var(--mut);width:18px;height:18px;pointer-events:none}.search input.si{padding-left:38px}
.avatar{width:34px;height:34px;border-radius:99px;background:var(--acc);color:var(--acc-fg);display:inline-flex;align-items:center;
justify-content:center;font-size:13px;font-weight:600;margin-left:8px}
.search input:focus,.msearch input:focus{outline:2px solid var(--acc);outline-offset:0;border-color:transparent}
.search input,.msearch input{width:100%;height:40px;border:1px solid var(--line);border-radius:8px;padding:0 14px;
font:inherit;font-size:15px;background:var(--bg);color:inherit}
.search,.msearch{position:relative}
.qs{position:absolute;left:0;right:0;top:calc(100% + 6px);z-index:20;background:var(--card);border:1px solid var(--line);border-radius:12px;
box-shadow:0 10px 30px rgba(0,0,0,.16);overflow:hidden}.qs[hidden]{display:none}
.qs a{display:block;padding:9px 14px;color:var(--fg);border-bottom:1px solid var(--line)}.qs a:hover{background:var(--soft);text-decoration:none}
.qs a.on{background:var(--soft);box-shadow:inset 3px 0 0 var(--acc)}
.qs .r{display:flex;gap:8px;align-items:center;justify-content:space-between}.qs .k{font-size:12px;color:var(--mut);flex:none}
.qs .t,.qs .s{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:1.45}.qs .t{font-size:15px;font-weight:500}
.qs .s{font-size:13px;color:var(--mut)}.qs mark{background:none;color:var(--acc);font-weight:700}
.qs .no{padding:12px 14px;font-size:14px;color:var(--mut);border-bottom:1px solid var(--line)}
.qs a.all{display:flex;justify-content:space-between;align-items:center;min-height:44px;border:0;color:var(--acc);font-weight:600;font-size:14px}
.qs a.all small{font-weight:400;color:var(--mut)}
.topnav{display:flex;align-items:center;gap:2px;font-size:14px;white-space:nowrap;flex:none}.topnav a{padding:8px 12px;color:var(--fg);border-radius:8px}
.topnav a:hover{background:var(--soft);text-decoration:none}.topnav a.on{color:var(--acc);font-weight:600}
.topnav form{margin:0 0 0 8px}.topnav .who{color:var(--mut);font-size:13px;margin-left:8px}
.badge{background:#c2410c;color:#fff;font-size:11px;padding:1px 6px;border-radius:99px;margin-left:2px;white-space:nowrap}
.linkbtn{background:none;border:0;color:var(--acc);padding:10px 4px;font-size:14px}
.wrap{display:flex;align-items:stretch;min-height:calc(100vh - 57px)}
.tree{flex:0 0 260px;background:var(--panel);border-right:1px solid var(--line);padding:16px 10px;font-size:14px;
overflow:auto}
.tree a,.tree summary{display:flex;justify-content:space-between;gap:6px;padding:6px 8px;border-radius:6px;color:var(--fg);
cursor:pointer;list-style:none;line-height:1.45}.tree a{overflow-wrap:anywhere}
.tree .head{font-size:11px;letter-spacing:.6px;color:var(--mut);padding:0 8px 8px;font-weight:600}
.tree summary::-webkit-details-marker{display:none}.tree summary::before{content:"▸";color:var(--mut);margin-right:4px}
.tree details[open]>summary::before{content:"▾"}.tree summary span:first-child{flex:1}
.tree a:hover,.tree summary:hover{background:var(--soft);text-decoration:none}
.tree .cur{background:var(--acc);color:var(--acc-fg)}.tree .n{color:var(--mut);font-size:12px}
.tree details details{margin-left:14px}.tree details>a{margin-left:18px}
.tree .note{margin-top:16px;padding:12px;border-radius:8px;background:var(--soft);font-size:12px;color:var(--mut)}
main{flex:1 1 560px;min-width:0;padding:28px 40px 64px}.inner{max-width:760px;margin:0 auto}
.side{flex:0 0 300px;background:var(--panel);border-left:1px solid var(--line);padding:20px 18px;font-size:14px;
display:flex;flex-direction:column;gap:22px}
.side h3{font-size:12px;letter-spacing:.5px;color:var(--mut);margin:0 0 8px}
.side .toc a{display:block;padding:4px 8px;border-radius:6px;color:var(--fg)}.side .toc .l3{padding-left:20px}
.crumb{font-size:13px;color:var(--mut);display:flex;gap:6px;flex-wrap:wrap}
h1.title{font-size:30px;line-height:1.3;margin:10px 0 10px;letter-spacing:-.4px}
h1.title .nno{color:var(--mut);font-weight:500;font-size:.7em;margin-right:4px;user-select:all}
.meta{display:flex;flex-wrap:wrap;gap:8px;align-items:center;font-size:13px;color:var(--mut)}
.pill{background:var(--soft);padding:2px 10px;border-radius:99px;color:var(--fg);white-space:nowrap;flex-shrink:0}
.pill.long{white-space:normal;flex-shrink:1}
.pill.verified{background:var(--ok-bg);color:var(--ok-fg);font-weight:500}
.pill.draft,.pill.new,.pill.check,.pill.proposed{background:var(--draft-bg);color:var(--draft-fg);font-weight:500}
details.props{margin:20px 0;border:1px solid var(--line);border-radius:10px;background:var(--card)}
details.props summary{padding:10px 16px;font-size:13px;font-weight:500;cursor:pointer}
details.props dl{display:grid;grid-template-columns:110px 1fr;gap:6px 16px;margin:0;padding:4px 16px 14px;font-size:14px}
details.props dt{color:var(--mut)}details.props dd{margin:0;overflow-wrap:anywhere}
.sv{display:flex;align-items:center;gap:10px;padding:4px 0}.sv+.sv{border-top:1px solid var(--line)}
.sv code{flex:1;min-width:0;font-size:14px;overflow-wrap:anywhere;white-space:pre-wrap;user-select:all}.sv.old code{color:var(--mut)}
.sv button{flex:none;min-width:64px}
.svals dl{align-items:start}.svals dt{padding-top:8px}.svals dd.plain{padding-top:8px}
@media(max-width:899px){details.svals dl{grid-template-columns:1fr;gap:0}.svals dt{font-size:12.5px;padding-top:10px}.svals dd.plain{padding-top:2px}.sv{min-height:44px}.sv button{min-height:40px}}
details.hist table{width:100%;border-collapse:collapse;font-size:13px;margin:0 0 6px}
details.hist th,details.hist td{text-align:left;padding:6px 16px;border-top:1px solid var(--line);vertical-align:top}
details.hist th{color:var(--mut);font-weight:500}details.hist td.hw{white-space:nowrap;color:var(--mut)}
details.hist .who{white-space:nowrap}details.hist .hcmp{margin-left:6px;color:var(--mut);text-decoration:underline;text-underline-offset:3px;white-space:nowrap}
details.hist td.hwhat{white-space:nowrap}details.hist.long td.hwhat{white-space:normal;overflow-wrap:anywhere}details.hist td.hmemo{width:55%;overflow-wrap:anywhere}
details.hist td.hmemo p,.rvlog li p{margin:0 0 4px}details.hist td.hmemo ul,details.hist td.hmemo ol{margin:0;padding-left:18px}
.rvlog>ul{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:12px;font-size:14px;overflow-wrap:anywhere}
@media(max-width:760px){details.hist table.noted thead{display:none}details.hist table.noted tr{display:block;padding:8px 16px;border-top:1px solid var(--line)}
details.hist table.noted td{display:inline-block;padding:0 8px 0 0;border:0}details.hist table.noted td.hmemo{display:block;width:auto;padding:4px 0 0}
details.hist table.noted td.hmemo:empty{display:none}
details.hist table:not(.noted) th,details.hist table:not(.noted) td{padding:6px 8px}details.hist table:not(.noted) .hcmp{display:block;margin:4px 0 0}}
.body{font-size:16px;line-height:1.8;overflow-wrap:anywhere}.body h1,.body h2{font-size:22px;margin:28px 0 8px}
.body h3{font-size:18px;margin:22px 0 6px}.body p{margin:0 0 14px}
.body pre{background:var(--code-bg);color:var(--code-fg);padding:14px 16px;border-radius:8px;overflow-x:auto;font-size:13px}
.body code{font-size:.9em}.body blockquote{margin:16px 0;padding:10px 16px;background:var(--quote);border-radius:8px}
.body table{border-collapse:collapse;display:block;overflow-x:auto}.body td,.body th{border:1px solid var(--line);padding:4px 8px;word-break:keep-all;min-width:5em}
a.lk-secret{display:inline-flex;align-items:center;gap:4px;background:var(--sec-bg);color:var(--sec-fg);padding:0 8px;
border-radius:6px;font-size:.92em}
a.lk-missing{color:var(--miss);text-decoration:underline dotted}
.card{display:block;padding:14px 16px;background:var(--card);border:1px solid var(--line);border-radius:12px;color:var(--fg);
margin:0 0 10px;transition:border-color .15s,box-shadow .15s}
.card:hover{border-color:var(--acc);box-shadow:0 2px 10px rgba(0,0,0,.06);text-decoration:none}
.banner{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:12px 16px;border-radius:12px;
background:var(--draft-bg);color:var(--draft-fg);margin:0 0 18px;font-size:14px}.banner a{color:inherit;font-weight:600}
.stats{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 18px}.stats div{flex:1 1 120px;background:var(--card);border:1px solid var(--line);
border-radius:12px;padding:12px 14px}.stats b{display:block;font-size:22px;line-height:1.2}.stats span{font-size:12px;color:var(--mut)}
.card .row{display:flex;justify-content:space-between;gap:8px;align-items:flex-start}.card b{font-weight:500}
.card .sm{font-size:13px;color:var(--mut);margin-top:4px;line-height:1.5}.card .tiny{font-size:12px;color:var(--mut);margin-top:6px}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 16px}
.chips a{padding:6px 12px;border-radius:99px;background:var(--soft);color:var(--fg);font-size:13px;white-space:nowrap}
.chips a.on{background:var(--acc);color:var(--acc-fg)}
h2.sec{font-size:13px;color:var(--mut);margin:8px 0 10px;font-weight:500}
.empty{color:var(--mut)}
.gbox{position:relative;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;touch-action:none}
.gbox svg{display:block;width:100%;height:100%;cursor:grab;user-select:none}
.gbox.mini{height:220px}.gbox.mini[data-depth='2']{height:280px}.gbox[hidden]{display:none}
.mbar{display:flex;justify-content:space-between;align-items:center;margin:0 0 8px}.mbar .more{font-size:13px}
.seg button{border:0;background:none;font:inherit;font-size:13px;padding:5px 12px;border-radius:8px;color:var(--mut);cursor:pointer}.seg button.on{background:var(--card);color:var(--fg);font-weight:500}
.gdist{display:inline-flex;align-items:center;gap:8px;white-space:nowrap}
svg .e{stroke:var(--g-edge);stroke-width:1.4}svg .e.hl{stroke:var(--acc);stroke-width:2.6}
svg .nd{stroke:var(--card);stroke-width:1.5;cursor:pointer}svg .nd.c{fill:var(--acc)}
svg .g-note{fill:var(--g-note)}svg .g-customer{fill:var(--g-customer)}svg .g-log{fill:var(--g-log)}
svg .g-hub{fill:var(--g-hub)}svg .g-project{fill:var(--g-project)}svg .g-task{fill:var(--g-task)}svg .g-inbox{fill:var(--g-inbox)}
svg .k-missing{fill:var(--card);stroke:var(--miss);stroke-dasharray:3 2;stroke-width:2}
svg .k-secret{fill:var(--sec-bg);stroke:var(--sec-fg);stroke-width:2}
svg .nd.sel{stroke:var(--fg);stroke-width:3}
svg text{font-size:12px;fill:var(--fg);pointer-events:none;paint-order:stroke;stroke:var(--card);stroke-width:3px}
svg text.c{font-weight:700}.gbox.mini svg text{font-size:15px}
.gpage{display:flex;flex-direction:column;height:calc(100vh - 57px);height:calc(100dvh - 57px)}
.gbar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;padding:12px 16px;background:var(--card);border-bottom:1px solid var(--line)}
.seg{display:inline-flex;background:var(--soft);border-radius:10px;padding:3px}
.seg a{padding:7px 14px;border-radius:8px;color:var(--mut);font-size:13px}.seg a.on{background:var(--card);color:var(--fg);font-weight:500}
.gbar .lbl{font-size:12px;color:var(--mut)}.gbar .ttl{font-weight:500;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gmain{flex:1;display:flex;min-height:0}.gpage .gbox{flex:1;min-width:0;min-height:0;border:0;border-radius:0;background:var(--panel)}
.zoom{position:absolute;right:12px;top:12px;display:flex;flex-direction:column;gap:6px}
.zoom button{width:44px;height:44px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--fg);font-size:20px}
.legend{position:absolute;left:12px;top:12px;font-size:11px;background:var(--card);
border:1px solid var(--line);border-radius:8px;padding:6px 10px;opacity:.95;z-index:2;
max-height:calc(100% - 24px);overflow:auto;overscroll-behavior:contain}
.legend summary{cursor:pointer;color:var(--mut);font-size:12px;list-style:none;user-select:none}
.legend summary::-webkit-details-marker{display:none}.legend summary::before{content:'▸ ';font-size:10px}
.legend[open] summary::before{content:'▾ '}.legend[open] summary{margin-bottom:4px}
.lgi{display:flex;flex-direction:column;gap:3px}
.legend i{display:inline-block;width:8px;height:8px;border-radius:99px;margin-right:6px;background:var(--g-note)}
.legend i.customer{background:var(--g-customer)}.legend i.project{background:var(--g-project)}.legend i.hub{background:var(--g-hub)}
.legend i.log{background:var(--g-log)}.legend i.task{background:var(--g-task)}.legend i.inbox{background:var(--g-inbox)}
.legend i.missing{background:var(--card);border:1.5px dashed var(--miss);width:6px;height:6px}
.legend i.secret{background:var(--sec-bg);border:1.5px solid var(--sec-fg);width:6px;height:6px}
.lgi button{display:flex;align-items:center;border:0;background:none;padding:3px 4px;margin:0 -4px;border-radius:6px;
font:inherit;font-size:11px;color:var(--fg);cursor:pointer;text-align:left}.lgi button:hover{background:var(--soft)}
.lgi button[hidden]{display:none}.lgi button.off{color:var(--mut);text-decoration:line-through}.lgi button.off i{opacity:.25}
.lgi .lgall{color:var(--mut);font-size:11px;margin-top:2px}.gbox svg .hide{display:none}
.hint{position:absolute;left:0;right:0;top:14px;text-align:center;font-size:12px;color:var(--mut);pointer-events:none}
.sheet{background:var(--card);border-top:1px solid var(--line);border-radius:16px 16px 0 0;padding:10px 16px 16px;
box-shadow:0 -4px 16px rgba(0,0,0,.08)}.sheet[hidden]{display:none}
.sheet .row{display:flex;justify-content:space-between;gap:8px;align-items:flex-start}
.sheet .open{padding:10px 18px;border-radius:10px;background:var(--acc);color:var(--acc-fg);font-weight:500;white-space:nowrap}
.sheet p{margin:6px 0 0;font-size:13px;color:var(--mut)}
.flash{padding:10px 14px;border-radius:10px;background:var(--ok-bg);color:var(--ok-fg);font-size:14px;margin:0 0 14px}
.flash.err{background:#fde7e4;color:#9f1f13}
.flash.work{display:flex;margin-top:8px;align-items:center;justify-content:space-between;gap:10px 16px;flex-wrap:wrap;background:var(--draft-bg);color:var(--draft-fg)}.flash.work span{flex:1 1 260px}.flash.work a{color:inherit;text-decoration:underline}.flash.work form{margin:0}.working .wcard form,.working .body form{display:none}
.phead{display:flex;align-items:baseline;gap:10px}.phead h1.title{margin:4px 0 4px}.cnt{color:var(--mut);font-size:15px}
.lead{color:var(--mut);font-size:14px;margin:0 0 16px}
.emptybox{text-align:center;padding:48px 16px;background:var(--card);border:1px dashed var(--line);border-radius:14px;color:var(--mut)}
.emptybox svg{color:var(--acc)}.emptybox p{margin:8px 0 16px}
.pick{display:flex;gap:12px;align-items:flex-start}.pick input[type=checkbox]{width:20px;height:20px;margin-top:3px;flex:none;
accent-color:var(--acc)}.pick .pk{flex:1;min-width:0;color:var(--fg)}.pick .pk:hover{text-decoration:none}
.bulk{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:0 0 12px;padding:10px 12px;background:var(--panel);
border:1px solid var(--line);border-radius:12px}.bulk .bl{flex:1;font-size:13px;color:var(--mut);min-width:160px}
.pri,.gh{padding:8px 14px;border-radius:8px;font-size:14px;border:1px solid transparent}
.pri{background:var(--acc);color:var(--acc-fg)}.gh{background:var(--card);color:var(--fg);border-color:var(--line)}
.gh:hover{border-color:var(--acc)}
a.crumb{display:inline-block;font-size:13px;color:var(--mut);margin-bottom:4px}
.rvwrap{position:sticky;top:76px;display:flex;flex-direction:column;gap:28px}
.rvbox{display:flex;flex-direction:column;gap:8px}
.rv-a{padding:14px;border:1px solid var(--ok-fg);border-radius:12px;background:var(--ok-bg)}.rv-a .tiny{color:var(--ok-fg)!important}
.rv-a .approve{font-weight:600}.rv-c .gh{align-self:flex-start}
.diff{font:13px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace;border:1px solid var(--line);border-radius:10px;overflow:auto;
margin:0 0 16px;background:var(--card)}.diff .dl{white-space:pre-wrap;word-break:break-word;padding:0 12px}
.diff .dm{display:inline-block;width:16px;color:var(--mut);user-select:none}.diff .add{background:var(--ok-bg);color:var(--ok-fg)}
.diff .del{background:#fde7e4;color:#9f1f13;text-decoration:line-through}.diff .gap{color:var(--mut);text-align:center}
.risky{padding:12px 14px;border:1px solid #e0a39a;border-radius:10px;background:#fde7e4;color:#7a1a10;margin:12px 0 16px}
.risky .tiny{color:inherit;margin:4px 0 8px}.risky ul{margin:0;padding:0;list-style:none;display:grid;gap:6px}
.risky li{display:grid;gap:2px;font-size:13px}.risky code{white-space:pre-wrap;word-break:break-all;background:rgba(0,0,0,.07);padding:4px 6px;border-radius:6px;color:inherit}
@media(prefers-color-scheme:dark){.risky{background:#3a1d19;color:#f4a596;border-color:#6b322a}}
.reason{padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:var(--panel);margin:12px 0 16px}
.reason p{margin:4px 0 0;white-space:pre-wrap}h2.sub{font-size:16px;margin:18px 0 8px}.props-sec{margin:0 0 20px}.props-sec>.tiny{font-size:13px;color:var(--mut);margin:0}.props-sec .card{margin-top:8px}
.flash.undo{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}.flash.undo form{margin:0}.rvbox h3{margin:0}
.rvbox label{font-size:13px;color:var(--mut)}.rvbox textarea{width:100%;padding:10px;border:1px solid var(--line);border-radius:8px;
background:var(--card);color:inherit;font:inherit;font-size:14px;resize:vertical}.rvbox .pri,.rvbox .gh{padding:11px 14px}
.rvbox .tiny,.task .tiny{font-size:12px;color:var(--mut);margin:0}
.pill.late{background:#fde7e4;color:#9f1f13;font-weight:500}.pill.st-doing{background:#fdf0d5;color:#8a5a00}
.pill.st-hold{background:var(--soft);color:var(--mut)}.pill.st-done{background:var(--ok-bg);color:var(--ok-fg)}
.pills{display:flex;gap:4px;flex:none}
/* 일정 */
.sched{max-width:1240px;margin:0 auto}
.shead{display:flex;flex-wrap:wrap;align-items:center;gap:10px 16px;margin:0 0 16px}
.shead .st{display:flex;align-items:baseline;gap:12px;flex:1;min-width:220px}.shead h1{font-size:26px;margin:0;letter-spacing:-.3px}
.shead .sum{font-size:13px;color:var(--mut)}.shead .lt{color:#b42318;font-weight:500}
.pager{display:flex;gap:6px;align-items:center}
.pager .ib,.today-btn{display:inline-flex;align-items:center;justify-content:center;height:36px;min-width:36px;padding:0 12px;
border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);font-size:15px}
.pager a:hover{border-color:var(--acc);text-decoration:none}
.lateblk{margin:0 0 14px;border:1px solid #f3c3bc;background:#fff6f4;border-radius:12px}
.lateblk summary{padding:10px 14px;color:#9f1f13;font-weight:500;font-size:14px;cursor:pointer}
.lateblk .inner{max-width:none;padding:0 12px 4px}
.lateblk .card.sending{opacity:.45}
@media (prefers-color-scheme:dark){.lateblk{background:#2a1a17;border-color:#5a2a22}.lateblk summary,.shead .lt{color:#f08a7a}
.flash.err,.pill.late,.diff .del{background:#3a1d19;color:#f4a596}.pill.st-doing{background:#3a2f16;color:#f0cf8a}}
.month{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));background:var(--card);border:1px solid var(--line);
border-radius:12px;overflow:hidden}
.month .wh{padding:6px 0;text-align:center;font-size:12px;color:var(--mut);background:var(--panel);border-bottom:1px solid var(--line)}
.sun,.sun .dn{color:#c2410c}.sat,.sat .dn{color:#2563a8}
.month .wh.sun,.wcol.sun .wd{color:#c2410c}.month .wh.sat,.wcol.sat .wd{color:#2563a8}
.cell{min-height:112px;padding:6px;border-right:1px solid var(--line);border-bottom:1px solid var(--line);min-width:0}
.cell:nth-child(7n+7){border-right:0}.cell.out{background:var(--panel)}.cell.out .dn{opacity:.45}
.cell.today{background:var(--quote)}
.cell .dn{display:inline-block;font-size:13px;color:var(--fg);padding:0 4px;border-radius:6px}.cell .dn:hover{background:var(--soft);text-decoration:none}
.tn{display:inline-flex;align-items:center;justify-content:center;min-width:22px;height:22px;border-radius:99px;
background:var(--acc);color:var(--acc-fg);font-weight:600}
.evs{display:flex;flex-direction:column;gap:3px;margin-top:4px}
.ev{display:block;font-size:12px;line-height:1.5;padding:1px 6px;border-radius:5px;white-space:nowrap;overflow:hidden;
text-overflow:ellipsis;border-left:3px solid #6f8fb8;background:#e8eef7;color:#1f3a5f}
.ev i,.wcard i,.agenda i{font-style:normal;font-weight:600;margin-right:4px}
.ev:hover{text-decoration:none;filter:brightness(.97)}
.ev.doing{border-color:#d08a1c;background:#fdf0d5;color:#6b4300}.ev.hold{border-color:#9aa29e;background:var(--soft);color:var(--mut)}
.ev.done{border-color:#7fb89c;background:transparent;color:var(--mut);text-decoration:line-through}
.ev.late{border-color:#c2410c;background:#fde7e4;color:#8f1d12}
@media (prefers-color-scheme:dark){.ev{background:#1f2b3a;color:#b9cde6}.ev.doing{background:#3a2f16;color:#f0cf8a}
.ev.late{background:#3a1d19;color:#f4a596}}
.ev.me.todo{border-color:#8a6fc0;background:#efe9f8;color:#46307a}.pill.me{background:#efe9f8;color:#46307a}
@media (prefers-color-scheme:dark){.ev.me.todo,.pill.me{background:#2e2640;color:#d3c4f0}}
.whobar{display:flex;gap:16px;align-items:center;margin:0 0 12px}.whobar .key{font-size:13px;color:var(--mut)}
.key i{display:inline-block;width:10px;height:10px;border-radius:3px;margin:0 5px 0 0;background:#6f8fb8}.key i.k-me{background:#8a6fc0;margin-left:12px}
.dot.me.todo{background:#8a6fc0}.lateblk.nodate{background:var(--card);border-color:var(--line)}.lateblk.nodate summary{color:var(--fg)}
.more{font-size:12px;color:var(--mut);padding:0 6px}
.whobar{position:relative}.whobar .sp{flex:1}.dfilt summary{list-style:none;cursor:pointer;display:inline-flex;align-items:center;
height:36px;padding:0 12px;border-radius:8px;font-size:14px;border:1px solid var(--line);background:var(--card)}
.dfilt summary::-webkit-details-marker{display:none}
.dfilt .sfilter{position:absolute;right:0;top:42px;z-index:5;width:min(340px,calc(100vw - 40px));margin:0;padding:12px;box-sizing:border-box;
background:var(--card);border:1px solid var(--line);border-radius:12px;box-shadow:0 6px 20px rgba(0,0,0,.12)}
.dfilt .sfilter select,.dfilt .sfilter input[type=search]{flex:1 1 100%;width:100%}.dfilt .sfilter .sp{display:none}
.daylist{display:grid;gap:18px;align-items:start;margin-bottom:18px}
.daylist h2{display:flex;align-items:center;gap:8px;font-size:16px;margin:0}.daylist h2 span{font-weight:400;font-size:14px;color:var(--mut)}
.daylist h2 i{width:10px;height:10px;border-radius:3px;background:#6f8fb8}.daylist .me h2 i{background:#8a6fc0}
.daylist h3{font-size:13px;font-weight:600;margin:12px 0 5px;color:var(--mut)}.daylist h3.late{color:#b42318}
.daylist .it{display:flex;gap:10px;align-items:center;background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:10px 10px 10px 12px;margin-bottom:6px}.daylist .it.late{border-left:3px solid #c2410c}.daylist .it.sending{opacity:.45}
.daylist .tx{flex:1;min-width:0}.daylist .tx>a{color:var(--fg);font-weight:500;line-height:1.4;overflow-wrap:anywhere}
.daylist .it.done .tx>a{text-decoration:line-through;color:var(--mut)}
.daylist .it .two{flex-direction:column;gap:6px}.daylist .it .two>*{width:100%;text-align:center;box-sizing:border-box}
.daylist .tiny{margin-top:3px}.daylist .tiny .pill{margin-right:5px}.daylist .it>.acts{margin:0;flex:none}
@media (min-width:900px){.daylist:has(section+section){grid-template-columns:3fr 2fr}}
@media (prefers-color-scheme:dark){.daylist h3.late{color:#f08a7a}}
.dots{display:none}.dot{display:inline-block;width:6px;height:6px;border-radius:99px;background:#6f8fb8;margin:0 1px}
.dot.doing{background:#d08a1c}.dot.hold{background:#9aa29e}.dot.done{background:#7fb89c}.dot.late{background:#c2410c}
.agenda{display:none}
h2.board-h{font-size:15px;color:var(--fg);font-weight:600;margin:26px 0 10px}
.bbar{display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center;margin:0 0 12px;font-size:13px;color:var(--mut)}
.board{display:grid;grid-template-columns:repeat(4,minmax(220px,1fr));gap:12px;overflow-x:auto;padding-bottom:4px}
.lane{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px;min-height:140px;
display:flex;flex-direction:column;gap:8px;transition:background .12s}
.lane.over{background:var(--quote);border-color:var(--acc)}
.lane h3{display:flex;justify-content:space-between;align-items:center;font-size:13px;margin:2px 4px 2px;font-weight:600}
.lane h3 .n{background:var(--soft);color:var(--mut);font-size:12px;border-radius:99px;padding:0 8px;font-weight:500}
.kcard{background:var(--card);border:1px solid var(--line);border-left:3px solid #6f8fb8;border-radius:8px;padding:8px 10px;
font-size:14px;cursor:grab}.kcard.dragging{opacity:.45}
.kcard.doing{border-left-color:#d08a1c}.kcard.hold{border-left-color:#9aa29e}.kcard.done{border-left-color:#7fb89c;opacity:.75}
.kcard.late{border-left-color:#c2410c}.kcard .row{display:flex;justify-content:space-between;gap:6px;align-items:flex-start}
.kcard .row>a{color:var(--fg);font-weight:500;line-height:1.45}.kcard.done .row>a{text-decoration:line-through;color:var(--mut)}
.kcard .tiny{font-size:12px;color:var(--mut);margin-top:4px}.kcard .tiny .pill{font-size:11px;padding:0 6px;margin-right:4px}
.none{font-size:13px;color:var(--mut);margin:4px}
.mv{position:relative;flex:none}.mv summary{list-style:none;cursor:pointer;width:28px;height:24px;border-radius:6px;text-align:center;
color:var(--mut);line-height:22px}.mv summary::-webkit-details-marker{display:none}.mv summary:hover{background:var(--soft)}
.mv .acts{position:absolute;right:0;top:26px;z-index:4;flex-direction:column;align-items:stretch;background:var(--card);
border:1px solid var(--line);border-radius:10px;padding:6px;box-shadow:0 6px 20px rgba(0,0,0,.12);min-width:130px;margin:0}
.mv .acts button{text-align:left;border:0;background:none;color:var(--fg);padding:8px 10px;border-radius:6px}
.mv .acts button:hover,.mv .acts a:hover{background:var(--soft);text-decoration:none}
.acts .to{font-style:normal;opacity:.65;font-size:.92em;margin-left:3px}
.mv .acts button{white-space:nowrap}
.mv .acts a{color:var(--fg);padding:8px 10px;border-radius:6px;font-size:14px}
.acts{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.task .row a{color:var(--fg)}.task.done .row b{text-decoration:line-through;color:var(--mut)}
.week{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:8px}
.wcol{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:8px;min-height:300px;display:flex;
flex-direction:column;gap:6px;min-width:0}.wcol.today{border-color:var(--acc);background:var(--quote)}
.wd{display:flex;align-items:baseline;gap:6px;color:var(--fg);padding:2px 4px 6px}.wd b{font-size:20px}.wd small{color:inherit;font-size:12px}
.wd:hover{text-decoration:none}
.wcard{display:block;background:var(--card);border:1px solid var(--line);border-left:3px solid #6f8fb8;border-radius:8px;
padding:6px 8px;font-size:13px;color:var(--fg);line-height:1.4}.wcard:hover{text-decoration:none;border-color:var(--acc)}
.wcard b{font-weight:500;display:block;overflow-wrap:anywhere}.wcard small{display:block;color:var(--mut);font-size:11px;margin-top:2px}
.wcard.doing{border-left-color:#d08a1c}.wcard.hold{border-left-color:#9aa29e}.wcard.done{opacity:.6}.wcard.done b{text-decoration:line-through}
.wcard.late{border-left-color:#c2410c}
.v-day .inner{max-width:760px;margin:0}
.foot{font-size:12px;color:var(--mut);margin:20px 0 0}
.lint p.note{font-size:13px;color:var(--mut);margin:0 0 16px}.stats div.bad b{color:#c0392b}
.lsec{margin:0 0 12px;border:1px solid var(--line);background:var(--card);border-radius:12px}
.lsec summary{display:flex;justify-content:space-between;align-items:center;padding:12px 16px;cursor:pointer;font-weight:500;font-size:15px}
.lsec summary .n{font-size:13px;padding:1px 10px;border-radius:99px;background:var(--soft);color:var(--fg)}
.lsec.warn{border-color:#f3c3bc}.lsec.warn summary .n{background:#fde7e4;color:#9f1f13}
.lsec.clean summary{color:var(--mut);font-weight:400}.lsec .desc{font-size:13px;color:var(--mut);margin:0 16px 10px}
.lsec .card.li{margin:0 12px 8px;padding:10px 14px}.lsec .card.li .tiny{line-height:1.6;word-break:break-all}
.lsec>.none{margin:0 16px 12px}.lsec h3.sec{margin:14px 16px 4px;font-size:14px}
.lhead{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:0 0 16px;flex-wrap:wrap}.lhead p.note{margin:0;font-size:14px}
.lit b small{color:var(--mut);font-weight:400}.lit .tiny{margin-top:6px}.lsec .lit .tiny{word-break:keep-all;overflow-wrap:anywhere}
.gh.lgo{border-color:var(--acc);color:var(--acc);font-weight:600}.lit .lst{margin:8px 0 0;font-size:13.5px;color:var(--fg)}.lhead form{margin:0}.ltip{margin:-8px 0 14px}
.lbtn{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}.lbtn form,.lit .row form,.flash.undo form{margin:0}
.flash.undo button.link{border:0;background:none;color:inherit;font:inherit;text-decoration:underline;text-underline-offset:3px;min-height:32px;cursor:pointer}
.lsec .rtag{display:inline-block;font-size:11px;padding:0 7px;margin-right:6px;border-radius:99px;background:#fde7e4;color:#9f1f13;font-weight:500;word-break:keep-all}
.lsec.caution{border-color:#f0d58a}.lsec.caution summary .n,.pill.caution{background:#fdf0d5;color:#8a5a00}
.sensw{font-size:13px;padding:8px 12px;border-radius:10px;background:#fdf0d5;color:#8a5a00;margin:0 0 14px}.sensw a{color:inherit;text-decoration:underline}
@media (prefers-color-scheme:dark){.lsec.caution{border-color:#5a4a1c}.lsec.caution summary .n,.pill.caution,.sensw{background:#3a3016;color:#f0cf7a}}
.lsec .rv{margin:0 0 4px}.lsec .rfix{display:block;color:var(--mut)}
.lsec form.rules{padding:0 16px 14px}.lsec form.rules .desc{margin:0 0 10px}.lsec form.rules .ck .pill{font-size:11px;margin-left:4px;font-style:normal;background:#fde7e4;color:#9f1f13}
.lsec form.rules .ck{display:flex;gap:8px;align-items:flex-start;margin:0 0 10px;font-size:14px;cursor:pointer}
.lsec form.rules .ck input{margin-top:4px;accent-color:var(--acc)}.lsec form.rules .ck span{font-size:12px;color:var(--mut);display:block}
.lsec form.rules .go{width:auto;padding:10px 20px;margin-top:6px}
.lintline{font-size:13px;margin:-8px 0 16px}.lintline a{color:var(--mut)}.lintline.warn a{color:#c0392b;font-weight:500}
@media (prefers-color-scheme:dark){.lsec.warn{border-color:#5a2a22}.lsec.warn summary .n{background:#3a1d19;color:#f4a596}}
.gfilt{position:relative}.gbtns{display:flex;gap:8px;align-items:center}
.gq{width:210px;padding:7px 12px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);font:inherit;font-size:13px}
.gchk{font:inherit;font-size:13px;padding:7px 12px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);cursor:pointer;white-space:nowrap}
.gchk:hover{text-decoration:none}.gchk[aria-pressed=true]{border-color:var(--acc);color:var(--acc)}
.gchk .n{margin-left:6px;padding:0 7px;border-radius:99px;background:var(--draft-bg);color:var(--draft-fg);font-size:12px}
.gfilt summary{white-space:nowrap}.garea.act summary{border-color:var(--acc)}.garea.act summary .n{color:var(--acc)}
.alist{display:flex;flex-direction:column;gap:2px;max-height:46vh;overflow:auto}
.alist button,.lga button{display:flex;align-items:center;border:0;background:none;color:var(--fg);font:inherit;cursor:pointer;text-align:left}
.alist button{gap:8px;padding:7px 8px;border-radius:8px;font-size:13px}.alist button:hover{background:var(--soft)}
.alist button.on{background:var(--soft);font-weight:600}.alist i{width:9px;height:9px;border-radius:99px;flex:none}
.alist small{margin-left:auto;color:var(--mut)}.alist .dp1{padding-left:24px}.alist .dp2{padding-left:40px}.alist .dp3{padding-left:56px}.alist .dp4{padding-left:72px}
.lga{display:flex;flex-direction:column;gap:3px;border-top:1px solid var(--line);margin-top:5px;padding-top:5px}
.lga button{padding:3px 4px;margin:0 -4px;border-radius:6px;font-size:11px}.lga button:hover{background:var(--soft)}.lga button.on{font-weight:700}
.legend.byarea .lgi i:not(.missing):not(.secret){background:var(--g-inbox)}
.gcheck{width:320px;flex:none;overflow:auto;background:var(--card);border-left:1px solid var(--line);padding:12px 14px;font-size:14px;overscroll-behavior:contain}
.gcheck[hidden]{display:none}.gcheck .tiny{font-size:12px;color:var(--mut);margin:4px 0 8px}
.gch{display:flex;justify-content:space-between;align-items:center}.gcx{border:0;background:none;color:var(--mut);font-size:16px;cursor:pointer;padding:8px}
.gcheck details{border-top:1px solid var(--line);padding:8px 0}.gcheck summary{cursor:pointer;font-weight:500;padding:4px 0}
.gcheck summary .n{margin-left:8px;font-size:12px;color:var(--mut);font-weight:400}
.gci{padding:6px 0}.gci .row{display:flex;gap:8px;align-items:center}.gci .pill{flex:none}.gce{flex:none;font-size:12px;padding:4px}
.gct{flex:1;min-width:0;border:0;background:none;color:var(--fg);font:inherit;text-align:left;padding:4px 6px;margin-left:-6px;border-radius:6px;cursor:pointer;word-break:break-word}
.gct:hover,.gcs:hover{background:var(--soft)}.gct small{color:var(--mut)}
.gcs{display:block;width:100%;border:0;border-left:2px dashed var(--acc);background:none;color:var(--fg);font:inherit;font-size:13px;text-align:left;padding:4px 10px;margin:2px 0;cursor:pointer}
.gcs b{display:block;font-weight:500}.gcs small{color:var(--mut);font-size:12px}.gct.on,.gcs.on{background:var(--soft)}
svg .nd.ctx{opacity:.38}svg text.ctx{opacity:.55}svg text.lo{display:none}
svg.foc .nd:not(.nb){opacity:.15}svg.foc .e:not(.hl){stroke-opacity:.18}svg.foc text:not(.nb){opacity:.15}
svg.foc text.gbl,svg.foc text.gbubl{opacity:.6}svg.foc .nd.nb,svg.foc text.nb{opacity:1}
svg.trunk .e.soft:not(.hl){display:none}svg .brace{fill:none;stroke:var(--g-edge);stroke-width:1.4}svg .ring{fill:none;stroke:var(--line);stroke-width:1.5;stroke-dasharray:3 5}svg text.dl{fill:var(--mut);font-weight:600}svg text.dl.none{font-weight:400}
svg .e.soft{stroke-opacity:.1}svg .e.soft.hl{stroke-opacity:1}svg.foc .e.soft:not(.hl){stroke-opacity:.05}
svg .sug{stroke:var(--acc);stroke-width:2.4;stroke-dasharray:6 5}
.gpanel h4{margin:12px 0 6px;font-size:12px;color:var(--mut);font-weight:500}.fchips.fold{margin-top:6px}
.fchips button:disabled{opacity:.4;cursor:default}
svg .e.x{stroke-opacity:.3}svg .e.x.hl{stroke-opacity:1}
svg .gb{fill:var(--acc);fill-opacity:.05;stroke:var(--acc);stroke-opacity:.25;stroke-dasharray:4 4}
svg text.gbl{font-size:13px;font-weight:600;fill:var(--mut);pointer-events:auto;cursor:pointer}svg text.gbl:hover{fill:var(--acc)}
svg .gbub{fill:var(--acc);fill-opacity:.85;stroke:var(--card);stroke-width:2;cursor:pointer}
svg text.gbubl{font-weight:600}
.fchips button{padding:6px 12px;border-radius:99px;background:var(--soft);color:var(--fg);border:0;cursor:pointer;font:inherit;font-size:13px}
.fchips button.on{background:var(--acc);color:var(--acc-fg)}
.gbox svg.dragging,.gbox svg.dragging .nd{cursor:grabbing}svg .nd.drag{stroke:var(--acc);stroke-width:3}
svg .nd.pin{stroke:var(--fg);stroke-dasharray:2 2}
.sheet .unpin{margin-left:12px}.gfilt summary{list-style:none;cursor:pointer;font-size:13px;padding:7px 12px;
border:1px solid var(--line);border-radius:8px;background:var(--card)}.gfilt summary::-webkit-details-marker{display:none}
.gfilt summary .n{color:var(--mut);margin-left:6px;font-size:12px}
.gfilt[open] summary{border-color:var(--acc)}
.gpanel{position:absolute;right:0;top:40px;z-index:6;width:290px;background:var(--card);border:1px solid var(--line);
border-radius:12px;padding:12px;box-shadow:0 6px 20px rgba(0,0,0,.12)}.fchips{display:flex;flex-wrap:wrap;gap:6px}
.gpanel p{margin:10px 0 0;font-size:12px;color:var(--mut)}
.fchips a{padding:6px 12px;border-radius:99px;background:var(--soft);color:var(--mut);font-size:13px;text-decoration:line-through}
.fchips a.on{background:var(--acc);color:var(--acc-fg);text-decoration:none}.fchips a:hover{text-decoration:none;filter:brightness(.97)}
/* 옵시디언 문법 */
.body ul,.body ol{padding-left:1.6em}.body li{margin:2px 0}
.body li.task{list-style:none;margin-left:-1.4em}.body li.task>input,.body li.task>p>input{width:16px;height:16px;margin:0 6px 0 0;
vertical-align:-2px;accent-color:var(--acc)}.body li.task.done{color:var(--mut);text-decoration:line-through}
.tbox{display:inline-block;width:14px;height:14px;border:1.5px solid var(--mut);border-radius:3px;margin:0 7px 0 1px;vertical-align:-2px}
.tbox.doing{background:linear-gradient(90deg,var(--acc) 50%,transparent 50%)}.tbox.cancel{background:var(--soft)}
.body li.task.cancel{color:var(--mut);text-decoration:line-through}
.body mark{background:#fff3a3;color:inherit;padding:0 2px;border-radius:3px}
.body .tag{display:inline-block;background:var(--soft);color:var(--acc);font-size:.85em;padding:0 8px;border-radius:99px}
.body h1 .anc,.body h2 .anc,.body h3 .anc,.body h4 .anc{position:relative;top:-70px}
.callout{--c:#4a7bd0;--cb:rgba(74,123,208,.08);margin:16px 0;border-left:4px solid var(--c);background:var(--cb);border-radius:8px;
padding:10px 16px}.callout .ct{font-weight:600;color:var(--c);display:flex;align-items:center;gap:8px;list-style:none;cursor:default}
details.callout .ct{cursor:pointer}details.callout .ct::-webkit-details-marker{display:none}
details.callout .ct::after{content:"▸";margin-left:auto;font-weight:400}details.callout[open] .ct::after{content:"▾"}
.callout .ci{width:8px;height:8px;border-radius:99px;background:var(--c)}.callout .cb{margin-top:6px}.callout .cb>:last-child{margin-bottom:0}
.c-teal{--c:#1f8a7a;--cb:rgba(31,138,122,.08)}.c-ok{--c:#2f8a4a;--cb:rgba(47,138,74,.08)}.c-warn{--c:#c07a12;--cb:rgba(192,122,18,.09)}
.c-err{--c:#c2410c;--cb:rgba(194,65,12,.08)}.c-purple{--c:#7c5cc4;--cb:rgba(124,92,196,.08)}.c-gray{--c:#6b716d;--cb:rgba(107,113,109,.08)}
.fnref a{font-size:.75em;padding:0 2px}.footnotes{margin-top:32px;padding-top:12px;border-top:1px solid var(--line);font-size:14px;color:var(--mut)}
.footnotes ol{padding-left:1.4em}.fnback{margin-left:4px}
.math{overflow-x:auto}div.math{margin:14px 0;text-align:center;font-size:1.1em}code.math,pre.math{color:var(--fg)}
.embed{border-left:3px solid var(--acc);background:var(--card);border-radius:0 8px 8px 0;margin:14px 0;padding:6px 16px 2px;
border-top:1px solid var(--line);border-right:1px solid var(--line);border-bottom:1px solid var(--line)}
.embed .eh{display:block;font-size:12px;color:var(--mut);margin:2px 0 4px}.embed .eb{font-size:15px}
.emb-img{max-width:100%;height:auto;border-radius:8px;display:block;margin:8px 0}
.emb-base{display:flex;flex-direction:column;gap:2px;border:1px dashed var(--line);border-radius:10px;padding:12px 16px;margin:14px 0;
background:var(--panel)}.emb-base span{font-size:12px;color:var(--mut)}
.emb-miss{font-size:13px;color:var(--miss)}
@media (prefers-color-scheme:dark){.body mark{background:#5a4d12}}
.newbtn{display:inline-flex;align-items:center;gap:4px;margin-left:8px;padding:7px 14px 7px 10px!important;border-radius:99px!important;
background:var(--acc);color:var(--acc-fg)!important;font-weight:500}.newbtn:hover{background:var(--acc)!important;filter:brightness(1.08)}
.newbtn.on{box-shadow:0 0 0 3px var(--soft)}
.mhead a.newm{width:34px;height:34px;flex:none;border-radius:99px;background:var(--acc);color:var(--acc-fg);margin:0 2px}
/* 지우기·휴지통 */
.meta .delx{margin-left:auto;padding:4px 10px;font-size:13px;color:#9f1f13}
.meta .edx{margin-left:auto;padding:4px 10px;font-size:13px}.meta .edx+.delx{margin-left:0}
.meta .expx{margin-left:auto;position:relative}.meta .edx+.expx,.meta .expx+.delx{margin-left:0}
.expx>summary{list-style:none;cursor:pointer;padding:4px 10px;font-size:13px}.expx>summary::-webkit-details-marker{display:none}
.expx .pop{position:absolute;right:0;top:calc(100% + 4px);z-index:6;width:min(300px,86vw);background:var(--card);
border:1px solid var(--line);border-radius:10px;padding:6px;box-shadow:0 6px 24px rgba(0,0,0,.14);display:flex;flex-direction:column;gap:2px}
.expx .pop>a,.expx .pop>button{display:block;text-align:left;border:0;background:none;color:var(--fg);font-size:14px;padding:8px 10px;border-radius:6px}
.expx .pop>a:hover,.expx .pop>button:hover{background:var(--soft);text-decoration:none}
.meta .expx+.expx{margin-left:0}
.expx .sp{width:min(360px,86vw);color:var(--fg);padding:14px;gap:0;font-size:14px}.sp [hidden]{display:none!important}
.sp .h{font-size:17px;font-weight:600}.sp p{margin:0}.sp .d,.sp .l{font-size:13px;color:var(--mut);line-height:1.45}.sp .d{margin:2px 0 12px}.sp .l{margin-bottom:6px}
.sp .warn{font-size:13px;color:var(--draft-fg);background:var(--draft-bg);border-radius:8px;padding:8px 10px;margin-bottom:12px;line-height:1.45}
.sp .ch{display:flex;gap:6px;flex-wrap:wrap}.sp .ch:not(:empty){margin-bottom:8px}
.sp .ch button{border:1px solid var(--line);border-radius:99px;padding:5px 12px;font-size:14px;background:none;color:var(--fg);max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sp .ch button[aria-pressed=true]{background:var(--acc);border-color:var(--acc);color:var(--acc-fg)}
.sp input.n{width:100%;font:inherit;font-size:14px;padding:9px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--fg);margin-bottom:8px}
.sp .r{display:flex;justify-content:space-between;align-items:center;margin:0;padding:7px 0}
.sp .r select{font:inherit;font-size:14px;padding:5px 8px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg)}
.sp .pw{display:flex;justify-content:space-between;align-items:center;background:var(--soft);border-radius:8px;padding:6px 10px}
.sp .pw b{font-weight:600;letter-spacing:.04em;margin-left:8px}
.sp .lk{background:none;border:0;color:var(--acc);font-size:13px;padding:6px}.sp .lk.x{color:var(--miss)}
.expx .sp>.go,.expx .sp>.go:hover{width:100%;background:var(--acc);color:var(--acc-fg);border-radius:8px;padding:11px;font-size:15px;font-weight:600;margin-top:10px;text-align:center}.expx .sp>.go:disabled{opacity:.6}
.sp .w{border-top:1px solid var(--line);margin-top:8px;padding-top:10px}
.sp .p{display:flex;align-items:center;padding:6px 0;gap:2px}.sp .p>div{flex:1;min-width:0;overflow-wrap:anywhere}.sp .p small{display:block;color:var(--mut);font-size:12px}
.shask{max-width:340px;margin:12vh auto 0;display:flex;flex-direction:column;gap:12px}.shask .lead,.shask .err{margin:0}
.shask input{font:inherit;font-size:18px;letter-spacing:.08em;padding:11px 12px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg)}
.shask .err{color:var(--miss);font-size:14px}.shask button{border:0;border-radius:8px;padding:12px;font-weight:600}
.shfoot{display:flex;align-items:center;gap:8px;margin:48px 0 0;padding-top:16px;border-top:1px solid var(--line);font-size:14px;font-weight:600;color:var(--mut)}
.shfoot svg{width:24px;height:24px;flex:none}
.shb{display:flex;gap:6px;flex:none}
@media (max-width:760px){.expx .pop{position:fixed;left:12px;right:12px;top:auto;bottom:calc(76px + env(safe-area-inset-bottom));width:auto;
max-height:70vh;overflow-y:auto;z-index:30;box-shadow:0 8px 32px rgba(0,0,0,.25)}.expx .pop>a,.expx .pop>button{padding:12px 10px;font-size:15px}}
.shlist{list-style:none;padding:0;margin:8px 0 0}.shl{display:flex;gap:12px;align-items:center;justify-content:space-between;padding:8px 0;border-top:1px solid var(--line)}
.shl form{margin:0;flex:none}.expx .msg{font-size:12px;color:var(--acc);min-height:1em;margin:4px 0 0}
/* 본문 편집 */
.nedit-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 12px}.nedit-head .sp{flex:1}
.nedit-head .tiny{color:var(--mut);font-size:12px}
#nedit-form.busy .pri{opacity:.6;pointer-events:none}#nedit-form .dot{display:none;color:var(--draft-fg)}#nedit-form.dirty .dot{display:inline}
#nedit-msg .nprob{margin:8px 0 0;padding-left:18px;font-weight:400}#nedit-msg .nprob li{margin:0 0 6px}
#nedit-msg .nprob b{font-size:12px;margin-right:4px}#nedit-msg .nprob small{display:block;opacity:.8}
#nedit-msg .nprob-act{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:8px}#nedit-msg .nprob-act small{opacity:.8}
#nedit{background:var(--card);border-radius:10px;position:relative;z-index:0}#nedit .toastui-editor-defaultUI{border-color:var(--line);border-radius:10px}
#nedit .toastui-editor-contents{font-size:15px;font-family:inherit}
#nedit .ne-chip{display:inline-block;padding:0 6px;border-radius:6px;background:var(--soft);color:var(--acc);font-size:.92em;white-space:nowrap}
.inner.wide{max-width:960px}
@media (max-width:760px){.nedit-head h1.title{font-size:20px}.nedit-hint{display:none}}
.form .row2{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:16px}
.delgo{background:#b3261e!important;color:#fff!important}
.trow{display:flex;align-items:center;gap:12px;margin:0 0 8px;cursor:pointer}.trow .tx{flex:1;min-width:0}.trow>button{flex:none}
.trow input[type=checkbox],.tall input{width:18px;height:18px;flex:none;accent-color:var(--acc)}
.tbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:0 0 12px}.tall{display:flex;align-items:center;gap:6px;font-size:14px;margin-right:auto}
.tbar .delx2{color:#9f1f13}.tlist{margin:0 0 8px;padding-left:20px;font-size:14px}
@media (prefers-color-scheme:dark){.tbar .delx2{color:#f4a596}}
@media (prefers-color-scheme:dark){.meta .delx{color:#f4a596}}
/* 수집 */
.form label{display:block;margin:16px 0 6px;font-size:13px;font-weight:500}.form label small{color:var(--mut);font-weight:400}
.form input:not([type=checkbox]):not([type=radio]),.form textarea,.form select{width:100%;padding:10px 12px;border:1px solid var(--line);
border-radius:8px;background:var(--card);color:inherit;font:inherit;font-size:15px}
.form input:focus,.form textarea:focus,.form select:focus{outline:2px solid var(--acc);outline-offset:0;border-color:transparent}
.form .kinds{display:grid;grid-template-columns:1fr 1fr;gap:8px}.form .kinds label{margin:0;display:flex;gap:10px;align-items:flex-start;
padding:12px;border:1px solid var(--line);border-radius:10px;background:var(--card);cursor:pointer;font-weight:400}
.form .kinds label:has(input:checked){border-color:var(--acc);box-shadow:0 0 0 1px var(--acc)}
.form .kinds b{display:block;font-weight:600}.form .kinds span{font-size:12px;color:var(--mut)}
.form .kinds input{accent-color:var(--acc);margin-top:4px}
.form .go{margin-top:20px;width:100%;padding:12px;border:0;border-radius:10px;background:var(--acc);color:var(--acc-fg);font-weight:600;font-size:15px}
.form .drop{border:1.5px dashed var(--line);border-radius:10px;padding:14px;background:var(--panel)}
.okbox{padding:14px 16px;border-radius:12px;background:var(--ok-bg);color:var(--ok-fg);margin:0 0 16px}.okbox .meta{color:inherit;opacity:.85}
.hist .card{cursor:default}.hist .card:hover{border-color:var(--line);box-shadow:none}
.busy{position:fixed;inset:0;z-index:50;background:rgba(20,24,22,.45);display:flex;align-items:center;justify-content:center;padding:24px}
.busy[hidden]{display:none}.busy .bx{background:var(--card);border-radius:16px;padding:28px 28px 22px;max-width:360px;width:100%;text-align:center;
box-shadow:0 12px 40px rgba(0,0,0,.2)}.busy .bt{display:block;font-size:17px;margin-top:14px}
.busy .bm{font-size:14px;color:var(--mut);margin:8px 0 0}.busy .bs{font-size:12px;color:var(--mut);margin:10px 0 0;min-height:1em}
.spin{display:inline-block;width:40px;height:40px;border-radius:99px;border:4px solid var(--soft);border-top-color:var(--acc);
animation:spin .9s linear infinite}@keyframes spin{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.spin{animation-duration:2.4s}}
.form button:disabled{opacity:.6;cursor:wait}
.sr{position:absolute!important;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.cform .cbox{border:1px solid var(--line);border-radius:12px;background:var(--card);margin-top:8px;transition:border-color .15s}
.cform .cbox:focus-within{border-color:var(--acc);box-shadow:0 0 0 1px var(--acc)}
.cform .cbox.over{border-color:var(--acc);border-style:dashed;background:var(--panel)}
.cform .cbox textarea{border:0!important;outline:0!important;background:transparent;resize:vertical;min-height:150px;border-radius:12px 12px 0 0}
.cform .cbar{display:flex;align-items:center;gap:10px;padding:8px 10px;border-top:1px solid var(--line)}
.nospace{background:#fde7e4;color:#9f1f13;border-radius:12px;padding:12px 16px;margin:0 0 14px;font-size:14px}.nospace b{display:block;font-size:16px}
@media (prefers-color-scheme:dark){.nospace{background:#3a1d19;color:#f4a596}}
.cform .attach:has(:disabled){opacity:.35;pointer-events:none}
.cform .attach{margin:0!important;flex:none;width:34px;height:34px;border-radius:99px;border:1px solid var(--line);display:inline-flex;
align-items:center;justify-content:center;cursor:pointer;color:var(--fg);background:var(--panel)}
.cform .attach:hover{border-color:var(--acc);color:var(--acc)}.cform .attach input{display:none}
.cform .cbar .chint{flex:1;font-size:12px;color:var(--mut);min-width:0}
.cform .cbar select{width:auto!important;max-width:42%;padding:6px 8px!important;font-size:13px}
.cform .chips{list-style:none;margin:0;padding:0 10px 4px;display:flex;flex-wrap:wrap;gap:6px}.cform .chips:empty{display:none}
.cform .chips li{display:flex;align-items:center;gap:6px;background:var(--panel);border:1px solid var(--line);border-radius:8px;
padding:4px 6px 4px 4px;font-size:12px;max-width:100%}
.cform .chips img{width:32px;height:32px;object-fit:cover;border-radius:5px}
.cform .chips .fi{width:32px;height:32px;border-radius:5px;background:var(--soft);display:inline-flex;align-items:center;justify-content:center;
font-size:10px;color:var(--mut);text-transform:uppercase}
.cform .chips .nm{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:180px}.cform .chips .sz{color:var(--mut)}
.cform .chips button{border:0;background:none;color:var(--mut);font-size:16px;line-height:1;cursor:pointer;padding:0 2px}
.cform .adv{margin-top:12px}.cform .adv summary{cursor:pointer;font-size:13px;color:var(--mut);padding:4px 0}
.cform .kinds.k3{grid-template-columns:1fr 1fr 1fr}
.cform .cact{display:flex;align-items:center;gap:12px;margin-top:16px}.cform .cact .go{margin:0;width:auto;padding:11px 26px;margin-left:auto}
.cform .cerr{margin:0;color:var(--miss);font-size:13px}
@media (max-width:640px){.cform .kinds.k3{grid-template-columns:1fr}.cform .cbar .chint{display:none}
.cform .cbar select{max-width:none;flex:1}.cform .cact .go{width:100%}}
dialog.cmodal{border:0;border-radius:16px;padding:0;width:min(640px,calc(100vw - 32px));max-height:calc(100vh - 48px);
background:var(--bg);color:var(--fg);box-shadow:0 20px 60px rgba(0,0,0,.3)}
dialog.cmodal::backdrop{background:rgba(20,24,22,.45)}
.cmodal .mh{display:flex;align-items:center;gap:8px;padding:16px 20px 0}.cmodal .mh h2{margin:0;font-size:18px;flex:1}
.cmodal .mh .x{border:0;background:none;font-size:22px;color:var(--mut);cursor:pointer;padding:0 4px}
.cmodal .mh a{font-size:12px;color:var(--mut)}
.cmodal .mb{padding:4px 20px 20px;position:relative}
.cmodal .mwait{position:absolute;inset:0;background:color-mix(in srgb,var(--bg) 85%,transparent);display:flex;flex-direction:column;
align-items:center;justify-content:center;text-align:center;padding:20px;border-radius:0 0 16px 16px}
.ablk{margin:18px 0 0;padding:14px 16px 16px;border:1px solid var(--line);border-radius:14px}.ablk>h2{font-size:17px;margin:0 0 6px}
.ablk h3.sec{margin:14px 0 6px;font-size:13.5px;font-weight:600;color:var(--mut)}.ablk{scroll-margin-top:70px}.okbox.sent{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.cmodal .mwait[hidden]{display:none}.cmodal .mwait b{margin-top:12px}.cmodal .mwait p{font-size:13px;color:var(--mut);margin:6px 0 0}
.cmodal .mdone .okbox{margin:12px 0}.cmodal .mdone .row{display:flex;gap:8px;justify-content:flex-end}
.cmodal .mdone button{padding:9px 16px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--fg);font:inherit;cursor:pointer}
.cmodal .mdone button.pri{background:var(--acc);color:var(--acc-fg);border-color:var(--acc)}
@media (max-width:640px){dialog.cmodal{width:100vw;max-width:100vw;height:100dvh;max-height:100dvh;border-radius:0;margin:0}}
.topnav a.avatar,a.avatar{text-decoration:none;border-radius:99px;padding:0;width:34px;height:34px;color:var(--acc-fg)!important}
.avatar{overflow:hidden}.avatar img{width:100%;height:100%;object-fit:cover;display:block}
.prof{display:flex;gap:16px;align-items:center;flex-wrap:wrap}.prof .avatar{width:72px;height:72px;font-size:28px;margin:0;flex:none}
.prof .pinfo{flex:1;min-width:180px}.prof .pinfo b{font-size:16px}.prof .pinfo small{display:block;color:var(--mut);font-size:13px;line-height:1.6}
.prof form{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:0}.prof .upl{cursor:pointer}
.prof .upl input{position:absolute;width:1px;height:1px;opacity:0}
.nickf{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:14px 0 0}.nickf label{font-size:14px;font-weight:500;margin-right:4px}
.nickf input{height:38px;border:1px solid var(--line);border-radius:8px;padding:0 10px;font:inherit;background:var(--bg);color:inherit;width:220px}
dialog.cropdlg{border:0;border-radius:16px;padding:18px 20px;background:var(--card);color:var(--fg);width:min(360px,94vw);
box-shadow:0 20px 60px rgba(0,0,0,.3)}dialog.cropdlg::backdrop{background:rgba(0,0,0,.45)}.cropdlg h3{margin:0 0 12px;font-size:17px}
.cropdlg .cropbox{width:300px;max-width:100%;margin:0 auto;background:#222;border-radius:12px;overflow:hidden}
.cropdlg canvas{touch-action:none;cursor:grab;display:block;width:100%!important;height:auto!important;aspect-ratio:1}.cropdlg canvas:active{cursor:grabbing}
.cropdlg .zrow{display:flex;gap:10px;align-items:center;margin:14px 0 4px;color:var(--mut)}.cropdlg .zrow input{flex:1;accent-color:var(--acc)}
.cropdlg .row{display:flex;gap:8px;align-items:center;margin-top:12px}.cropdlg .sp{flex:1}.cropdlg .cmsg{color:#c2410c}
.cropdlg button{font:inherit;cursor:pointer}
.umenu{position:relative;margin-left:8px}.umenu>summary{list-style:none;cursor:pointer;margin:0}
.umenu>summary::-webkit-details-marker{display:none}.umenu[open]>summary{outline:2px solid var(--acc);outline-offset:2px}
.upop{position:absolute;right:0;top:calc(100% + 8px);z-index:60;min-width:280px;word-break:keep-all;background:var(--card);border:1px solid var(--line);
border-radius:12px;box-shadow:0 10px 30px rgba(0,0,0,.16);padding:6px;white-space:normal}
.upop .uinfo{display:flex;gap:10px;align-items:center;padding:10px 10px 12px;border-bottom:1px solid var(--line);margin-bottom:6px}
.upop .uinfo b{display:block;font-size:15px}.upop .uinfo small{display:block;color:var(--mut);font-size:12px;line-height:1.5}
.upop .avatar.big{margin:0;width:40px;height:40px;font-size:16px;flex:none}
.upop a,.upop button.out{display:flex!important;gap:10px;align-items:center;width:100%!important;padding:10px!important;border-radius:8px;color:var(--fg)!important;
font:inherit;font-size:14px;background:none;border:0;cursor:pointer;text-align:left;height:auto!important;justify-content:flex-start!important}
.upop a:hover,.upop button.out:hover{background:var(--soft);text-decoration:none}.upop form{margin:0!important}.upop a svg,.upop button svg{width:18px;height:18px;flex:none}
.upop button.out{color:#c2410c!important;border-top:1px solid var(--line);border-radius:0 0 8px 8px;margin-top:6px}
.mhead .umenu{margin:0 4px}.mhead .umenu>summary.avatar{margin:0}
.setbox{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 20px;margin-top:16px}
.setbox h2{font-size:16px;margin:0 0 12px}
.tgl{display:flex;gap:12px;align-items:flex-start;cursor:pointer;padding:6px 0}.tgl input{position:absolute;opacity:0}
.tgl .sw{flex:none;width:40px;height:22px;border-radius:99px;background:var(--line);position:relative;transition:background .15s;margin-top:1px}
.tgl .sw::after{content:"";position:absolute;left:3px;top:3px;width:16px;height:16px;border-radius:99px;background:#fff;transition:left .15s;
box-shadow:0 1px 2px rgba(0,0,0,.2)}
.tgl input:checked+.sw{background:var(--acc)}.tgl input:checked+.sw::after{left:21px}
.tgl input:focus-visible+.sw{outline:2px solid var(--acc);outline-offset:2px}
.tgl b{display:block;font-weight:600}.tgl small{display:block;color:var(--mut);font-size:13px;margin-top:2px}
.ktable{width:100%;border-collapse:collapse;margin-top:14px;font-size:14px}.ktable th{text-align:left;font-weight:500;color:var(--mut);font-size:12px}
.ktable td,.ktable th{padding:7px 4px;border-top:1px solid var(--line)}.ktable kbd{margin-right:4px}
.kh{position:fixed;z-index:100;pointer-events:none;background:rgba(31,36,33,.82);color:#fff;
font:500 9.5px/1.25 ui-monospace,SFMono-Regular,Menlo,monospace;padding:1px 4px;border-radius:3px;white-space:nowrap;letter-spacing:-.2px}
kbd{font:12px ui-monospace,monospace;border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;padding:0 4px;background:var(--card)}

.tvr{position:absolute;opacity:0;pointer-events:none}
.tswitch{display:grid;grid-template-columns:repeat(4,1fr);background:var(--soft);border-radius:8px;padding:3px;margin:0 2px 12px;gap:2px}
.tswitch label{text-align:center;font-size:12px;padding:5px 0;border-radius:6px;color:var(--mut);cursor:pointer}
.tswitch label:hover{color:var(--fg)}
.mode{display:grid;grid-template-columns:1fr 1fr;background:var(--soft);border-radius:10px;padding:3px;margin:0 2px 10px;gap:2px}
.tree .mode a{display:block;margin:0;text-align:center;padding:7px 0;border-radius:8px;color:var(--mut);font-weight:500}
.tree .mode a.on{background:var(--acc);color:var(--acc-fg);font-weight:600}
.box{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden;margin:0 0 22px}
.up{display:grid;grid-template-columns:96px minmax(0,1fr) auto;gap:4px 14px;align-items:center;padding:11px 16px;color:var(--fg);border-top:1px solid var(--line)}
.up:first-child{border-top:0}.up:hover{background:var(--soft);text-decoration:none}.up time{color:var(--mut);font-size:13px}
.cn{position:relative;padding:0;margin:0 0 8px}.cn>a{display:block;padding:12px 14px;color:inherit;text-decoration:none}
.cn b{display:block;font-size:14px;line-height:1.45;overflow-wrap:anywhere}.cn>a:not(:last-child) b{padding-right:42px}
.cn .why{display:block;margin:6px 0 0;padding-left:10px;border-left:3px solid var(--line);font-size:13px;line-height:1.55}
.cn .why mark{background:none;color:inherit;font-weight:700}.cn .tiny{display:block;margin-top:6px}.cn form{margin:0}
.cn .cut{position:absolute;top:6px;right:6px;border:0;background:none;color:var(--mut);font:inherit;font-size:12.5px;padding:6px 8px;border-radius:8px;
text-decoration:underline;text-underline-offset:3px;cursor:pointer}.cn .cut:hover{color:var(--fg)}
.cn.gone{padding:12px 14px;border-style:dashed;background:none;box-shadow:none;font-size:13px;color:var(--mut)}.cn.gone b{font-weight:500}.cn.gone form{display:inline}
.cn .undo{border:0;background:none;color:var(--acc);font:inherit;font-weight:600;padding:4px 2px;text-decoration:underline;text-underline-offset:3px;cursor:pointer}
#related{scroll-margin-top:72px}
@media(max-width:900px){.cn b{font-size:15.5px}.cn>a:not(:last-child) b{padding-right:54px}.cn .why{font-size:14.5px}.cn .cut{font-size:14px;padding:10px}.cn.gone{font-size:14.5px}.cn .undo{padding:8px 4px}}
.found mark{background:none;color:var(--acc)}.found .psg mark{font-weight:700}h2.sim{font-size:14px;color:var(--mut);font-weight:500;margin:20px 0 8px}
.psg{margin-top:8px;padding:2px 0 2px 10px;border-left:3px solid var(--line);font-size:14px;line-height:1.55}.psg small{display:block;font-size:12px;color:var(--mut)}
.moreline{display:flex;justify-content:space-between;align-items:center;min-height:48px;padding:0 16px;border:1px dashed var(--line);border-radius:12px;font-weight:500;margin-top:16px}
.tp{display:none}#tv-f:checked~.tp-f,#tv-t:checked~.tp-t,#tv-c:checked~.tp-c,#tv-p:checked~.tp-p,#tv-d:checked~.tp-d,#tv-s:checked~.tp-s,#tv-u:checked~.tp-u{display:block}
#tv-f:checked~.tswitch label[for=tv-f],#tv-t:checked~.tswitch label[for=tv-t],#tv-c:checked~.tswitch label[for=tv-c],#tv-p:checked~.tswitch label[for=tv-p],#tv-d:checked~.tswitch label[for=tv-d],#tv-s:checked~.tswitch label[for=tv-s],#tv-u:checked~.tswitch label[for=tv-u]{background:var(--card);color:var(--fg);font-weight:600;box-shadow:0 1px 2px rgba(0,0,0,.06)}
.tvr:focus-visible~.tswitch{outline:2px solid var(--acc);outline-offset:2px}
.tree .tosec{margin:0 2px 10px}
.tree details.rest>summary{color:var(--mut)}
.mhead,.tabs,.msearch{display:none}
.btn{display:inline-flex;padding:10px 16px;border-radius:8px;background:var(--acc);color:var(--acc-fg)}
@media (max-width:1100px){.topnav a{padding:8px 8px}.side{flex-basis:260px}.tree{flex-basis:230px}main{padding:24px 24px 64px}}
@media (max-width:860px){.stats div{padding:10px 8px;text-align:center}.stats b{font-size:18px}.stats div{flex-basis:0}
.banner{flex-wrap:wrap;gap:4px}
.top{display:none}.mhead{display:flex;align-items:center;gap:6px;padding:6px 8px;background:var(--card);
border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
.mhead a,.mhead .ib{width:44px;height:44px;display:flex;align-items:center;justify-content:center;color:var(--fg)}
.mhead .mt{flex:1;min-width:0}.mhead .mt small{display:block;font-size:12px;color:var(--mut);line-height:1.3}
.mhead .mt b{display:block;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:1.4}
.wrap{display:block;min-height:0;padding-bottom:76px}.tree{display:none}
.tree.home{display:block;background:none;border:0;padding:16px 18px 0;overflow:visible}.tree.home+main{padding-top:12px}
.tree.home .mode a{padding:9px 0}.tree.home .tswitch{margin-bottom:0}.tree.home .tswitch label{padding:8px 0;font-size:13px}
.tree.home .note,.tree.home .tosec,.tree.home:not(.open) .tp{display:none!important}.tree.home .tp{padding-top:8px}.tree.home .tp a,.tree.home .tp summary{padding:9px 8px}
.tree.home:not(.open) .tswitch label{background:none!important;color:var(--mut)!important;font-weight:400!important;box-shadow:none!important}
.up{grid-template-columns:84px minmax(0,1fr) auto;padding:11px 12px}
main{padding:20px 18px}.side{border-left:0;border-top:1px solid var(--line);padding:20px 18px}
.side .gmini{display:none}h1.title{font-size:24px}
.msearch{display:block;margin:0 0 12px}
.qs .s,.qs a.all small{display:none}.qs a{padding:0 14px}.qs .r{height:44px}
.tabs{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));position:fixed;left:0;right:0;bottom:0;background:var(--card);
border-top:1px solid var(--line);z-index:6}
.tabs a{display:flex;flex-direction:column;align-items:center;gap:2px;padding:10px 0 calc(14px + env(safe-area-inset-bottom));position:relative;touch-action:manipulation;font-size:11px;color:var(--mut)}
.tabs a.on{color:var(--acc);font-weight:500}.tabs a:hover{text-decoration:none}
.tabs a:active,.tabs a.going{color:var(--acc);background:var(--soft)}
.tabs a.going::before{content:"";position:absolute;left:20%;right:20%;top:0;height:3px;border-radius:3px;background:var(--acc);animation:going .8s ease-in-out infinite alternate}
@keyframes going{from{opacity:.3}to{opacity:1}}
.gpage{height:calc(100vh - 57px - 68px);height:calc(100dvh - 57px - 68px)}.gbar .dk{display:none}
.gbar{position:relative;padding:10px 12px;gap:8px}.gbar .ttl{flex:0 0 auto}.gfilt{position:static}
.gq{flex:1 1 140px;width:auto;min-width:0;font-size:16px}.gbtns{width:100%;gap:6px;overflow-x:auto}.gbtns .gsort .n,.gbtns .gshow .n{display:none}
.gpage .hint{left:84px;right:64px}.gmain{flex-direction:column}.gcheck{width:auto;flex:0 0 58%;border-left:0;border-top:1px solid var(--line);order:2}
.gpanel{left:12px;right:12px;top:calc(100% + 4px);width:auto;max-height:calc(100dvh - 57px - 68px - 80px);overflow:auto;overscroll-behavior:contain}
.shead h1{font-size:21px}.shead .seg{width:100%;display:grid;grid-template-columns:repeat(4,1fr)}.shead .seg a{text-align:center}
.cell{min-height:58px;padding:3px}.cell .evs{display:none}.dots{display:block;margin-top:2px;text-align:center}
.cell .dn{display:block;text-align:center;font-size:12px}
.agenda{display:block;margin-top:14px}.ag{display:flex;gap:12px;padding:10px 4px;border-bottom:1px solid var(--line)}
.ag .agd{width:40px;flex:none;text-align:center;color:var(--fg);font-size:18px;font-weight:600;line-height:1.2}
.ag .agd small{display:block;font-size:11px;color:var(--mut);font-weight:400}.ag.today .agd{color:var(--acc)}
.ag ul{list-style:none;margin:0;padding:0;flex:1;min-width:0;display:flex;flex-direction:column;gap:4px}
.ag li a{display:block;padding:6px 10px;border-radius:8px;background:var(--card);border:1px solid var(--line);color:var(--fg);
font-size:14px;border-left:3px solid #6f8fb8}.ag li a.doing{border-left-color:#d08a1c}.ag li a.done{color:var(--mut);text-decoration:line-through}
.ag li a.late{border-left-color:#c2410c}.ag li a.hold{border-left-color:#9aa29e}
.v-month .board-h,.v-month .bbar,.v-month .board{display:none}
.board{grid-template-columns:repeat(4,82%);scroll-snap-type:x mandatory}.lane{scroll-snap-align:start}
.week{grid-template-columns:1fr}.wcol{min-height:0}.wcol .none{display:none}
.rvwrap{position:static}.bulk .bl{display:none}.bulk button{flex:1}
}
.bell{position:relative;display:inline-flex;align-items:center;padding:8px;color:var(--fg);border-radius:8px}
.bell:hover{background:var(--soft);text-decoration:none}.bell.on{color:var(--acc)}
.bell .badge{position:absolute;top:2px;right:0;margin:0}.mhead .bell{margin-left:auto}
.alerts .card.alert.unread{border-left:3px solid var(--acc)}.alerts .card .sm{margin:4px 0 6px}
.alerts:has(.feed[data-f=check]) #clr,#clr[hidden]{display:none}.shead .hbtn{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.shead .hbtn form{margin:0}
#afilt .n{margin-left:5px;font-weight:600;color:var(--acc)}#afilt .n:empty{display:none}#afilt a.on .n{color:inherit}#afilt a:hover{text-decoration:none}
.feed{display:flex;flex-direction:column;reading-flow:flex-visual}.feed>section,.feed>section>div,.feed .cstat{display:contents}
.feed .card{cursor:default}.feed .flash,.feed .asked,.feed .ckh,.feed .putbar{order:-2147483000}.feed .ckbar,.feed .tail{order:1}
.feed[data-f=schedule]>[data-c]:not([data-c=schedule]){display:none}
.feed[data-f=check]>[data-c]:not([data-c=check]){display:none}
.feed[data-f=put]>[data-c]:not([data-c=put]){display:none}
.feed[data-f=secret]>[data-c]:not([data-c=secret]){display:none}
.feed[data-f=account]>[data-c]:not([data-c=account]){display:none}
.feed:not([data-f=secret])>#masked,.feed:not([data-f=check]) #ckbox .ckh,.feed:not([data-f=check]) .ckbar:not(.has),.feed:not([data-f=put]) .putbar{display:none}
.putbar{font-size:14px;color:var(--mut);margin:0 0 12px}.putbar .linkbtn{min-height:0;padding:4px}.putbar form.inl{display:inline}
.feed .cstat .card{font-size:14px;overflow-wrap:anywhere}.feed .cstat .row>span:first-child{min-width:0}.feed .cstat .meta{display:inline}
.feed .cstat .pills b{font-size:12px;font-weight:500;background:var(--soft);padding:2px 10px;border-radius:99px;white-space:nowrap}
.feed .cstat .linkbtn{min-height:0;padding:2px 4px}.feed .cstat form.inl{display:inline;margin-left:8px}
.mkc ul{list-style:none;margin:6px 0 0;padding:0}.mkc li{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:6px 0;font-size:14px;overflow-wrap:anywhere}
.mkc small{display:block;color:var(--mut)}#mkbox .linkbtn{min-height:0;padding:4px 0;white-space:nowrap}
#ckbox .ckh{display:flex;gap:12px;align-items:flex-start;font-size:14px;color:var(--mut);margin:0 0 12px}#ckbox .ckh span{flex:1}
#ckbox .linkbtn{min-height:0;padding:4px 0;white-space:nowrap}#ckbox .linkbtn.mut{color:var(--mut)}
.ckc{background:var(--card);border:1px solid var(--line);border-radius:12px;margin:0 0 12px;padding:16px;display:grid;grid-template-columns:24px minmax(0,1fr);gap:4px 12px;overflow-wrap:anywhere}.ckc.on{border-color:var(--acc)}
.ckc>input{width:20px;height:20px;margin:3px 0 0;accent-color:var(--acc)}.ckc h3{margin:0;font-size:17px;line-height:1.45;font-weight:600}.ckc .src{font-size:13px;color:var(--mut);margin:2px 0 8px}
.ckc .pts{margin:0 0 12px;padding-left:18px;font-size:15px;line-height:1.6}.ckc .tags{display:flex;flex-wrap:wrap;gap:6px}.ckc .pill{white-space:normal;flex-shrink:1}
.ckc .pill.need{background:var(--draft-bg);color:var(--draft-fg)}.ckc .pill.sec{background:var(--sec-bg);color:var(--sec-fg)}.ckc .why{font-size:14px;color:var(--mut);margin:10px 0 0}
.ckc .do{display:flex;gap:16px;margin-top:10px;align-items:center}.ckc .orig{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;font-size:14px;line-height:1.6;max-height:420px;overflow:auto;margin:10px 0 0;padding:12px;border:1px solid var(--line);border-radius:8px;background:var(--bg)}
.ckc .ed{display:grid;grid-template-columns:84px minmax(0,1fr);gap:10px 12px;align-items:center;font-size:14px;margin:14px 0 0;padding-top:14px;border-top:1px solid var(--line)}.ckc [hidden]{display:none}
.ckc .ed label,.ckc .ed .l{color:var(--mut);font-size:13px;margin:0}.ckc .ed input:not([type=hidden]),.ckc .ed select{width:100%;min-width:0;height:42px;border:1px solid var(--line);border-radius:8px;padding:0 10px;background:var(--bg);color:var(--fg);font:inherit;font-size:16px}
.ckc .ed select.need{border-color:#d58a3a;background:var(--draft-bg);color:var(--draft-fg)}.ckc .todo{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:6px 0}.ckc .todo small{color:var(--mut)}
.ckc .mk{display:grid;grid-template-columns:minmax(0,1fr) 130px;gap:8px}.ckc .ed>.do,.ckc .ed>.cerr{grid-column:1/-1;margin-top:4px}
.ckbar{position:sticky;bottom:12px;margin-top:16px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 16px;display:flex;align-items:center;gap:12px;box-shadow:0 6px 24px rgba(0,0,0,.12)}.ckbar span{flex:1;font-size:14px;color:var(--mut)}.ckbar b{color:var(--fg)}
.ckgo{background:var(--acc);color:var(--acc-fg);border:0;border-radius:10px;min-height:44px;padding:0 22px;font-weight:600;font-size:15px;white-space:nowrap}.ckgo:disabled{opacity:.45}
.asked textarea{display:block;width:100%;margin:8px 0 4px;border:1px solid var(--line);border-radius:8px;padding:8px 10px;background:var(--card);color:var(--fg);font:inherit;font-size:14px;resize:vertical}
@media(max-width:760px){.ckc{padding:14px;gap:4px 10px}.ckc .ed{grid-template-columns:minmax(0,1fr);gap:4px}.ckc .ed>*+label,.ckc .ed>*+.l{margin-top:8px}.ckbar{bottom:calc(72px + env(safe-area-inset-bottom))}}
.alerts .asec{margin:22px 0 12px}.alerts .asec>:not(summary){margin:0 12px 12px}
.alerts .asec .card{box-shadow:none}.alerts .pill{font-size:12px}
.alerts .quiet .row{gap:8px;flex-wrap:wrap;justify-content:flex-start;align-items:center}
.alerts .quiet input[type=time]{height:38px;border:1px solid var(--line);border-radius:8px;padding:0 8px;
background:var(--bg);color:inherit;font:inherit}
#pushhint{color:var(--miss)}
.sfilter{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:-4px 0 16px}.gh.ico{display:inline-flex;align-items:center;gap:6px}.sfilter .sp{flex:1}
.sfilter select,.sfilter input,.tform input,.tform select,.tform textarea,.crow input{height:38px;border:1px solid var(--line);
border-radius:8px;padding:0 10px;background:var(--card);color:inherit;font:inherit;font-size:14px}
.sfilter input[type=search]{width:180px}.tform textarea{height:auto;padding:8px 10px;width:100%;resize:vertical}
a.gh,a.pri{display:inline-flex;align-items:center;height:36px;padding:0 12px;border-radius:8px;font-size:14px}
a.gh{border:1px solid var(--line);color:var(--fg);background:var(--card)}a.pri{background:var(--acc);color:var(--acc-fg)}
a.gh:hover,a.pri:hover{text-decoration:none;filter:brightness(.97)}
.arow{display:flex;flex-wrap:wrap;align-items:center;gap:6px}.arow .acts{margin:0}.arow a.edit{height:32px}
.pill.cat{background:var(--card);border:1px solid var(--line)}.pill.pr-high{background:#fdebd3;color:#8a4a0f}
.pill.pr-urgent{background:#fde2dd;color:#9f1f13;font-weight:600}.pill.pr-low{color:var(--mut)}
.pill.est{background:#ece8f7;color:#5b3f9a}
@media (prefers-color-scheme:dark){.pill.pr-high{background:#3d2c18;color:#f0c08a}.pill.pr-urgent{background:#4a1f1a;color:#f5a99c}
.pill.est{background:#2c2540;color:#c9b8f0}}
.hn{display:block;font-size:11px;color:#c2410c;line-height:1.3;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wcol .hn{padding:0 4px 4px}.holbar{background:#fdf0ea;color:#9a3412;border-radius:8px;padding:8px 12px;margin:0 0 12px}
@media (prefers-color-scheme:dark){.holbar{background:#3a2016;color:#f0a47a}.hn{color:#f0a47a}}
.agenda .hli{color:#c2410c;font-size:13px}.ag.sun .agd{color:#c2410c}
.tform .frow{display:grid;grid-template-columns:120px 1fr;gap:6px 14px;align-items:start;margin:0 0 12px}
.tform .frow>label{padding-top:8px;font-size:14px;font-weight:500}.tform .frow>div{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.tform .frow input:not([type=checkbox]):not([type=date]):not([type=time]){flex:1;min-width:200px}
.tform .frow small{flex-basis:100%;margin:0}.tform .chk,.crow .chk{display:inline-flex;gap:6px;align-items:center;font-size:14px}
.combo{position:relative;flex:1;min-width:200px;display:flex}.combo input{width:100%}
.combo-list{position:absolute;z-index:30;top:calc(100% + 4px);left:0;right:0;max-height:320px;overflow:auto;margin:0;padding:4px 0;
list-style:none;background:var(--card);border:1px solid var(--line);border-radius:8px;box-shadow:0 6px 20px #0002}
.combo-list li{padding:7px 12px;font-size:14px}.combo-o{cursor:pointer;display:flex;gap:8px;align-items:baseline}.combo-o span{flex:1;min-width:0}
.tform .combo-o small{flex:0 0 auto;margin:0 0 0 auto;color:var(--mut);font-size:12px;white-space:nowrap}
.combo-o:hover,.combo-o.on{background:var(--soft)}.combo-g{font-size:12px!important;font-weight:600;color:var(--mut);
padding:8px 12px 3px!important;position:sticky;top:-4px;background:var(--card)}.combo-g~.combo-o{padding-left:20px}
.combo-none{color:var(--mut)}
.tform .fbar{margin-top:20px}.tform .sec{margin:22px 0 10px}
.sched-set .card{margin:0 0 16px;padding:16px 18px;box-shadow:none}.sched-set h3{margin:0 0 10px}.sched-set .row{justify-content:flex-start;gap:8px}
.sched-set select,.sched-set input:not([type=checkbox]):not([type=color]):not([type=hidden]):not([type=file]){height:38px;border:1px solid var(--line);border-radius:8px;padding:0 10px;background:var(--card);color:inherit;font:inherit;box-sizing:border-box}
#areas .row{flex-wrap:wrap;align-items:center}#areas .row input[name=name]{flex:1 1 220px;min-width:0}
#areas td.n{text-align:right}
.atree{list-style:none;margin:6px 0 10px;padding:0}.atree .an{margin:0;padding-left:calc(var(--d) * 22px)}
.atree .ar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:7px 8px;border-radius:8px;border:1px solid transparent}
.atree .an.over>.ar{border-color:var(--acc);background:var(--soft)}.atree .an.bad>.ar{border-color:#c2410c55;opacity:.6}
.atree .an.drag>.ar{opacity:.4}.atree .anm{font-weight:600}.atree .acnt{margin-left:auto;font-size:13px;color:var(--mut)}
.atree .grip{cursor:grab;touch-action:none;user-select:none;color:var(--mut);font-size:18px;width:22px;text-align:center;line-height:1}
.atree .grip.none{cursor:default}.atree .chip.past{color:#c2410c}.atree .chip.star{color:var(--acc)}
.atree .aed>summary{cursor:pointer;font-size:13px;color:var(--mut);padding:2px 4px;list-style:none;white-space:nowrap}
.atree .aed>summary::-webkit-details-marker{display:none}.atree .aed[open]{flex-basis:100%;min-width:0;max-width:100%}.atree .aed form{box-sizing:border-box;max-width:100%}.atree .aed select{max-width:100%;min-width:0}.atree .ar{min-width:0}.atree .aed[open]>summary{color:var(--acc)}
.atree .aed form{border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-top:6px}.atree .aed .row{margin:0 0 8px}
.atree .aed input[name=to]{flex:1 1 200px;min-width:0}
.atree .aed form+form{margin-top:8px}.atree .aed textarea,.atree .aed input[name=extras]{display:block;width:100%;box-sizing:border-box;margin:4px 0 8px;font:inherit;font-size:14px}
.atree .aed textarea{border:1px solid var(--line);border-radius:8px;padding:8px 10px;background:var(--card);color:var(--fg)}
.aghost{position:fixed;z-index:99;pointer-events:none;background:var(--card);border:1px solid var(--acc);border-radius:8px;
padding:4px 10px;font-weight:600;box-shadow:0 6px 20px #0003}body.adragging{user-select:none;cursor:grabbing}
.atree .an.root>.ar{background:var(--soft)}
#ctree .grip.none{display:none}#ctree .anm{max-width:calc(100% - 38px);overflow-wrap:anywhere}#ctree .aed button{max-width:100%;white-space:normal}
@media(max-width:640px){#ctree .cust .kind{display:none}}
.crow{display:flex;gap:8px;align-items:center;margin:0 0 8px}.crow .cdice{padding:4px 8px;min-width:0}.crow input[type=color]{width:46px;padding:2px}
.crow{flex-wrap:wrap}.crow>*{flex:none}.crow input[name=name]{flex:1 1 96px;min-width:0;width:0}.crow .chk{white-space:nowrap}.crow .chk input{height:auto;margin:0}
.sched-set .row select{min-width:0}.sched-set .row .pri,.sched-set .row .gh{flex:none}
@media (max-width:760px){.sched-set{padding:16px 12px}.sched-set .card{padding:14px 12px}}
@media (max-width:760px){.tform .frow{grid-template-columns:1fr}.tform .frow>label{padding:0}.sfilter input[type=search]{flex:1}}
.cb{margin:14px 0;border-radius:8px;overflow:hidden;background:var(--code-bg)}
.cb .cbh{display:flex;align-items:center;gap:8px;padding:6px 8px 6px 12px;border-bottom:1px solid #ffffff14}
.cb .cbn,.cb .cbl{font-size:12px;color:#aab4ae}
.cb .cbl{background:transparent;border:1px solid #ffffff22;border-radius:6px;padding:3px 6px;font:inherit;font-size:12px;
color:#cfd8d2;max-width:150px}
.cb .cbl option{background:#1f2421;color:#e7ece9}
.cb .cbc{margin-left:auto;background:#ffffff12;border:1px solid #ffffff22;color:#e7ece9;border-radius:6px;
padding:4px 10px;font:inherit;font-size:12px;cursor:pointer}
.cb .cbc:hover{background:#ffffff22}.cb .cbc.ok{color:#8fd6b0;border-color:#8fd6b055}
.body .cb pre{margin:0;border-radius:0}
""" + issue_view.CSS + ask_view.ASK_CSS + knowledge_view.CSS + missing_view.CSS + code_css() + "\n"


PROP_KO = {"created": "만든 날", "updated": "고친 날", "tags": "태그", "aliases": "별칭", "customer": "고객사",
           "project": "프로젝트", "hubs": "허브", "related": "관련", "follows": "앞선 일", "source": "출처", "secrets": "비밀 노트",
           "owner": "담당", "due": "기한", "date": "날짜", "end": "끝", "state": "상태", "author": "작성",
           "priority": "중요도", "category": "구분", "links": "링크", "internal_due": "내부 마감",
           "condition": "마감 조건", "done_check": "완료 확인 문구", "due_basis": "마감 근거", "estimated": "추정 기한",
           "repeat": "반복", "repeat_next": "다음 회차",
           "number": "번호", "completed": "완료 시각", "remind": "알림",
           "created_by": "만든이", "updated_by": "고친이", "area": "영역", "parent": "상위 영역", "kind": "영역 종류",
           "summary": "요약", "people": "함께한 사람", "extras": "덧붙이는 항목", "form": "틀", "applies_to": "적용 대상",
           "period": "기간", "credentials": "접속 정보", "replaced_by": "대신 볼 노트", "notes": "옮긴 노트"}
# 일정 속성 값의 한국어 표시
TASK_VALUE_KO = {
    "state": {"todo": "할 일", "doing": "진행 중", "done": "끝남", "hold": "보류"},
    "priority": {"low": "낮음", "normal": "일반", "high": "중요", "urgent": "매우 중요"},
    "due_basis": {"user": "사용자 지정", "source": "원문 명시", "rule": "반복 규칙", "unknown": "출처 미확인"},
    "estimated": {True: "예", False: "아니요"},
}
# 영역 노트 속성 값의 한국어 표시
AREA_VALUE_KO = {"kind": {"org": "소속(회사·단체)", "topic": "주제"}, "state": {"active": "지금", "past": "지난 소속"}}
_EMBED = re.compile(r"!\[\[[^\]\n]{0,600}\]\]")


def _plain(text: str) -> str:
    """요약에서 첨부 임베드는 빼고 [[링크|이름]]은 이름만 남긴다."""
    text = _EMBED.sub("", text)
    text = _WIKI.sub(lambda m: (m.group(4) or m.group(2)).strip(), text)
    text = re.sub(r"(?m)^\s*(?:[-*+]|\d+\.)\s+", "", text)  # 목록 기호
    text = re.sub(r"[#>*`]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _around(text: str, words: list[str], size: int = 140) -> str:
    """긴 줄은 검색어가 처음 나온 자리 언저리만 남긴다."""
    at = min((p for p in (text.lower().find(w) for w in words) if p >= 0), default=0)
    start = at - 12 if at > 30 else 0
    return ("…" if start else "") + text[start:start + size]


def _spot(section: str) -> str:
    """노트 주소 뒤에 붙일 섹션 자리."""
    return f"#{quote(md_anchor(section))}" if section else ""


def _marked(text: str, words: list[str]) -> str:
    """검색어를 칠한 글(HTML)."""
    if not words:
        return html.escape(text)
    pat = re.compile("|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)), re.IGNORECASE)
    out, at = [], 0
    for m in pat.finditer(text):
        out += [html.escape(text[at:m.start()]), f"<mark>{html.escape(m.group())}</mark>"]
        at = m.end()
    return "".join(out) + html.escape(text[at:])


def _josa(name: str) -> str:
    """이름 뒤의 이/가. 한글이 아니면 '가'(Claude가, ChatGPT가)."""
    c = ord(name[-1]) - 0xAC00 if name else -1
    return "이" if 0 <= c < 11172 and c % 28 else "가"


def _when(v: str) -> str:
    return str(v)[:16].replace("T", " ")


def _day(v: str) -> str:
    v = str(v or "")
    return f"{int(v[5:7])}월 {int(v[8:10])}일" if re.match(r"\d{4}-\d\d-\d\d", v) else ""


def _links(md: str) -> str:
    def rep(m: re.Match) -> str:
        if m.group(1):  # ![[첨부]] 는 아직 보여 주지 않는다
            return f"*(첨부: {m.group(2).strip()})*"
        target, label = m.group(2).strip(), (m.group(4) or m.group(2)).strip()
        return f"[{label}](/notes/open?title={quote(target)})"

    return _WIKI.sub(rep, md)


def _secret_name(title: str) -> str:
    name = title.strip().removeprefix("[[").removesuffix("]]").split("|", 1)[0].split("#", 1)[0]
    return name.removesuffix(".md").rsplit("/", 1)[-1].strip()


_SECRET_PROPS = {"added": "넣은 때", "source": "넣은 곳", "aliases": "다른 이름", "customer": "고객사", "project": "프로젝트"}


def _secret_values(props: dict) -> str:
    """비밀 노트의 속성. 값마다 한 줄씩 복사 버튼을 달고, 이름은 한글로 보여 준다."""
    esc, out = html.escape, []
    for k, v in props.items():
        k, vals = str(k), [str(x) for x in (v if isinstance(v, list) else [v]) if x not in (None, "")]
        if k == "type" or not vals:
            continue
        kind = k.removeprefix(OLD)
        if kind not in KIND_LABEL:
            out.append(f'<dt>{esc(_SECRET_PROPS.get(k, k))}</dt><dd class="plain">{esc(", ".join(vals))}</dd>')
            continue
        old = k != kind
        name = ("옛 " if old else "") + KIND_LABEL[kind]
        rows = "".join(f'<div class="sv{" old" if old else ""}"><code>{esc(x)}</code><button type="button" class="gh" '
                       f'data-shcopy="{esc(x)}" aria-label="{esc(name)} 복사">복사</button></div>' for x in vals)
        out.append(f"<dt>{esc(name)}</dt><dd>{rows}</dd>")
    return "".join(out)


def _secret_url(title: str) -> str:
    """비밀 노트 주소. 제목 대신 제목에서 만든 열쇠를 쓴다."""
    return f"/notes/secret?k={title_key('secret:' + _secret_name(title).lower())}"


_EMBED_RE = re.compile(r"!\[\[([^\]|#^]+)")  # 본문에 끼운 파일 이름(공개 링크 그림 허용 목록)
_A_OPEN = re.compile(r'<a href="/notes/open\?title=([^"#]+)((?:#[^"]*)?)">')


def _mark_links(rendered: str, kind) -> str:
    """노트 링크에 종류 표시: 비밀 노트(자물쇠), 아직 없는 노트(점선)."""
    href = getattr(kind, "href", None)

    def rep(m: re.Match) -> str:
        title = unquote(html.unescape(m.group(1)))
        k = kind(title)
        # 있는 노트·비밀 노트는 제목 대신 번호(열쇠) 주소로 바로 잇는다. 없는 노트만 제목 주소로 남는다.
        url = href(title, k) if href else None
        if k == "secret":
            return f'<a class="lk-secret" href="{url or "/notes/open?title=" + m.group(1)}">{I_LOCK}'
        if k == "missing":
            return f'<a class="lk-missing" title="아직 없는 노트" href="/notes/open?title={m.group(1)}{m.group(2)}">'
        return f'<a href="{url}{m.group(2)}">' if url else m.group(0)

    return _A_OPEN.sub(rep, rendered)


_HEAD = re.compile(r"<h([1-4])>(.*?)</h\1>", re.DOTALL)


def _outline(rendered: str) -> tuple[str, list[tuple[int, str, str]]]:
    toc: list[tuple[int, str, str]] = []

    def rep(m: re.Match) -> str:
        hid = f"h{len(toc) + 1}"
        text = re.sub(r"<[^>]+>", "", m.group(2))
        toc.append((int(m.group(1)), hid, text))
        slug = html.escape(md_anchor(html.unescape(text)), quote=True)
        # [[노트#제목]] 링크가 찾아올 수 있게 제목 글자로 된 표시도 둔다
        return f'<h{m.group(1)} id="{hid}"><span class="anc" id="{slug}"></span>{m.group(2)}</h{m.group(1)}>'

    return _HEAD.sub(rep, rendered), toc


def _status_ko(st: str | None, needs: bool) -> str:
    """상태 표시 글자. AI가 묻는 곳이 있으면 그것을, 아니면 검증 전(draft)은 따로 적지 않는다(승인을 기다리는 것이 아니다)."""
    if needs:
        return "AI 보정 필요"
    return "" if st == "draft" else STATUS_KO.get(st or "", "")


def _pill_status(st: str | None, needs: bool) -> str:
    label = _status_ko(st, needs)
    return f'<span class="pill {"draft" if needs else html.escape(st or "")}">{label}</span>' if label else ""


def _json_attr(data) -> str:
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _stamp(page: str) -> str:
    """스크립트·스타일 주소에 내용 해시(?v=)를 붙인다. 배포 직후 새 화면이 브라우저·프록시에 남은 옛 스크립트를
    불러와 버튼이 반응하지 않는 일을 막는다."""
    for url, ver in _versions().items():
        page = page.replace(f'src="{url}"', f'src="{url}?v={ver}"').replace(f'href="{url}"', f'href="{url}?v={ver}"')
    return page


@lru_cache(maxsize=1)
def _versions() -> dict[str, str]:
    files = {"/notes/app.js": APP_JS.encode(), "/notes/viewer.js": VIEWER_JS.encode(), "/notes/push.js": PUSH_JS.encode(),
             **{f"/notes/static/{n}": (STATIC / n).read_bytes() for n in EDITOR_FILES}}
    return {u: hashlib.sha256(b).hexdigest()[:10] for u, b in files.items()}


class Viewer:
    def __init__(self, review: ReviewApp):
        self.r = review
        review.shell = self
        self._gcache: dict[int, tuple[tuple, dict]] = {}
        self._glock = threading.Lock()
        self._share_pw_miss: dict[tuple[str, str], deque] = {}  # 공개 링크 비밀번호 틀림(링크, IP)
        self._share_miss: dict[str, deque] = {}  # 공개 링크 잘못된 주소 시도(주소 맞히기 막기)

    # --- 공통 ---
    def _space_label(self, user) -> str:
        return user.space or self.r.spaces.default

    def _secret_root(self, user) -> Path | None:
        root = self.r.spaces.paths(user.space).private
        return root if root is not None and root.is_dir() else None

    def _secret_stems(self, user) -> set[str]:
        root = self._secret_root(user)
        if root is None:
            return set()
        return {p.stem.lower() for p in root.rglob("*.md")
                if not any(part.startswith(".") for part in p.relative_to(root).parts)}

    def _secret_search(self, user, q: str, limit: int = 20) -> list[dict]:
        """사람 화면 전용 비밀 노트 검색. 색인을 쓰지 않고 비밀 노트 폴더를 그때그때 훑는다(MCP 검색과 길이 다르다).
        이름·본문·값으로 찾되, 돌려주는 줄의 값은 가린다. 검토자(사람) 계정의 자기 공간만."""
        if not getattr(user, "reviewer", False):
            return []
        root = self._secret_root(user)
        words = [w for w in q.lower().split() if w]
        if root is None or not words:
            return []
        from ..masking.mask import DICT_KINDS, TOKEN, Masker
        from ..masking.private import EXCLUDE, OLD, _vals

        out = []
        for p in sorted(root.rglob("*.md")):
            if any(part.startswith(".") for part in p.relative_to(root).parts) or p.stem == EXCLUDE:
                continue
            try:
                props, body = _split(p.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
            values = [(k, str(v)) for k in DICT_KINDS for v in [*_vals(props, k), *_vals(props, OLD + k)]]
            hay = "\n".join([p.stem, body, *(v for _, v in values)]).lower()
            if not all(w in hay for w in words):
                continue

            def hide(line: str) -> str:
                for _, v in sorted(values, key=lambda kv: -len(kv[1])):
                    if len(v) >= 2:
                        line = re.sub(re.escape(v), "●●●", line, flags=re.IGNORECASE)
                return TOKEN.sub("●●●", Masker([]).mask(line))

            hits = []
            for ln in body.splitlines():
                if ln.strip() and any(w in ln.lower() for w in words):
                    hits.append(re.sub(r"^[-*]\s+", "", hide(ln.strip())).replace("`", "")[:160])
                if len(hits) >= 2:
                    break
            kinds = sorted({k for k, v in values if any(w in v.lower() for w in words)})
            if not hits and kinds:
                hits.append("값: " + ", ".join(kinds) + " ●●●")
            logic = props.get("type") == "logic"
            out.append({"title": p.stem, "url": _secret_url(p.stem), "kind": "핵심 로직" if logic else "접속 정보",
                        "hits": hits, "score": (words[0] in p.stem.lower()) * 2 + len(hits)})
        out.sort(key=lambda r: (-r["score"], r["title"]))
        return out[:limit]

    def _secret_by_key(self, user, key: str) -> Path | None:
        """열쇠(_secret_url)로 비밀 노트 찾기."""
        root = self._secret_root(user)
        if root is None or not key:
            return None
        for p in sorted(root.rglob("*.md")):
            if _secret_url(p.stem).endswith("k=" + key):
                return self._secret_file(user, p.stem)
        return None

    def _secret_file(self, user, title: str) -> Path | None:
        """그 회원 공간의 비밀 노트 폴더에서 제목이 같은 .md를 찾는다. 폴더 밖·숨김 파일은 보지 않는다."""
        root = self._secret_root(user)
        if root is None:
            return None
        name = title.strip().removeprefix("[[").removesuffix("]]").split("|", 1)[0].split("#", 1)[0]
        name = name.removesuffix(".md").rsplit("/", 1)[-1].strip()
        if not name or name.startswith("."):
            return None
        base = root.resolve()
        for p in sorted(root.rglob("*.md")):
            rel = p.relative_to(root)
            if p.stem != name or any(part.startswith(".") for part in rel.parts):
                continue
            full = p.resolve()
            if base in full.parents and full.is_file():
                return full
        return None

    def _attachments(self, vault, refresh: bool = False) -> dict[str, Path]:
        """볼트 안 그림 파일: 이름(소문자)·볼트 기준 경로 → 파일. 비밀 폴더와 .으로 시작하는 폴더는 뺀다."""
        key = (id(vault), "att")
        hit = self._gcache.get(key)  # type: ignore[call-overload]
        if hit and not refresh and hit[0] == vault.index.version():
            return hit[1]
        root = vault.root
        found: dict[str, Path] = {}
        for f in root.rglob("*"):
            rel = f.relative_to(root)
            if (rel.parts[0] in SEALED_FOLDERS or any(p.startswith(".") for p in rel.parts)
                    or f.suffix.lower().lstrip(".") not in IMAGE_EXT or not f.is_file()):
                continue
            found.setdefault(f.name.lower(), f)
            found[rel.as_posix().lower()] = f
        self._gcache[key] = (vault.index.version(), found)  # type: ignore[index]
        return found

    def _attachment(self, vault, name: str) -> Path | None:
        name = name.strip().lstrip("/").lower()
        for refresh in (False, True):
            f = self._attachments(vault, refresh).get(name) or self._attachments(vault).get(name.rsplit("/", 1)[-1])
            if f:
                return f
        return None

    def _embed_fn(self, user, vault, kind):
        """![[...]] 끼워 넣기: 그림은 그림으로, 노트는 내용(또는 그 제목 부분)으로. 비밀·없는 노트는 링크만."""
        def embed(target: str, heading: str, size: str, depth: int) -> str | None:
            name = target.rsplit("/", 1)[-1]
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in IMAGE_EXT:
                if not self._attachment(vault, target):
                    return f'<span class="emb-miss">그림을 찾을 수 없어요: {html.escape(target)}</span>'
                w = re.match(r"(\d{1,4})(?:x\d{1,4})?$", size)
                return (f'<img class="emb-img" src="/notes/file?name={quote(target)}" alt="{html.escape(name)}" '
                        f'loading="lazy"{f' width="{w.group(1)}"' if w else ""}>')
            if (ext and ext != "md") or depth >= 2 or not target:
                return None
            target_ = target.removesuffix(".md")
            if kind(target_):  # 비밀·없는 노트
                return None
            path = vault.index.path_of(target_)
            if not path:
                return None
            try:
                data = vault.read(path)
            except NoteError:
                return None
            if data.get("sealed"):
                return None
            body = data["body"] if not heading else section(data["body"], heading)
            if body is None:
                return None
            inner = md_render(body, embed, depth + 1)
            label = html.escape(data["title"]) + (f" › {html.escape(heading.lstrip('^'))}" if heading else "")
            return (f'<div class="embed"><a class="eh" href="{note_url(vault, path)}">{label}</a>'
                    f'<div class="eb">{inner}</div></div>')

        return embed

    async def file(self, request: Request) -> Response:
        """본문에 끼워 넣은 그림 파일. 로그인한 사람의 공간 볼트에서만 찾는다."""
        user = self.r._user(request)
        if not user:
            return Response("login required", status_code=401)
        vault = self.r.vault_for(user)
        f = self._attachment(vault, request.query_params.get("name", ""))
        if not f:
            return Response("not found", status_code=404)
        try:
            with f.open("rb") as fh:
                mt = magic_mime(fh.read(16))
        except OSError:
            mt = None
        if not mt:  # 이름만 그림인 파일(HTML 등)은 내보내지 않는다
            return Response("not an image", status_code=415)
        return FileResponse(f, media_type=mt, headers={
            "Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox", "Referrer-Policy": "no-referrer",
            "Cross-Origin-Resource-Policy": "same-origin"})

    # --- 노트 보기와 승인 화면이 같이 쓰는 노트 표시 ---
    @staticmethod
    def no_html(number) -> str:
        """제목 앞 노트 번호."""
        return (f'<span class="nno" title="노트 번호: AI에게 이 번호로 말할 수 있어요">#{html.escape(str(number))}</span> '
                if number else "")

    @staticmethod
    def kind_name(props_d: dict) -> str:
        typ = str(props_d.get("type") or "")
        return label_of(typ, str(props_d.get("form") or "")) or KIND_KO.get(typ, typ)

    def body_html(self, user, vault, body: str, kind) -> tuple[str, list[tuple[int, str, str]]]:
        """본문 HTML과 목차."""
        return _outline(_mark_links(md_render(body, self._embed_fn(user, vault, kind)), kind))

    @staticmethod
    def props_html(props_d: dict, kind) -> str:
        """속성 표의 줄들(한국어 이름, 누를 수 있는 링크)."""
        is_task = props_d.get("type") == "task"

        def _val(k, v):
            if is_task and k in TASK_VALUE_KO:
                v = TASK_VALUE_KO[k].get(v, v)
            if props_d.get("type") == "area" and k in AREA_VALUE_KO:
                v = AREA_VALUE_KO[k].get(v, v)
            if k in ("number", "repeat_next"):
                v = f"#{v}"
            if k == "repeat":
                v = rule_ko(v)
            if k == "form":
                v = FORM_LABELS.get(str(v), v)
            return ", ".join(map(str, v)) if isinstance(v, list) else str(v)

        props = "".join(
            f"<dt>{html.escape(PROP_KO.get(k, k))}</dt><dd>{_links(html.escape(_val(k, as_links(v) if k == "related" else v)))}</dd>"
            for k, v in props_d.items() if k not in ("type", "status", "repeat_day")
        )
        # 속성 값 안의 [[링크]]도 누를 수 있게: 이스케이프한 뒤 마크다운 링크 대신 a 태그로 바꾼다
        props = re.sub(r"\[([^\]]+)\]\((/notes/open\?title=[^)]+)\)", r'<a href="\2">\1</a>', props)
        return _mark_links(props, kind)

    def _link_kind(self, user, vault):
        titles = vault.index.titles()
        secrets: set[str] | None = None

        def kind(title: str) -> str:
            nonlocal secrets
            p = titles.get(title.strip().lower())
            if p and p.split("/", 1)[0] not in SEALED_FOLDERS:
                return ""
            if secrets is None:
                secrets = self._secret_stems(user)
            name = title.strip().rsplit("/", 1)[-1].removesuffix(".md").lower()
            return "secret" if name in secrets else "missing"

        def href(title: str, k: str) -> str | None:
            if k == "secret":
                return _secret_url(title)
            p = titles.get(title.strip().lower())
            return note_url(vault, p) if p else None

        kind.href = href  # type: ignore[attr-defined]
        return kind

    @staticmethod
    def _mode(request: Request) -> str:
        """지금 모드(personal·work). 버튼을 누르면 주소의 mode로 오고, 그다음은 쿠키에 남은 값. 처음엔 업무."""
        for m in (request.query_params.get("mode"), request.cookies.get(MODE_COOKIE)):
            if m in MODES:
                return m
        return "work"

    @staticmethod
    def _mode_of(vault, path: str) -> str:
        return "personal" if vault.areas().is_personal(path) else "work"

    def _in_mode(self, vault, mode: str, rows: list[dict]) -> list[dict]:
        return [r for r in rows if self._mode_of(vault, r["path"]) == mode]

    def _tree(self, vault, mode: str, current: str = "", folder: str = "", home: bool = False) -> str:
        """왼쪽 목록: 개인 | 업무 버튼, 묶는 기준 버튼, 그 기준으로 묶은 노트."""
        if mode == "personal":
            views = self._personal_groupings(vault, current)
        else:
            views = [("f", "폴더", self._folders(vault, current, folder)), *self._groupings(vault, current)]
        switch = "".join(f'<a href="/notes?mode={k}" data-key="Alt+{i}"{" class=on aria-current=true" if k == mode else ""}>{v}</a>'
                         for i, (k, v) in enumerate(MODES.items(), 1))
        radios = "".join(f'<input type="radio" name="tv" id="tv-{k}" class="tvr"{" checked" if i == 0 else ""}>'
                         for i, (k, _, _) in enumerate(views))
        labels = "".join(f'<label for="tv-{k}" data-key="Ctrl+Alt+{k.upper()}">{lbl}</label>' for k, lbl, _ in views)
        panels = "".join(f'<div class="tp tp-{k}">{inner}</div>' for k, _, inner in views)
        return (f'<nav aria-label="노트 목록" class="tree{" home" if home else ""}" data-mode="{mode}">'
                f'<div class="mode" role="group" aria-label="개인·업무">{switch}</div>'
                f'<a class="tosec" href="/collect/secret"><span>{I_LOCK} 비밀 작업실</span></a>{radios}'
                f'<div class="tswitch" role="group" aria-label="묶는 기준">{labels}</div>{panels}'
                '<p class="note">자물쇠 링크는 비밀 노트예요. 누르면 열리고, 기기에 사본은 남지 않아요.</p></nav>')

    def _folders(self, vault, current: str, folder: str) -> str:
        """폴더 트리(업무). 지금 보는 노트(또는 폴더)가 든 폴더만 펼친다."""
        items = [it for it in self._in_mode(vault, "work", vault.index.list()) if _in_tree(it, current)]
        root: dict = {}
        for it in items:
            parts = it["path"].split("/")
            node = root
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node.setdefault("", []).append(it)

        def count(node: dict) -> int:
            return len(node.get("", [])) + sum(count(v) for k, v in node.items() if k)

        def render(node: dict, prefix: str, depth: int) -> str:
            out = []
            for name in sorted(k for k in node if k):
                path = f"{prefix}{name}"
                label = FOLDER_KO.get(name, name) if depth == 0 else name
                is_open = current.startswith(path + "/") or folder == path or (folder and folder.startswith(path + "/"))
                out.append(f'<details{" open" if is_open else ""}><summary><span>{html.escape(label)}</span>'
                           f'<span class="n">{count(node[name])}</span></summary>'
                           + render(node[name], path + "/", depth + 1) + "</details>")
            for it in sorted(node.get("", []), key=lambda x: x["title"]):
                cur = ' class="cur" aria-current="page"' if it["path"] == current else ""
                out.append(f'<a{cur} href="{note_url(vault, it["path"])}">{html.escape(it["title"])}</a>')
            return "".join(out)

        order = {f: i for i, (f, _) in enumerate(FOLDERS)}
        top = {k: root[k] for k in sorted((k for k in root if k), key=lambda k: (order.get(k, 99), k))}
        body = ""
        for name, node in top.items():
            body += render({name: node}, "", 0)
        if root.get(""):
            body += render({"": root[""]}, "", 0)
        return body or "<p class=empty>노트가 없습니다.</p>"

    @staticmethod
    def _groups(vault, current: str, pairs: list[tuple[str, list[dict]]], rest: list[dict] = (), rest_label: str = "",
                key=lambda x: x["title"], newest: bool = False) -> str:
        """묶음 이름과 노트 목록 → 접었다 펴는 목록. 지금 보는 노트가 든 묶음만 펼친다."""
        out = []
        for label, items, cls in [*((la, it, "") for la, it in pairs), *([(rest_label, rest, ' class="rest"')] if rest else [])]:
            links = "".join(
                f'<a{" class=cur aria-current=page" if it["path"] == current else ""} href="{note_url(vault, it["path"])}">'
                f'{html.escape(it["title"])}</a>' for it in sorted(items, key=key, reverse=newest))
            is_open = any(i["path"] == current for i in items)
            out.append(f'<details{cls}{" open" if is_open else ""}><summary><span>{html.escape(label)}</span>'
                       f'<span class="n">{len(items)}</span></summary>{links}</details>')
        return "".join(out) or '<p class="empty">아직 없어요.</p>'

    def _personal_groupings(self, vault, current: str) -> list[tuple[str, str, str]]:
        """개인 노트를 묶는 기준: 날짜(달), 종류(다섯 가지), 주제(묶음 노트나 영역), 사람."""
        rows = [r for r in self._in_mode(vault, "personal", vault.index.link_rows()) if _in_tree(r, current)]
        view = vault.areas()
        months: dict[str, list[dict]] = {}
        kinds: dict[str, list[dict]] = {}
        topics: dict[str, list[dict]] = {}
        people: dict[str, list[dict]] = {}
        persons = {r["title"].lower(): r["title"] for r in rows if r["type"] == "person"}
        no_topic: list[dict] = []
        for r in rows:
            kinds.setdefault(TYPE_KIND.get(r["type"] or "", MORE_KIND), []).append(r)
            if r["type"] == "area":
                continue  # 영역 노트는 분류 자체라 날짜·주제·사람으로 묶지 않는다
            months.setdefault(r["date"][:7], []).append(r)
            area = view.area_of(r["path"])
            topic = [r["title"]] if r["type"] in ("group", "project") else r["project"]
            if not topic and area and (n := view.node(area)) and n.parent:
                topic = [area]
            for t in dict.fromkeys(topic):
                topics.setdefault(t, []).append(r)
            if not topic:
                no_topic.append(r)
            who = [persons.get(p.lower(), p) for p in r["people"]] + [persons[x.lower()] for x in r["links"] if x.lower() in persons]
            for p in dict.fromkeys(([r["title"]] if r["type"] == "person" else []) + who):
                people.setdefault(p, []).append(r)

        def month(k: str) -> str:
            return f"{k[:4]}년 {int(k[5:7])}월" if re.fullmatch(r"\d{4}-\d{2}", k) else "날짜 없음"

        def g(pairs, **kw):
            return self._groups(vault, current, pairs, **kw)

        return [("d", "날짜", g([(month(k), v) for k, v in sorted(months.items(), reverse=True)],
                               key=lambda x: (x["date"], x["title"]), newest=True)),
                ("t", "종류", g([(k, kinds[k]) for k in (*KINDS, MORE_KIND) if k in kinds])),
                ("s", "주제", g(sorted(topics.items()), rest=no_topic, rest_label="주제 없음")),
                ("u", "사람", g(sorted(people.items())))]

    def _groupings(self, vault, current: str) -> list[tuple[str, str, str]]:
        """업무 노트를 폴더 말고 다른 기준으로 묶은 목록: 종류(type), 고객사, 프로젝트."""
        rows = [r for r in self._in_mode(vault, "work", vault.index.link_rows()) if _in_tree(r, current)]

        order = {k: i for i, k in enumerate(KIND_KO)}
        by_type: dict[str, list[dict]] = {}
        for r in rows:
            by_type.setdefault(r["type"] or "", []).append(r)
        types = [(KIND_KO.get(k, k or "종류 없음"), v) for k, v in sorted(by_type.items(), key=lambda kv: (order.get(kv[0], 99), kv[0]))]

        def by_link(key: str, own_type: str) -> str:
            g: dict[str, list[dict]] = {}
            names: dict[str, str] = {}
            rest = []
            for r in rows:
                targets = list(r[key])
                if r["type"] == own_type:
                    targets.append(r["title"])
                if not targets and (r["type"] or "") in BELONGS[key]:
                    rest.append(r)
                for t in dict.fromkeys(x.strip() for x in targets if x.strip()):
                    g.setdefault(t.lower(), []).append(r)
                    names.setdefault(t.lower(), t)
            pairs = [(names[k], v) for k, v in sorted(g.items(), key=lambda kv: kv[0])]
            return self._groups(vault, current, pairs, rest, "지정 안 됨")

        return [("t", "종류", self._groups(vault, current, types)), ("c", "고객사", by_link("customer", "customer")),
                ("p", "프로젝트", by_link("project", "project"))]

    def _counts(self, vault) -> dict[str, int]:
        """폴더별 업무 노트 수. 정리된 수집함 노트는 세지 않는다."""
        out = dict.fromkeys(FOLDER_KO, 0)
        for it in self._in_mode(vault, "work", vault.index.list()):
            top = it["path"].split("/", 1)[0]
            if top in out and not _tucked(it):
                out[top] += 1
        return out

    def _kind_chips(self, vault, on: str = "") -> str:
        """개인 노트의 종류별 건수 버튼."""
        n: dict[str, int] = {}
        for it in self._in_mode(vault, "personal", vault.index.list()):
            if not _tucked(it):
                k = TYPE_KIND.get(it["type"] or "", MORE_KIND)
                n[k] = n.get(k, 0) + 1
        return (f'<div class="chips"><a{"" if on else " class=on"} href="/notes?mode=personal">전체</a>' + "".join(
            f'<a{" class=on" if k == on else ""} href="/notes/folder?k={quote(k)}">{k} {n[k]}</a>'
            for k in KINDS if n.get(k)) + "</div>")

    @staticmethod
    def _orig_url(vault, path: str) -> str:
        """노트 자체의 주소. 병합된 수집함 노트는 그냥 열면 합친 노트로 넘어가므로 원본 표시를 붙인다."""
        return note_url(vault, path) + ("?orig=1" if vault.merged_into(path) else "")

    @staticmethod
    def _note_label(vault, path: str) -> str:
        no = (vault.index.get_meta(path) or {}).get("number")
        return (f"#{no} " if no else "") + path.rsplit("/", 1)[-1].removesuffix(".md")

    def _card(self, d: dict, vault, words: list[str] | None = None) -> str:
        """words를 주면 검색 결과 카드: 검색어를 칠하고, 요약 대신 맞는 대목을 보이고, 누르면 그 자리로 간다."""
        kind = KIND_KO.get(d.get("type") or "", "")
        folder = FOLDER_KO.get(d["path"].split("/", 1)[0], "")
        topic = ""
        if self._mode_of(vault, d["path"]) == "personal":
            k, view = TYPE_KIND.get(d.get("type") or "", ""), vault.areas()
            kind = kind if kind in ("", k) or k == "할 일·일정" else f"{k} · {kind}" if k else kind
            topic = view.path_of(view.area_of(d["path"])).partition("/")[2]
        tiny = " · ".join(x for x in (f"#{d['number']}" if d.get("number") else "", kind or folder, topic,
                                      _day(d.get("updated") or "")) if x)
        into = vault.merged_into(d["path"]) if d.get("status") in ("merged", "outdated") else []
        if into:
            more = f" 외 {len(into) - 1}건" if len(into) > 1 else ""
            tiny = f"→ {self._note_label(vault, into[0])}{more} · {tiny}"
        found = words is not None and _plain(d.get("passage") or "")
        psg = (f'<div class="psg">' + (f'<small>{html.escape(d["section"])}</small>' if d["section"] else "")
               + _marked(_around(found, words, 180), words) + "</div>") if found else ""
        return (f'<a class="card" href="{note_url(vault, d["path"])}{_spot(d["section"]) if found else ""}"><div class="row">'
                f'<b>{_marked(d["title"], words or [])}</b>{_pill_status(d.get("status"), vault.needs_approval(d["path"]))}</div>'
                + psg
                + (f'<div class="sm">{html.escape(_plain(d.get("summary") or "")[:140])}</div>' if not psg and _plain(d.get("summary") or "") else "")
                + (f'<div class="tiny">{html.escape(tiny)}</div>' if tiny else "") + "</a>")

    @staticmethod
    def _avatar(user, cls: str = "avatar") -> str:
        """프로필 사진이 있으면 사진, 없으면 아이디 첫 글자 동그라미(안쪽 내용만)."""
        if user.avatar:
            return f'<img src="/notes/avatar?v={user.avatar}" alt="">'
        return html.escape(user.display[:1].upper())

    def _user_menu(self, user, sid: str) -> str:
        """프로필 동그라미를 누르면 여는 작은 창: 계정 정보, 설정, (관리), 로그아웃. 로그아웃은 이 안에서만 누른다."""
        e = html.escape
        grade = {"read": "읽기", "draft": "초안 쓰기", "full": "전체"}.get(user.grade, user.grade)
        roles = [f"AI 연결 {e({'read': '읽기', 'draft': '초안 쓰기', 'full': '전체'}.get(user.mcp_grade, user.mcp_grade))}"]
        if user.reviewer:
            roles.insert(0, "검토자")
        if getattr(user, "admin", False):
            roles.insert(0, "관리자")
        admin = (f'<a href="/admin">{I_USERS}사이트 관리</a>' if getattr(user, "admin", False) else "")
        return (f'<details class="umenu"><summary class="avatar" aria-label="내 계정 메뉴" title="{e(user.display)}" '
                f'data-key="Alt+Comma">{self._avatar(user)}</summary>'
                f'<div class="upop" role="menu"><div class="uinfo"><span class="avatar big">{self._avatar(user)}</span>'
                f'<div><b>{e(user.display)}</b>{f"<small>@{e(user.username)}</small>" if user.nickname else ""}<small>공간 {e(self._space_label(user))} · 권한 {e(grade)}</small>'
                f'<small>{" · ".join(roles)}</small></div></div>'
                f'<a href="/notes/settings">{I_GEAR}설정</a><a href="/notes/lint">{I_CHECK}볼트 점검</a>'
                f'<a href="/collect/secret">{I_LOCK_L}비밀 작업실</a><a href="/notes/trash">{I_TRASH}휴지통</a>{admin}'
                f'<form method="post" action="/review/logout"><input type="hidden" name="csrf" value="{_csrf(sid)}">'
                f'<button class="out">{I_OUT}로그아웃</button></form></div></details>')

    def _shell(self, request: Request, user, title: str, main: str, *, tab: str = "notes", left: str = "",
               right: str = "", mhead: str = "", status: int = 200, keep_copy: bool = True,
               wrap: bool = True, mode: str = "") -> HTMLResponse:
        sid = request.cookies.get(COOKIE, "")
        vault = self.r.vault_for(user)
        try:
            drafts = len(vault.ask_groups()) + len(vault.pending_proposals()) + len(vault.area_requests.pending())
        except Exception:  # noqa: BLE001 - 숫자 하나 때문에 화면이 죽지 않게
            drafts = 0
        badge = f'<span class="badge">{drafts}</span>' if drafts else ""
        push = getattr(self.r, "push", None)
        try:
            unread = push.unread(user.space or self.r.spaces.default, user.username) if push else 0
        except Exception:  # noqa: BLE001
            unread = 0
        try:  # 확인을 기다리는 수집물도 챙길 일이다
            unread += sum(1 for m in vault.index.list(folder=INBOX) if m["status"] == CHECK)
        except Exception:  # noqa: BLE001
            pass
        bell = (f'<a class="bell{" on" if tab == "alerts" else ""}" href="/alerts" data-key="Alt+A" aria-label="알림 {unread}건">{I_BELL}'
                + (f'<span class="badge">{unread}</span>' if unread else "") + "</a>") if push else ""
        q = html.escape(request.query_params.get("q", "")) if tab in ("notes", "search") else ""
        umenu = self._user_menu(user, sid)
        top = (f'<header class="top"><a class="brand" href="/notes">{ICON}<span>NeuroNote</span></a>'
               f'<span class="chip">{html.escape(self._space_label(user))}</span>'
               f'<form class="search" role="search" method="get" action="/notes">{I_SEARCH}'
               f'<input id="tq" class="si" type="search" name="q" value="{q}" placeholder="노트 검색" aria-label="노트 검색" data-key="Ctrl+K"></form>'
               f'<nav class="topnav" aria-label="메뉴"><a href="/notes" data-key="Alt+N"{" class=on" if tab in ("notes", "search") else ""}>노트</a>'
               f'<a href="/notes/graph" data-key="Alt+G"{" class=on" if tab == "graph" else ""}>그래프</a><a href="/schedule" data-key="Alt+S"{" class=on" if tab == "schedule" else ""}>일정</a>'
               f'<a href="/review" data-key="Alt+R"{" class=on" if tab == "review" else ""}>승인{badge}</a>'
               + f'{bell}'
               f'<a class="newbtn" href="/collect" data-key="Ctrl+Space">{I_PLUS}새로 넣기</a>'
               f'{umenu}</nav></header>')
        mh = mhead or (f'<header class="mhead"><a href="/notes" aria-label="노트 첫 화면">{ICON}</a>'
                       f'<div class="mt"><b>NeuroNote</b></div><span class="chip">{html.escape(self._space_label(user))}</span>'
                       + f'{bell}'
                       f'<a class="ib newm" href="/collect" aria-label="새로 넣기">{I_PLUS}</a>'
                       f'{umenu}</header>')

        def t(key: str, href: str, icon: str, label: str) -> str:
            on = ' class="on" aria-current="page"' if tab == key else ""
            return f'<a{on} href="{href}">{icon}{label}</a>'

        tabs = ('<nav class="tabs" aria-label="주 메뉴">' + t("notes", "/notes", I_FOLDER, "노트")
                + t("search", "/notes?s=1", I_SEARCH, "검색") + t("graph", "/notes/graph", I_GRAPH, "그래프")
                + t("schedule", "/schedule", I_CAL, "일정") + t("review", "/review", I_CHECK, f"승인{' ' + str(drafts) if drafts else ''}")
                + "</nav>")
        inner = f"{left}<main>{main}</main>{right}" if wrap else main
        body = f'{top}{mh}<div class="wrap">{inner}</div>{tabs}' if wrap else f"{top}{mh}{inner}{tabs}"
        page = (f'<!doctype html><html lang="ko"><head><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
                f'<title>{html.escape(title)}</title>{APP_HEAD}<style>{CSS}</style></head><body>{body}</body></html>')
        headers = {
            "X-Frame-Options": "DENY", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'self' 'unsafe-inline'; form-action 'self'; "
            "script-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'self'; img-src 'self' blob: data:",
        }
        if keep_copy and status == 200:
            headers["X-Note-Page"] = "1"  # 기기 사본으로 남겨도 되는 화면
        resp = HTMLResponse(_stamp(page), status_code=status, headers=headers)
        if mode and request.cookies.get(MODE_COOKIE) != mode:
            resp.set_cookie(MODE_COOKIE, mode, max_age=400 * 86400, path="/notes", httponly=True,
                            secure=self.r.secure, samesite="lax")
        return resp

    def _respond(self, title: str, body: str, user, request: Request, status: int = 200) -> Response:
        """간단한 안내 화면(오류·없는 노트)."""
        return self._shell(request, user, title, f'<div class="inner">{body}</div>', status=status)

    async def find(self, request: Request) -> Response:
        """검색창 미리보기(5건). 비밀 노트는 넣지 않는다: 치는 동안 제목이 화면에 드러나지 않게 검색 결과 화면에서만 보인다."""
        headers = {"Cache-Control": "no-store"}
        user = self.r._user(request)
        if not user:
            return JSONResponse({"error": "login"}, status_code=401, headers=headers)
        vault = self.r.vault_for(user)
        vault.maybe_sync()
        q = request.query_params.get("q", "").strip()[:200]
        mode, view = self._mode(request), vault.areas()
        # 지금 모드의 노트를 먼저, 다른 모드의 노트는 뒤에 그 이름을 붙여 보인다
        total, found, words = vault.index.peek(q, last=lambda p: view.is_personal(p) != (mode == "personal")) if q else (0, [], [])
        near = []
        if q and (total < 5 or found[0][0].partial):
            near = vault.near(q, [h for h, _ in found])
            if near and found and found[0][0].partial:
                total, found = 0, []  # 일부 낱말만 맞은 노트보다 뜻이 비슷한 노트가 낫다
            total += len(near)
            near.sort(key=lambda h: view.is_personal(h.path) != (mode == "personal"))
        items = []
        for h, line in [*found, *((h, h.passage) for h in near)][:5]:
            kind = KIND_KO.get(h.type or "", "") or FOLDER_KO.get(h.path.split("/", 1)[0], "")
            other = self._mode_of(vault, h.path)
            other = "" if other == mode else MODES[other]
            items.append({"title": h.title, "url": note_url(vault, h.path) + _spot(h.section), "meaning": h.meaning,
                          "line": _around(_plain(line) or _plain(h.summary), [] if h.meaning else words),
                          "kind": " · ".join(x for x in (f"#{h.number}" if h.number else "", kind, other) if x)})
        return JSONResponse({"total": total, "items": items, "words": words, "partial": any(h.partial for h, _ in found)}, headers=headers)

    # --- 목록 ---
    async def index(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        vault.maybe_sync()
        q = request.query_params.get("q", "").strip()
        searching = bool(q) or request.query_params.get("s") == "1"
        mode = self._mode(request)
        counts = self._counts(vault)
        chips = '<div class="chips"><a class="on" href="/notes">전체</a>' + "".join(
            f'<a href="/notes/folder?f={quote(f)}">{html.escape(label)} {counts[f]}</a>'
            for f, label in FOLDERS if counts[f]) + "</div>"
        msearch = (f'<form class="msearch" role="search" method="get" action="/notes">'
                   f'<input type="search" name="q" value="{html.escape(q)}" placeholder="노트 검색" aria-label="노트 검색"'
                   f'{" autofocus" if searching and not q else ""}></form>')
        if q:
            personal = vault.areas().personal_paths()
            work = {it["path"] for it in vault.index.list()} - personal
            here, there = (personal, work) if mode == "personal" else (work, personal)
            # 개인·업무를 함께 찾고 나눈다. 뜻이 비슷한지는 가장 가까운 노트와 견주므로 따로 찾으면 엉뚱한 노트가 낀다
            res = vault.search(q, limit=200)
            got = [d for d in res["results"] if d["path"] in here][:50]
            other = "work" if mode == "personal" else "personal"
            n_other = sum(1 for d in res["results"] if d["path"] in there)
            more = (f'<a class="moreline" href="/notes?{html.escape(urlencode({"q": q, "mode": other}))}">'
                    f'<span>{MODES[other]}에서 {"50건 이상" if n_other > 50 else f"{n_other}건"} 더 보기</span>'
                    '<span aria-hidden="true">→</span></a>' if n_other else "")
            words = vault.index.words(q)
            exact = [d for d in got if "meaning" not in d["matched_in"]]
            near = [d for d in got if "meaning" in d["matched_in"]]
            rows = "".join(self._card(d, vault, words) for d in exact)
            if near:
                rows += '<h2 class="sim">뜻이 비슷한 노트</h2>' + "".join(self._card(d, vault, []) for d in near)
            rows = f'<div class="found">{rows}</div>' if rows else '<p class="empty">찾은 노트가 없습니다.</p>'
            if res.get("partial") and exact:
                rows = '<p class="empty">일부만 맞는 노트예요</p>' + rows
            opened = self.r.accounts.secret_left(request.cookies.get(COOKIE, ""), user)
            secs = self._secret_search(user, q) if opened else []
            sec_html = ""
            if not opened and self._secret_root(user):  # 맞는 노트가 있는지도 알리지 않는다
                here_url = "/notes?" + urlencode({"q": q, "mode": mode})
                sec_html = (f'<a class="moreline" href="{html.escape(unlock_url(here_url))}">'
                            f'<span>{I_LOCK} 인증하고 비밀 노트도 찾기</span><span aria-hidden="true">→</span></a>')
            if secs:
                sec_html = ('<section class="sec-search"><h2 class="sub">' + I_LOCK + f' 비밀 노트 <small class="chip">{len(secs)}건</small>'
                            '<small style="font-weight:400;color:var(--mut)"> · 나만 보여요(AI 검색에는 안 나와요). 값은 가렸어요</small></h2>'
                            + "".join(
                                f'<a class="card" href="{r["url"]}" style="margin-bottom:8px"><div class="row">'
                                f'<b>{I_LOCK} {html.escape(r["title"])}</b></div>'
                                + "".join(f'<div class="sm">{html.escape(h)}</div>' for h in r["hits"])
                                + f'<div class="tiny">비밀 노트 · {r["kind"]}</div></a>'
                                for r in secs) + '</section><h2 class="sub">노트</h2>')
            main = (f'<div class="inner">{msearch}<h1 class="title">검색 <small class="chip">{MODES[mode]} {len(got) + len(secs)}건</small></h1>'
                    f'{sec_html}{rows}{more}</div>')
            return self._shell(request, user, f"검색: {q}", main, tab="search", left=self._tree(vault, mode), mode=mode)
        notes = [d for d in self._in_mode(vault, mode, vault.index.recent(5000)) if not _tucked(d)]
        recent = "".join(self._card(d, vault) for d in notes[:30]) or '<p class="empty">아직 노트가 없습니다.</p>'
        asks = vault.ask_groups()
        props = vault.pending_proposals()
        areq = vault.area_requests.pending()
        total = sum(counts.values())
        waiting = "·".join(x for x in (f"AI 보정 {len(asks)}건" if asks else "",
                                       f"수정 제안 {len(props)}건" if props else "",
                                       f"영역 변경 요청 {len(areq)}건" if areq else "") if x)
        banner = (f'<div class="banner"><span>승인을 기다리는 {waiting}이 있어요</span>'
                  f'<a href="/review">승인하러 가기 →</a></div>' if waiting else "")
        stats = (f'<div class="stats"><div><b>{total}</b><span>전체 노트</span></div>'
                 f'<div><b>{counts.get(CUSTOMERS, 0)}</b><span>고객사</span></div>'
                 f'<div><b>{counts.get(LOGS, 0)}</b><span>기록</span></div>'
                 f'<div><b>{len(asks) + len(props) + len(areq)}</b><span>승인 대기</span></div></div>')
        if mode == "personal":
            body = self._personal_home(vault, notes)
            return self._shell(request, user, "노트", f'<div class="inner">{msearch}{banner}{body}</div>',
                               tab="search" if searching else "notes", left=self._tree(vault, mode, home=not searching), mode=mode)
        lint = self._lint_line(vault)
        main = (f'<div class="inner">{msearch}{banner}{stats}{lint}{chips}<h2 class="sec">최근 노트</h2>{recent}</div>')
        return self._shell(request, user, "노트", main, tab="search" if searching else "notes",
                           left=self._tree(vault, mode, home=not searching), mode=mode)

    def _personal_home(self, vault, notes: list[dict]) -> str:
        """개인 첫 화면: 다가오는 일정, 종류 버튼, 최근 기록·메모·지식."""
        e = html.escape
        today = vault._now().date()
        up = ""
        if vault.areas().node(MODES["personal"]):
            data = vault.schedule(start=today.isoformat(), end=(today + timedelta(days=30)).isoformat(), area=MODES["personal"])
            rows = []
            for it in data["items"][:5]:
                w = str(it.get("date") or it.get("due") or "")
                if it.get("date") and w[:10] < today.isoformat():
                    w = str(it.get("due") or it.get("end") or "") or w
                d, left = date.fromisoformat(w[:10]), (date.fromisoformat(w[:10]) - today).days
                day = {0: "오늘", 1: "내일"}.get(left, f"{d.month}월 {d.day}일") if left >= 0 else "진행 중"
                pill = f'<span class="pill">{e(it["category"])}</span>' if it.get("category") else ""
                rows.append(f'<a class="up" href="{note_url(vault, it["path"])}"><time>{day}{" " + w[11:16] if len(w) > 10 else ""}</time>'
                            f'<span>{e(it["title"])}</span>{pill}</a>')
            if rows:
                up = f'<h2 class="sec">다가오는 일정</h2><div class="box">{"".join(rows)}</div>'
        out = [up, self._kind_chips(vault)]
        for kind in ("기록", "메모", "지식"):
            cards = "".join(self._card(d, vault) for d in [d for d in notes if TYPE_KIND.get(d["type"] or "") == kind][:8])
            if cards:
                out.append(f'<h2 class="sec">최근 {kind}</h2>{cards}')
        if len(out) == 2:
            out.append('<p class="empty">아직 개인 노트가 없어요. AI에게 "개인 메모로 남겨 줘"처럼 말하면 여기에 보여요.</p>')
        return "".join(out)

    @staticmethod
    def _lint_line(vault) -> str:
        """첫 화면의 점검 한 줄."""
        from ..linter import items, load_report

        data = load_report(vault)
        if not data:
            return ""
        n = len(items(vault, data))
        if not n:
            return '<p class="lintline"><a href="/notes/lint">볼트 점검: 고칠 것 없음 ✓</a></p>'
        return f'<p class="lintline"><a href="/notes/lint">볼트 점검: 고칠 것 {n}건 →</a></p>'

    async def folder(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return RedirectResponse("/notes", status_code=303)
        f = request.query_params.get("f", "")
        kind = request.query_params.get("k", "")
        if kind in KINDS:  # 개인 노트의 종류별 목록
            vault = self.r.vault_for(user)
            vault.maybe_sync()
            items = [d for d in self._in_mode(vault, "personal", vault.index.recent(5000)) if TYPE_KIND.get(d["type"] or "") == kind]
            rows = "".join(self._card(d, vault) for d in items[:500]) or '<p class="empty">노트가 없습니다.</p>'
            main = (f'<div class="inner">{self._kind_chips(vault, kind)}<h1 class="title">{kind} '
                    f'<small class="chip">{len(items)}건</small></h1>{rows}</div>')
            return self._shell(request, user, kind, main, left=self._tree(vault, "personal"), mode="personal")
        if f not in FOLDER_KO:
            return RedirectResponse("/notes", status_code=303)
        vault = self.r.vault_for(user)
        vault.maybe_sync()
        items = self._in_mode(vault, "work", vault.index.recent(500, folder=f))
        show_done = request.query_params.get("done") == "1"
        tucked = sum(1 for d in items if _tucked(d))
        if not show_done:
            items = [d for d in items if not _tucked(d)]
        counts = self._counts(vault)
        chips = '<div class="chips"><a href="/notes">전체</a>' + "".join(
            f'<a{" class=on" if k == f else ""} href="/notes/folder?f={quote(k)}">{html.escape(label)} {counts[k]}</a>'
            for k, label in FOLDERS if counts[k]) + "</div>"
        rows = "".join(self._card(d, vault) for d in items) or '<p class="empty">노트가 없습니다.</p>'
        toggle = ""
        if tucked:
            toggle = (f'<p class="note"><a href="/notes/folder?f={quote(f)}">정리된 노트 숨기기</a></p>' if show_done else
                      f'<p class="note">정리된 노트 {tucked}건은 숨겼어요. '
                      f'<a href="/notes/folder?f={quote(f)}&amp;done=1">보기</a></p>')
        main = (f'<div class="inner">{chips}<h1 class="title">{html.escape(FOLDER_KO[f])} '
                f'<small class="chip">{len(items)}건</small></h1>{toggle}{rows}</div>')
        return self._shell(request, user, FOLDER_KO[f], main, left=self._tree(vault, "work", folder=f), mode="work")

    async def open_title(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return RedirectResponse("/notes", status_code=303)
        title = request.query_params.get("title", "")
        vault = self.r.vault_for(user)
        try:
            path = vault.locate(title)
        except NoteError:
            path = None
        if (not path or path.split("/", 1)[0] in SEALED_FOLDERS) and self._secret_file(user, title):
            return RedirectResponse(_secret_url(title), status_code=303)
        if not path:
            body = (f'<p><a href="/notes">← 노트</a></p><h1 class="title">{html.escape(title)}</h1>'
                    '<p class="empty">아직 없는 노트입니다.</p>')
            return self._respond("없는 노트", body, user, request, 404)
        return RedirectResponse(note_url(vault, path), status_code=303)

    # --- 노트 ---
    async def view_legacy(self, request: Request) -> Response:
        """예전 주소(/notes/view?path=폴더/제목.md)는 번호 주소로 넘긴다."""
        user = self.r._user(request)
        if not user:
            return RedirectResponse("/notes", status_code=303)
        vault = self.r.vault_for(user)
        try:
            path = target(vault, request.query_params)
            path = vault.locate(path) if not request.query_params.get("n") else path
        except NoteError as e:
            body = f'<p><a href="/notes">← 노트</a></p><p class="empty">{html.escape(e.message)}</p>'
            return self._respond("오류", body, user, request, 404)
        if path.split("/", 1)[0] in SEALED_FOLDERS:
            if self._secret_file(user, path):
                return RedirectResponse(_secret_url(path), status_code=303)
            title = path.rsplit("/", 1)[-1].removesuffix(".md")
            body = (f'<p><a href="/notes">← 노트</a></p><h1 class="title">{html.escape(title)}</h1>'
                    '<p class="empty">비밀 노트는 웹에서 보이지 않습니다. 옵시디언(기기 동기화)에서 확인하세요.</p>')
            return self._respond(title, body, user, request)
        return RedirectResponse(note_url(vault, path), status_code=301)

    async def view(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return RedirectResponse("/notes", status_code=303)
        vault = self.r.vault_for(user)
        try:
            data = vault.read(vault.path_of_ref(request.path_params["ref"]))
        except NoteError as e:
            body = f'<p><a href="/notes">← 노트</a></p><p class="empty">{html.escape(e.message)}</p>'
            return self._respond("오류", body, user, request, 404)
        if data.get("sealed"):
            if self._secret_file(user, data["title"]):
                return RedirectResponse(_secret_url(data["title"]), status_code=303)
            body = (f'<p><a href="/notes">← 노트</a></p><h1 class="title">{html.escape(data["title"])}</h1>'
                    '<p class="empty">비밀 노트는 웹에서 보이지 않습니다. 옵시디언(기기 동기화)에서 확인하세요.</p>')
            return self._respond(data["title"], body, user, request)
        path = data["path"]
        into = vault.merged_into(path)
        if len(into) == 1 and request.query_params.get("orig") != "1":  # 병합된 수집함 노트는 합친 노트를 연다
            return RedirectResponse(note_url(vault, into[0]), status_code=303)
        kind = self._link_kind(user, vault)
        props_d = data["properties"]
        props = self.props_html(props_d, kind)
        issue = issue_view.is_issue(props_d)
        logs: dict[str, str] | None = None
        top = ""
        if issue:  # 요청·장애는 마지막 경과를 맨 위에, 경과부터 차례로
            md, entries, logs = issue_view.split(data["body"])
            rendered, toc = self.body_html(user, vault, md, kind)
            ref, csrf = vault.ref_of(path), _csrf(request.cookies.get(COOKIE, ""))

            def small(text: str) -> str:
                return _mark_links(md_render(text), kind)

            chain = vault.chain(path)
            know = (knowledge_view.strip(vault, path, csrf, bool(self.r.accounts and self.r.accounts.claude(user.username)))
                    if props_d.get("state") == "done" else "")
            top = issue_view.card(props_d, entries, ref, csrf, small, chain, lambda p: note_url(vault, p), know)
            if entries is not None:
                rendered = rendered.replace(f"<p>{issue_view.SLOT}</p>", issue_view.timeline(
                    entries, ref, csrf, small, lambda w: "나" if w == user.username else self._display(w),
                    lambda n: self._source_link(vault, n), props_d, chain, lambda p: note_url(vault, p)), 1)
        else:
            chain = vault.chain(path) if props_d.get("type") == "task" else {}
            if any(chain.values()):
                top = f'<section class="wcard only">{issue_view.links(chain, lambda p: note_url(vault, p))}</section>'
            rendered, toc = self.body_html(user, vault, data["body"], kind)
        status = str(props_d.get("status") or "")
        typ = str(props_d.get("type") or "")
        parts = path.split("/")
        crumb = [f'<a href="/notes/folder?f={quote(parts[0])}">{html.escape(FOLDER_KO.get(parts[0], parts[0]))}</a>'
                 if parts[0] in FOLDER_KO else html.escape(parts[0])]
        crumb += [html.escape(p) for p in parts[1:-1]]
        mode, needs = self._mode_of(vault, path), vault.needs_approval(path)
        folder_label = " / ".join([FOLDER_KO.get(parts[0], parts[0]), *parts[1:-1]])
        if mode == "personal":  # 폴더 대신 영역과 종류를 보인다
            aview = vault.areas()
            areas, k = aview.path_of(aview.area_of(path)).split("/"), TYPE_KIND.get(typ, "")
            crumb = [f'<a href="/notes?mode=personal">{html.escape(areas[0])}</a>', *map(html.escape, areas[1:]),
                     *([f'<a href="/notes/folder?k={quote(k)}">{k}</a>'] if k else [])]
            folder_label = " / ".join([*areas, *([k] if k else [])])
        crumb_html = '<span aria-hidden="true">/</span>'.join(f"<span>{c}</span>" for c in crumb)
        when = _day(props_d.get("updated") or props_d.get("created") or "")
        nq = ref_q(vault, path)
        review = (f'<a class="pri" href="/review/note?{nq}">AI 보정에 답하기</a>' if needs else "")
        if status == "draft" and not needs and typ not in ("task", "area") and self._editable(path):
            review = (f'<form method="post" action="/review/note" style="margin:0"><input type="hidden" name="csrf" '
                      f'value="{_csrf(request.cookies.get(COOKIE, ""))}"><input type="hidden" name="path" value="{html.escape(path)}">'
                      f'<input type="hidden" name="version" value="{html.escape(data["version"])}"><input type="hidden" name="back" value="note">'
                      '<button class="gh" name="action" value="approve" title="직접 읽어 보고 내용이 맞으면 누르세요. 검증됨이 돼요">확인했어요</button></form>')
        if typ == "task":  # 일정은 승인 대상이 아니고 웹에서 바로 고친다
            review += (f'<a class="{"gh" if needs else "pri"}" href="/schedule/edit?{nq}">일정 편집</a>'
                      f'<a class="gh" href="/schedule?view=board">일정 화면</a>')
        kind_name = self.kind_name(props_d)
        work = vault.work_of(path)  # AI가 작업하는 동안에는 바꾸는 버튼을 감춘다(서버도 거부한다)
        shown = _pill_status(status, needs) + (f'<span class="pill">{html.escape(kind_name)}</span>' if typ else "") + (f"<span>{when} 수정</span>" if when else "")
        meta = (shown + self._export_menu(request, vault, path, data["body"]) if work else shown + review
                + (f'<a class="gh edx" href="/notes/edit?{nq}" data-key="Ctrl+E">편집</a>'
                   if self._editable(path) else "")
                + (f'<a class="gh" href="/notes/tidy?{nq}">정리됨으로 표시</a>'
                   if path.startswith(INBOX + "/") and status not in ("done", "merged", "waiting") else "")
                + (('<a class="pri" href="/alerts#check">확인하러 가기</a>' if status == CHECK else "")
                   + f'<a class="gh" href="/collect/recheck?{nq}" title="원본을 로컬 AI로 다시 검사">AI 재검토</a>'
                   + (f'<a class="gh" href="/notes/again?{nq}">다시 정리 요청</a>' if status not in UNCHECKED else "")
                   if path.startswith(INBOX + "/") else "")
                + self._export_menu(request, vault, path, data["body"])
                + f'<a class="gh delx" href="/notes/delete?{nq}">삭제</a>')
        sens = ""
        if not vault.reject_sensitive and not path.startswith(PRIVATE + "/"):
            kinds = vault.sensitive_kinds(data["body"])
            if kinds and sensitive_key(vault.ref_of(path), kinds) not in Dismissed(vault.root).load():
                sens = (f'<p class="sensw" role="note">⚠ 민감 정보로 보이는 값이 있어요: {html.escape(sensitive_summary(kinds))}. '
                        'AI 앱도 이 값을 읽을 수 있어요. 비밀이 아니면 그대로 두셔도 돼요. '
                        '<a href="/notes/lint#sensitive">점검 화면</a></p>')
        bl = data.get("backlinks") or []
        origs = [p for p in bl if path in vault.merged_into(p)]
        merged = "".join(f'<p class="crumb">병합된 노트: <a href="{note_url(vault, p)}">{html.escape(self._note_label(vault, p))}</a></p>'
                         for p in into)
        if origs:
            merged += (f'<details class="props"><summary>원본 보기 {len(origs)}</summary>' + "".join(
                f'<p style="margin:0;padding:0 16px 12px"><a href="{note_url(vault, p)}">{html.escape(self._note_label(vault, p))}</a></p>' for p in origs) + "</details>")
        props_html = (f'<details class="props"{"" if issue else " data-open-wide"}><summary>속성</summary><dl>{props}</dl></details>'
                      if props else "")
        notice = request.query_params.get("err", "")[:200]
        main = (f'<div class="inner{" working" if work else ""}"><nav aria-label="경로" class="crumb">{crumb_html}</nav>'
                + (f'<p class="flash err">{html.escape(notice)}</p>' if (issue or work) and notice else "")
                + (self._work_html(work, vault.ref_of(path), _csrf(request.cookies.get(COOKIE, ""))) if work else "")
                + f'<h1 class="title">{self.no_html(data.get("number"))}{html.escape(data["title"])}</h1><div class="meta">{meta}</div>{merged}{sens}'
                + ("" if issue else props_html) + top
                + f'<article class="body">{rendered}</article>{props_html if issue else ""}'
                f'{self._history_html(vault, path, kind, logs)}</div>')
        right = self._side([self._subgraph(user, vault, path, depth=d) for d in (1, 2)], nq, toc,
                           self._connections(request, vault, path))
        for p in origs:  # 합친 노트에서 원본을 누르면 되돌아오지 않고 원문이 열리게
            here = f'href="{note_url(vault, p)}"'
            main, right = (x.replace(here, here[:-1] + '?orig=1"') for x in (main, right))
        mhead = (f'<header class="mhead"><a href="/notes" aria-label="노트 목록으로">{I_BACK}</a>'
                 f'<div class="mt"><small>{html.escape(folder_label)}</small><b>{html.escape(data["title"])}</b></div>'
                 f'<a href="/notes/graph?{nq}" aria-label="연결 그래프 보기">{I_GRAPH}</a></header>')
        return self._shell(request, user, data["title"], main, left=self._tree(vault, mode, current=path), right=right,
                           mhead=mhead, mode=mode)

    @staticmethod
    def _work_html(work: dict, ref: str, csrf: str) -> str:
        """AI가 작업 중이라 잠겼다는 띠. 끝나면 viewer.js가 화면을 새로 고친다."""
        watch = (f' <a href="{html.escape(work["url"])}" target="_blank" rel="noopener noreferrer">Claude에서 보기</a>'
                 if work["url"].startswith("https://") else "")
        say = ("로컬 AI가 다시 검사하고 있어요." if work["local"] else "내 Claude가 작업하고 있어요.")
        return (f'<div class="flash work" role="status" data-work="{html.escape(str(ref))}"><span><b>🔒 {say}</b> 끝나면 저절로 풀려요(길어도 {RUN_WAIT // 60}분).{watch}</span>'
                f'<form method="post" action="/notes/work" class="wk"><input type="hidden" name="csrf" value="{csrf}">'
                f'<input type="hidden" name="n" value="{html.escape(str(ref))}">'
                '<button class="gh" title="AI를 멈추지는 않아요. 그사이 AI가 먼저 저장하면 내 저장이 거부될 수 있어요">잠금 풀기</button></form></div>')

    async def work(self, request: Request) -> Response:
        """작업 잠금: GET은 아직 잠겼는지(JSON), POST는 사람이 누른 '잠금 풀기'."""
        user = self.r._user(request)
        if not user:
            return JSONResponse({"error": "login"}, status_code=401) if request.method == "GET" else self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        try:
            if request.method == "GET":
                path = vault.path_of_ref(request.query_params.get("n", ""))
                return JSONResponse({"working": vault.work_of(path) is not None}, headers={"Cache-Control": "no-store"})
            form = await request.form()
            path = vault.path_of_ref(str(form.get("n", "")))
        except NoteError:
            return JSONResponse({"working": False}) if request.method == "GET" else RedirectResponse("/notes", status_code=303)
        back = note_url(vault, path)
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return RedirectResponse(f"{back}?{urlencode({'err': '요청이 만료됐습니다. 다시 시도해 주세요.'})}", status_code=303)
        vault.work_free(path)
        return RedirectResponse(back, status_code=303)

    @staticmethod
    def _side(graphs: list[dict], gq: str, toc: list[tuple[int, str, str]], links: str) -> str:
        """노트 오른쪽 칸: 연결 그래프(PC, 1·2단계), 목차, 이어진 노트.
        gq: 그래프 화면에 넘길 노트 열쇠(n=.. 또는 k=..), links: 이어진 노트 구역(HTML)."""
        minis = "".join(
            f'<div class="gbox mini" data-graph="mini" data-depth="{d}"{"" if d == 1 else " hidden"}>'
            f'<script type="application/json" class="gdata">{_json_attr(g)}</script></div>'
            for d, g in enumerate(graphs, 1))
        toc_html = "".join(f'<a class="l{lv}" href="#{hid}">{html.escape(tx)}</a>' for lv, hid, tx in toc if lv <= 3)
        return ('<aside class="side">'
                '<section class="gmini"><h3>연결 그래프</h3><div class="mbar"><span class="seg" role="group" aria-label="거리">'
                '<button type="button" class="on" data-md="1" aria-pressed="true" title="바로 이어진 노트">1단계</button>'
                '<button type="button" data-md="2" aria-pressed="false" title="이어진 노트와 다시 이어진 노트까지">2단계</button></span>'
                f'<a class="more" href="/notes/graph?{gq}">크게 보기</a></div>{minis}</section>'
                + (f'<section class="toc"><h3>목차</h3>{toc_html}</section>' if toc_html else "")
                + links + "</aside>"
                '<script src="/notes/viewer.js" defer></script>')

    def _connections(self, request: Request, vault, path: str) -> str:
        """이어진 노트: 관련 노트(이유와 끊기), 이 노트를 언급한 노트(그 문장). ?cut=번호면 방금 끊은 자리에 되돌리기를 보인다."""
        got = vault.connections(path)
        csrf = html.escape(_csrf(request.cookies.get(COOKIE, "")))
        here = html.escape(str(vault.ref_of(path)))

        def form(to: str, act: str, label: str, cls: str, aria: str) -> str:
            return (f'<form method="post" action="/notes/unlink"><input type="hidden" name="csrf" value="{csrf}">'
                    f'<input type="hidden" name="n" value="{here}"><input type="hidden" name="to" value="{html.escape(to)}">'
                    f'<button class="{cls}" name="act" value="{act}" aria-label="{html.escape(aria)}">{label}</button></form>')

        def card(p: str, why: str, by: str = "", cut: bool = False) -> str:
            m = vault.index.get_meta(p) or {}
            title = p.rsplit("/", 1)[-1].removesuffix(".md")
            tiny = [f'#{m["number"]}' if m.get("number") else "",
                    KIND_KO.get(m.get("type") or "", "") or FOLDER_KO.get(p.split("/", 1)[0], ""),
                    f"{self._display(by)}{_josa(self._display(by))} 이음" if by else ""]
            return (f'<div class="card cn"><a href="{note_url(vault, p)}"><b>{html.escape(title)}</b>'
                    + (f'<span class="why">{why}</span>' if why else "")
                    + f'<span class="tiny">{html.escape(" · ".join(x for x in tiny if x))}</span></a>'
                    + (form(str(vault.ref_of(p)), "cut", "끊기", "cut", f"{title} 연결 끊기") if cut else "") + "</div>")

        def can_cut(p: str) -> bool:
            return (p.split("/", 1)[0] not in (SEALED_FOLDERS | READ_ONLY_FOLDERS)
                    and bool((vault.index.get_meta(p) or {}).get("number")))

        rows = "".join(card(x["path"], html.escape(x["why"]), x["by"], cut=can_cut(path) and can_cut(x["path"])) for x in got["related"])
        gone, just = "", request.query_params.get("cut", "")
        if just.isdigit() and int(just) in got["cut"]:
            try:
                p = vault.path_of_ref(just)
                gone = (f'<div class="card cn gone" role="status"><b>{html.escape(p.rsplit("/", 1)[-1].removesuffix(".md"))}</b>'
                        f'연결을 끊었어요. AI가 다시 잇지 않아요. {form(just, "undo", "되돌리기", "undo", "끊은 연결 되돌리기")}</div>')
            except NoteError:
                pass
        out = f'<section id="related"><h3>관련 노트 {len(got["related"])}</h3>{gone}{rows}'
        out += ("" if rows or gone else '<p class="empty">아직 없어요.</p>') + "</section>"
        if got["mentions"]:
            def said(x: dict) -> str:
                if not x["text"]:
                    return html.escape("·".join(PROP_KO.get(k, k) for k in x["props"]))
                return "“" + _marked(_around(x["text"], [x["label"]], 90), [x["label"]]) + "”"
            out += (f'<section><h3>이 노트를 언급한 노트 {len(got["mentions"]) + got["more"]}</h3>'
                    + "".join(card(x["path"], said(x)) for x in got["mentions"]) + "</section>")
        return out

    async def unlink(self, request: Request) -> Response:
        """관련 노트의 '끊기'와 '되돌리기'."""
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        form = await request.form()
        try:
            path, other = vault.path_of_ref(str(form.get("n", ""))), vault.path_of_ref(str(form.get("to", "")))
            url = note_url(vault, path)
            if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
                raise NoteError("expired", "요청이 만료됐습니다. 노트를 다시 열어 주세요.")
            if form.get("act") == "undo":
                vault.uncut_link(user.username, path, other)
                return RedirectResponse(url + "#related", status_code=303)
            vault.cut_link(user.username, path, other)
            return RedirectResponse(f"{url}?cut={vault.ref_of(other)}#related", status_code=303)
        except NoteError as e:
            body = f'<div class="inner"><p class="flash err">{html.escape(e.message)}</p><a href="/notes">← 노트</a></div>'
            return self._shell(request, user, "연결 끊기", body, status=400)

    async def missing(self, request: Request) -> Response:
        """점검 칸의 빠진 연결: 빼기·잇기·끊기."""
        return await missing_view.act(self.r, request, request.cookies.get(COOKIE, ""))

    def _display(self, who: str) -> str:
        """사람 계정이면 화면 이름, 아니면 적힌 그대로(AI 앱 이름)."""
        try:
            u = self.r.accounts.get_user(who) if getattr(self.r, "accounts", None) else None
        except Exception:  # noqa: BLE001 - 이름 표시는 계정 조회가 안 돼도 보여 준다
            u = None
        return u.display if u is not None and u.reviewer else who

    def _source_link(self, vault, number: int) -> str:
        """경과가 나온 자료(수집함 노트) 링크. 지워졌으면 빈 글."""
        try:
            p = vault.path_of_ref(str(number))
        except NoteError:
            return ""
        orig = "?orig=1" if vault.merged_into(p) else ""  # 병합된 원본은 합친 노트로 넘어가지 않고 원문이 열리게
        return f'<a href="{note_url(vault, p)}{orig}">{html.escape(p.rsplit("/", 1)[-1].removesuffix(".md"))}</a>'

    async def progress(self, request: Request) -> Response:
        """요청·장애 화면의 상태 버튼과 '직접 적기'."""
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        form = await request.form()
        back = "/notes"
        try:
            path = vault.path_of_ref(str(form.get("n", "")))
            back = note_url(vault, path)
            if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
                raise NoteError("bad_request", "요청이 만료됐습니다. 다시 시도해 주세요.")
            vault.update_task(Agent(user.username, "full"), task=path, state=str(form.get("state") or "") or None,
                              memo=str(form.get("memo") or "")[:2000], via="노트 화면에서")
        except NoteError as e:
            return RedirectResponse(f"{back}?{urlencode({'err': e.message})}", status_code=303)
        except Problems as e:
            return RedirectResponse(f"{back}?{urlencode({'err': e.items[0].message})}", status_code=303)
        return RedirectResponse(back, status_code=303)

    def _who_html(self, who: str, cache: dict[str, str]) -> str:
        """이력의 '누가': 사람 계정이면 👤 화면 이름, 아니면 🤖 AI 앱 이름."""
        if who not in cache:
            u = None
            try:
                u = self.r.accounts.get_user(who) if getattr(self.r, "accounts", None) else None
            except Exception:  # noqa: BLE001 - 이력 표시는 계정 조회가 안 돼도 보여 준다
                u = None
            if u is not None and u.reviewer:
                cache[who] = f'<span class="who human" title="사람">👤 {html.escape(u.display)}</span>'
            else:
                cache[who] = f'<span class="who ai" title="AI">🤖 {html.escape(who)}</span>'
        return cache[who]

    def _history_html(self, vault, path: str, kind, logs: dict[str, str] | None = None) -> str:
        """logs(요청·장애의 진행 기록)를 주면 무엇이 바뀌었는지도 함께 적는다.
        노트 아래 '작성·수정 이력' 표. 서버가 git 기록에서 만든다(노트 본문에는 넣지 않는다)."""
        if path.startswith(PRIVATE + "/"):
            return ""
        rows = vault.history(path)
        if logs:
            rows = self._with_logs(rows, logs)
        if not rows:
            return ""
        cache: dict[str, str] = {}
        trs = []
        noted = any(r["note"] for r in rows)  # 비고(검토 의견·반영 내용)가 있을 때만 칸을 둔다
        for r in rows:
            who = r["who"]
            if " 제안 → " in who and who.endswith(" 승인"):
                a, b = who[: -len(" 승인")].split(" 제안 → ", 1)
                who_html = f'{self._who_html(a, cache)} 제안 → {self._who_html(b, cache)} 승인'
            else:
                who_html = self._who_html(who, cache)
            w = r["when"]
            when = f"{w[:10].replace('-', '.')} {w[11:16]}" if len(w) >= 16 else html.escape(w)
            what = html.escape(r["what"])
            if r["commit"]:
                what += f' <a class="hcmp" href="/notes/history?{ref_q(vault, path)}&c={r["commit"]}">바뀐 내용</a>'
            trs.append(f'<tr><td class="hw">{when}</td><td>{who_html}</td><td class="hwhat">{what}</td>'
                       + (f'<td class="hmemo">{self._history_note(r, kind)}</td>' if noted else "") + "</tr>")
        return (f'<details class="props hist{" long" if logs is not None else ""}"><summary>작성·수정 이력 {len(rows)}</summary>'
                f'<table{" class=noted" if noted else ""}><thead><tr><th>언제</th><th>누가</th><th>무엇</th>'
                + ("<th>비고</th>" if noted else "") + "</tr></thead><tbody>"
                + "".join(trs) + "</tbody></table></details>")

    @staticmethod
    def _with_logs(rows: list[dict], logs: dict[str, str]) -> list[dict]:
        """진행 기록의 줄을 같은 시각의 이력에 붙인다. 짝이 없는 줄(오래됐거나 git 기록이 없는 것)은 따로 한 줄로."""
        left = {k: issue_view.say_change(v, PROP_KO, TASK_VALUE_KO) for k, v in logs.items()}
        out = []
        for r in rows:
            at = r["when"][:16].replace("T", " ")
            key = next((k for k in left if k == f"{at}\t{r['account']}"), None)
            if key and r["what"] in ("일정 바꿈", "경과 추가"):
                more = left.pop(key)
                r = {**r, "what": more if r["what"] == "일정 바꿈" else f"경과 추가; {more}"}
            out.append(r)
        for k, v in left.items():
            at, who = k.split("\t", 1)
            out.append({"when": at.replace(" ", "T"), "who": who, "what": v, "account": "", "commit": "", "note": "", "open": ""})
        return sorted(out, key=lambda r: r["when"][:16], reverse=True)

    @staticmethod
    def _history_note(r: dict, kind) -> str:
        out = _mark_links(md_render(r["note"]), kind) if r["note"] else ""
        return ('<span class="pill draft">반영 전</span>' if r["open"] else "") + out

    # --- 내보내기(MD 파일·복사)와 공개 링크 ---
    def _shares(self, vault) -> Shares:
        return Shares(vault.root)

    def _share_url(self, request: Request, tok: str) -> str:
        base = (getattr(self.r.spaces.settings, "public_url", "") or str(request.base_url)).rstrip("/")
        return f"{base}/share/{tok}"

    def _until(self, expires) -> str:
        """만료 시각 → '2027. 1. 18. 11:40까지' (서버 시간대). 없으면 '무제한'."""
        if not expires:
            return "만료 없음(무제한)"
        from datetime import datetime
        from zoneinfo import ZoneInfo

        try:
            d = datetime.fromisoformat(str(expires)).astimezone(ZoneInfo(self.r.spaces.settings.tz or "Asia/Seoul"))
        except (ValueError, KeyError):
            return ""
        return f"{d.year}. {d.month}. {d.day}. {d:%H:%M}까지"

    def _export_menu(self, request: Request, vault, path: str, body: str) -> str:
        """'공유'(받는 사람별 공개 링크)와 '내보내기'. 주소·비밀번호는 기기 사본에 남지 않게 공유 창을 열 때 받아 온다."""
        kinds = vault.sensitive_kinds(body, contacts=True)  # 밖에 공개하기 전에 확인받을 값
        warn = f' data-sens="{html.escape(sensitive_summary(kinds))}"' if kinds else ""
        nq = ref_q(vault, path)
        n = len(self._shares(vault).of(resolver(vault), path))
        label = {1: "1일", 7: "7일", 30: "30일", 90: "90일", 365: "1년", 0: "무제한"}
        opts = "".join(f'<option value="{d}"{" selected" if d == DEFAULT_DAYS else ""}>{label[d]}</option>'
                       for d in DAY_CHOICES)
        title = html.escape(path.rsplit("/", 1)[-1].removesuffix(".md"))
        return (f'<details class="expx shx" data-path="{html.escape(path)}" data-q="{nq}" data-title="{title}" '
                f'data-csrf="{_csrf(request.cookies.get(COOKIE, ""))}"{warn}>'
                f'<summary class="gh">{f"공유 중 {n}" if n else "공유"}</summary><div class="pop sp" role="group" aria-label="공유">'
                '<b class="h">공유</b><p class="d">받는 사람은 로그인 없이 노트 전체를 봐요. 나중에 고친 내용도 보여요.</p>'
                + (f'<p class="warn">⚠ {html.escape(sensitive_summary(kinds))}이 들어 있어요. 비밀번호를 켜는 걸 권해요.</p>' if kinds else "")
                + '<p class="l">받는 사람</p><div class="ch"></div>'
                '<input class="n" type="text" maxlength="40" autocomplete="off" placeholder="새 이름 (안 적어도 돼요)" aria-label="받는 사람 이름">'
                f'<label class="r"><span>기간</span><select class="days">{opts}</select></label>'
                '<label class="r tgl"><span>비밀번호</span><input type="checkbox" class="pwon"><span class="sw" aria-hidden="true"></span></label>'
                '<div class="pw" hidden><span>자동으로 만듦<b></b></span><button type="button" class="lk pwcp">복사</button></div>'
                '<button type="button" class="pri go">보내기</button><p class="msg" aria-live="polite"></p>'
                '<div class="w" hidden></div></div></details>'
                '<details class="expx"><summary class="gh">내보내기</summary><div class="pop" role="menu">'
                f'<a href="/notes/export?{nq}" download role="menuitem">MD 파일로 받기</a>'
                f'<button type="button" class="ex-copy" data-src="/notes/export?{nq}&amp;as=copy" role="menuitem">'
                '내용 복사(클립보드)</button><p class="msg" aria-live="polite"></p></div></details>')

    async def export(self, request: Request) -> Response:
        """노트 원문(.md, 속성 포함) 받기. as=copy면 복사용 글(제목 + 본문)."""
        user = self.r._user(request)
        if not user:
            return Response("login required", status_code=401)
        vault = self.r.vault_for(user)
        try:
            data = vault.read(target(vault, request.query_params))
        except NoteError as e:
            return Response(e.message, status_code=404)
        if data.get("sealed"):
            return Response("비밀 노트는 내보낼 수 없어요.", status_code=403)
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if request.query_params.get("as") == "copy":
            text = f'# {data["title"]}\n\n{data["body"].lstrip()}'
            return Response(text, media_type="text/plain; charset=utf-8", headers=headers)
        raw = (vault.root / data["path"]).read_bytes()
        name = data["title"] + ".md"
        fallback = f'note-{data["number"]}.md' if data.get("number") else "note.md"
        headers["Content-Disposition"] = f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name)}"
        return Response(raw, media_type="text/markdown; charset=utf-8", headers=headers)

    def _share_state(self, request: Request, vault, path: str) -> dict[str, Any]:
        """공유 창에 보일 것: 이 노트의 링크와 최근에 보낸 사람."""
        shares = self._shares(vault)
        return {"links": [{"token": t, "url": self._share_url(request, t), "to": e.get("to") or "",
                           "until": self._until(e.get("expires")), "password": e.get("password") or ""}
                          for t, e in shares.of(resolver(vault), path)],
                "people": shares.people()}

    async def share_state(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return JSONResponse({"error": "로그인이 풀렸어요. 새로 고친 뒤 다시 해 주세요."}, status_code=401)
        vault = self.r.vault_for(user)
        try:
            data = vault.read(target(vault, request.query_params))
        except NoteError as e:
            return JSONResponse({"error": e.message}, status_code=404)
        if data.get("sealed"):
            return JSONResponse({"error": "비밀 노트는 공개할 수 없어요."}, status_code=403)
        return JSONResponse(self._share_state(request, vault, data["path"]), headers={"Cache-Control": "no-store"})

    async def share(self, request: Request) -> Response:
        """공개 링크 켜기·끄기(JSON). 켜면 주소를 돌려준다. 끌 때 token을 주면 그 링크만 끈다."""
        user = self.r._user(request)
        if not user:
            return JSONResponse({"error": "로그인이 풀렸어요. 새로 고친 뒤 다시 해 주세요."}, status_code=401)
        sid = request.cookies.get(COOKIE, "")
        if not hmac.compare_digest(request.headers.get("X-CSRF", ""), _csrf(sid)):
            return JSONResponse({"error": "요청이 만료됐어요. 새로 고친 뒤 다시 해 주세요."}, status_code=403)
        try:
            d = json.loads(await request.body())
            path, on = str(d["path"]), bool(d["on"])
            days = int(d.get("days", DEFAULT_DAYS))
            to, password, token = clean_name(d.get("to")), str(d.get("password") or ""), str(d.get("token") or "")
        except (ValueError, KeyError, TypeError, AttributeError):
            return JSONResponse({"error": "잘못된 요청이에요."}, status_code=400)
        vault = self.r.vault_for(user)
        try:
            data = vault.read(path)
        except NoteError as e:
            return JSONResponse({"error": e.message}, status_code=404)
        if data.get("sealed"):
            return JSONResponse({"error": "비밀 노트는 공개할 수 없어요."}, status_code=403)
        path = data["path"]
        shares, resolve = self._shares(vault), resolver(vault)
        nostore = {"Cache-Control": "no-store"}
        if not on:
            shares.revoke(resolve, path, token or None)
            return JSONResponse({"ok": True, "url": "", **self._share_state(request, vault, path)}, headers=nostore)
        if days not in DAY_CHOICES:
            return JSONResponse({"error": "고를 수 없는 기간이에요."}, status_code=400)
        if password and not PASSWORD.match(password):
            return JSONResponse({"error": "비밀번호를 다시 만들어 주세요."}, status_code=400)
        tok = shares.create(resolve, path, data.get("number"), user.username, days, to=to, password=password)
        exp = (shares.get(tok) or {}).get("expires")
        return JSONResponse({"ok": True, "url": self._share_url(request, tok), "expires": exp, "until": self._until(exp),
                             **self._share_state(request, vault, path)}, headers=nostore)

    # 공개 링크 주소 맞히기 막기: 주소는 144비트 무작위라 추측은 사실상 불가능하지만, 틀린 주소를 계속 넣는 곳(IP)은 10분 동안 막는다.
    # 전체 합계로 막지는 않는다(남이 일부러 틀려서 정상 링크까지 막히게 하는 일을 피하려고).
    SHARE_MISS_WINDOW = 600.0
    SHARE_MISS_PER_IP = 20

    def _share_blocked(self, request: Request) -> bool:
        now = time.monotonic()
        ip = request.client.host if request.client else "?"
        with self._glock:
            for k in list(self._share_miss):
                q = self._share_miss[k]
                while q and now - q[0] > self.SHARE_MISS_WINDOW:
                    q.popleft()
                if not q:
                    del self._share_miss[k]
            mine = len(self._share_miss.get(ip, ()))
        return mine >= self.SHARE_MISS_PER_IP

    def _share_missed(self, request: Request) -> None:
        ip = request.client.host if request.client else "?"
        with self._glock:
            self._share_miss.setdefault(ip, deque(maxlen=self.SHARE_MISS_PER_IP)).append(time.monotonic())

    # 비밀번호를 틀린 횟수는 (링크, IP)마다 센다. 링크 전체로 막으면 주소만 아는 사람이 받는 사람까지 막을 수 있다.
    SHARE_PW_TRIES = 8

    def _share_pw_blocked(self, request: Request, token: str) -> bool:
        now = time.monotonic()
        with self._glock:
            for k in list(self._share_pw_miss):
                q = self._share_pw_miss[k]
                while q and now - q[0] > self.SHARE_MISS_WINDOW:
                    q.popleft()
                if not q:
                    del self._share_pw_miss[k]
            return len(self._share_pw_miss.get((token, request.client.host if request.client else "?"), ())) >= self.SHARE_PW_TRIES

    def _share_pw_missed(self, request: Request, token: str) -> None:
        with self._glock:
            self._share_pw_miss.setdefault((token, request.client.host if request.client else "?"),
                                           deque(maxlen=self.SHARE_PW_TRIES)).append(time.monotonic())

    @staticmethod
    def _share_cookie(token: str) -> str:
        return "share_" + hashlib.sha256(token.encode()).hexdigest()[:12]

    def _share_open(self, request: Request, token: str, entry: dict) -> bool:
        """비밀번호가 없거나, 이 기기에서 이미 맞혔는지."""
        return not entry.get("password") or hmac.compare_digest(
            request.cookies.get(self._share_cookie(token), "").encode(), unlock_key(token, entry).encode())

    def _share_ask(self, msg: str = "", status: int = 200) -> Response:
        """비밀번호 입력 화면. 노트 제목은 보이지 않는다."""
        err = f'<p class="err" role="alert">{html.escape(msg)}</p>' if msg else ""
        page = ('<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="robots" content="noindex">'
                '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>비밀번호 입력</title>'
                f'<style>{CSS}</style></head><body><main><div class="inner"><form method="post" class="shask">'
                '<h1 class="title">비밀번호 입력</h1><p class="lead">보낸 사람에게 받은 비밀번호를 넣어 주세요.</p>'
                f'<input name="password" aria-label="비밀번호" autocomplete="off" autocapitalize="characters" '
                f'spellcheck="false" maxlength="20" required autofocus>{err}<button class="pri">열기</button></form></div></main></body></html>')
        return HTMLResponse(page, status_code=status, headers=self._public_headers())

    async def public_unlock(self, request: Request) -> Response:
        """비밀번호 확인(POST /share/토큰). 맞으면 이 기기에 30일 동안 기억한다."""
        token = request.path_params["token"]
        hit = None if self._share_blocked(request) else self._shared(token)
        if not hit:
            return await self.public_note(request)
        if self._share_pw_blocked(request, token):
            return self._share_ask("여러 번 틀려서 잠시 막았어요. 10분 뒤에 다시 해 주세요.", 429)
        size = request.headers.get("content-length", "")
        if not size.isdigit() or int(size) > 2000:  # 로그인 없는 자리라 큰 요청은 읽지 않는다
            return self._share_ask("비밀번호가 맞지 않아요.", 413)
        form = await request.form()
        if hit[3].get("password") and not password_ok(hit[3], str(form.get("password", ""))):
            self._share_pw_missed(request, token)
            return self._share_ask("비밀번호가 맞지 않아요.", 403)
        r = RedirectResponse(f"/share/{token}", status_code=303, headers=self._public_headers())
        if hit[3].get("password"):
            r.set_cookie(self._share_cookie(token), unlock_key(token, hit[3]), max_age=30 * 86400, path=f"/share/{token}",
                         httponly=True, secure=self.r.secure, samesite="lax")
        return r

    def _shares_box(self, request: Request, user, notice: str) -> str:
        vault = self.r.vault_for(user)
        resolve = resolver(vault)
        csrf = f'<input type="hidden" name="csrf" value="{_csrf(request.cookies.get(COOKIE, ""))}">'
        rows = []
        for tok, e in sorted(self._shares(vault).load().items(), key=lambda kv: str(kv[1].get("created", "")), reverse=True):
            path = resolve(e)
            name = path.rsplit("/", 1)[-1].removesuffix(".md") if path else "(지워진 노트)"
            link = f'<a href="{note_url(vault, path)}">{html.escape(name)}</a>' if path else html.escape(name)
            url = html.escape(self._share_url(request, tok))
            rows.append(f'<li class="shl"><div>{link}<div class="tiny">{html.escape(e.get("to") or "이름 없음")} · '
                        f'{html.escape(self._until(e.get("expires")))}{" · 비밀번호 있음" if e.get("password") else ""}</div></div>'
                        f'<div class="shb"><button type="button" class="gh" data-shcopy="{url}">링크 복사</button>'
                        f'<form method="post" action="/notes/share/off">{csrf}<input type="hidden" name="token" value="{tok}">'
                        '<button class="gh">끄기</button></form></div></li>')
        body = (f'<ul class="shlist">{"".join(rows)}</ul>' if rows else '<p class="tiny">켜 둔 공개 링크가 없어요.</p>')
        return (f'<section class="setbox" id="shares"><h2>공개 링크</h2>{notice}'
                '<p class="lead">로그인 없이 볼 수 있게 보낸 노트예요. 끄거나 기간이 지나면 그 사람의 링크만 열리지 않아요.</p>' + body + '</section>')

    async def share_off(self, request: Request) -> Response:
        """설정 화면에서 공개 링크 끄기(폼)."""
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes/settings")
        form = await request.form()
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            return RedirectResponse("/notes/settings?at=shares&err=" + quote("요청이 만료됐어요. 다시 해 주세요.") + "#shares",
                                    status_code=303)
        ok = self._shares(self.r.vault_for(user)).revoke_token(str(form.get("token", "")))
        msg = "공개 링크를 껐어요." if ok else "이미 꺼진 링크예요."
        return RedirectResponse(f"/notes/settings?at=shares&ok={quote(msg)}#shares", status_code=303)

    def _shared(self, token: str):
        """토큰 → (공간 이름, 볼트, 노트 경로, 링크 항목). 없으면 None. 공간마다 따로 두므로 차례로 찾는다."""
        for name in self.r.spaces.names():
            try:
                vault = self.r.spaces.vault(name)
            except NoteError:
                continue
            e = Shares(vault.root).get(token)
            if e is not None:
                path = resolver(vault)(e)
                return (name, vault, path, e) if path else None
        return None

    @staticmethod
    def _public_headers(extra: str = "") -> dict[str, str]:
        return {"X-Frame-Options": "DENY", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                "X-Robots-Tag": "noindex, nofollow", "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'" + extra}

    async def public_note(self, request: Request) -> Response:
        """공개 링크로 여는 노트(로그인 없음, 읽기만). 다른 노트로 가는 링크·끼워 넣은 노트는 열지 않는다."""
        token = request.path_params["token"]
        if self._share_blocked(request):
            return HTMLResponse("잠시 뒤에 다시 열어 주세요.", status_code=429,
                                headers={**self._public_headers(), "Retry-After": "600"})
        hit = self._shared(token)
        if not hit:
            self._share_missed(request)
            page = ('<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="robots" content="noindex">'
                    '<meta name="viewport" content="width=device-width,initial-scale=1"><title>없는 링크</title>'
                    f'<style>{CSS}</style></head><body><main><div class="inner"><p class="empty">'
                    '링크가 꺼졌거나 노트가 지워졌어요.</p></div></main></body></html>')
            return HTMLResponse(page, status_code=404, headers=self._public_headers())
        space, vault, path, entry = hit
        if not self._share_open(request, token, entry):
            return self._share_ask()
        data = vault.read(path)

        def embed(target_: str, heading: str, size: str, depth: int) -> str | None:
            name = target_.rsplit("/", 1)[-1]
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in IMAGE_EXT and self._attachment(vault, target_):
                w = re.match(r"(\d{1,4})(?:x\d{1,4})?$", size)
                return (f'<img class="emb-img" src="/share/{token}/file?name={quote(target_)}" alt="{html.escape(name)}" '
                        f'loading="lazy"{f' width="{w.group(1)}"' if w else ""}>')
            return None

        kind = self._link_kind(SimpleNamespace(space=space), vault)
        titles = vault.index.titles()
        rendered = md_render(data["body"], embed)

        def link(m: re.Match) -> str:
            href, label = m.group(1), m.group(2)
            t = re.match(r"/notes/open\?title=([^\"#]+)", href)
            title = unquote(html.unescape(t.group(1))) if t else ""
            hit = titles.get(title.strip().lower()) if t else None
            if t and ((hit and hit.split("/", 1)[0] in SEALED_FOLDERS) or kind(title) == "secret"):
                return f'<span class="lk-secret">{I_LOCK}비공개</span>'
            return f"<span>{label}</span>"

        rendered = re.sub(r'<a href="(/[^"]*)"[^>]*>(.*?)</a>', link, rendered, flags=re.DOTALL)
        rendered = rendered.replace('<a href="http', '<a rel="noopener noreferrer nofollow" href="http')
        when = _day(data["properties"].get("updated") or data["properties"].get("created") or "")
        page = (f'<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="robots" content="noindex">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
                f'<title>{html.escape(data["title"])}</title><style>{CSS}</style></head><body>'
                f'<main><div class="inner"><h1 class="title">{html.escape(data["title"])}</h1>'
                f'<div class="meta">' + (f"<span>{when} 수정</span>" if when else "") + '<span>공개 링크로 공유된 노트</span></div>'
                f'<article class="body">{rendered}</article>'
                f'<p class="shfoot">{ICON}<span>NeuroNote</span></p></div></main></body></html>')
        return HTMLResponse(page, headers=self._public_headers())

    async def public_file(self, request: Request) -> Response:
        """공개 노트에 끼운 그림. 그 노트 본문에 있는 그림만 준다."""
        token = request.path_params["token"]
        if self._share_blocked(request):
            return Response("too many requests", status_code=429, headers={"Retry-After": "600"})
        hit = self._shared(token)
        name = request.query_params.get("name", "")
        if not hit:
            self._share_missed(request)
            return Response("not found", status_code=404)
        _, vault, path, entry = hit
        if not self._share_open(request, token, entry):
            return Response("not found", status_code=404)
        body = vault.read(path)["body"]
        allowed = {m.group(1).strip().lstrip("/").lower() for m in _EMBED_RE.finditer(body)}
        if name.strip().lstrip("/").lower() not in allowed:
            return Response("not found", status_code=404)
        f = self._attachment(vault, name)
        if not f:
            return Response("not found", status_code=404)
        with f.open("rb") as fh:
            mt = magic_mime(fh.read(16))
        if not mt:
            return Response("not an image", status_code=415)
        return FileResponse(f, media_type=mt, headers={
            "Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox", "Referrer-Policy": "no-referrer",
            "Cross-Origin-Resource-Policy": "same-origin", "X-Robots-Tag": "noindex"})

    # --- 본문 편집(WYSIWYG) ---
    @staticmethod
    def _editable(path: str) -> bool:
        top = path.split("/", 1)[0]
        return top not in SEALED_FOLDERS and top not in READ_ONLY_FOLDERS

    async def edit(self, request: Request) -> Response:
        """노트 본문을 웹 편집기로 고치는 화면. 저장은 /notes/edit POST(JSON)로 한다."""
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        try:
            data = vault.read(target(vault, request.query_params))
        except NoteError as e:
            return self._respond("오류", f'<p class="flash err">{html.escape(e.message)}</p><a href="/notes">← 노트</a>',
                                 user, request, 404)
        path = data["path"]
        if data.get("sealed") or not self._editable(path):
            return self._respond("편집", '<p class="flash err">이 노트는 웹에서 고칠 수 없어요.</p>'
                                 f'<a href="{note_url(vault, path)}">← 노트로</a>', user, request, 403)
        if vault.work_of(path):  # 노트 화면이 까닭과 '잠금 풀기'를 보인다
            return RedirectResponse(note_url(vault, path), status_code=303)
        sid = request.cookies.get(COOKIE, "")
        back = note_url(vault, path)
        no = f'<span class="nno">#{data["number"]}</span> ' if data.get("number") else ""
        verified = data["properties"].get("status") == "verified"
        main = (f'<div class="inner wide"><form id="nedit-form" data-path="{html.escape(path)}" '
                f'data-version="{html.escape(data["version"])}" data-csrf="{_csrf(sid)}">'
                f'<div class="nedit-head"><h1 class="title" style="margin:0">{no}{html.escape(data["title"])}'
                f' <span class="dot" title="저장하지 않은 변경">●</span></h1><span class="sp"></span>'
                f'<a class="gh" href="{back}">취소</a><button class="pri" type="submit" data-key="Ctrl+S">저장</button></div>'
                '<p class="tiny nedit-hint" style="margin:0 0 10px;color:var(--mut)">본문만 고쳐요(속성은 그대로). '
                '[[링크]]·가린 자리는 한 덩어리로 보이고 그대로 저장돼요. Ctrl+S로 저장. 아래 Markdown 탭에서 원문으로도 고칠 수 있어요.'
                + (' 검증된 노트라 고친 기록이 남아요.' if verified else "") + '</p>'
                '<div id="nedit-msg" class="flash" hidden></div>'
                f'<textarea id="nedit-src" hidden>{html.escape(data["body"])}</textarea>'
                '<div id="nedit"></div></form></div>'
                '<link rel="stylesheet" href="/notes/static/toastui-editor.css">'
                '<script src="/notes/static/toastui-editor.js" defer></script>'
                '<script src="/notes/static/note-edit.js" defer></script>')
        mhead = (f'<header class="mhead"><a href="{back}" aria-label="노트로 돌아가기">{I_BACK}</a>'
                 f'<div class="mt"><small>편집</small><b>{html.escape(data["title"])}</b></div></header>')
        return self._shell(request, user, f'편집: {data["title"]}', main, mhead=mhead, keep_copy=False)

    async def edit_save(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return JSONResponse({"error": "로그인이 풀렸어요. 다른 탭에서 다시 로그인한 뒤 저장을 눌러 주세요."}, status_code=401)
        sid = request.cookies.get(COOKIE, "")
        if not hmac.compare_digest(request.headers.get("X-CSRF", ""), _csrf(sid)):
            return JSONResponse({"error": "요청이 만료됐어요. 고친 내용을 복사해 두고 새로 고친 뒤 다시 저장해 주세요."},
                                status_code=403)
        try:
            d = json.loads(await request.body())
            path, version, base, body = (str(d["path"]), str(d["version"]), str(d["base"]), str(d["body"]))
            force = d.get("force") is True
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "잘못된 요청이에요."}, status_code=400)
        if not self._editable(path):
            return JSONResponse({"error": "이 노트는 웹에서 고칠 수 없어요."}, status_code=403)
        vault = self.r.vault_for(user)
        try:
            r = vault.edit_body(Agent(user.username, "full"), path=path, base_hash=version, base=base, body=body,
                                force=force)
        except Problems as p:
            msgs = " / ".join(f"[{rule_label(e.code)}] {e.message}" for e in p.items[:5])
            return JSONResponse({"error": f"저장 규칙에 맞지 않아 저장하지 않았어요: {msgs}",
                                 "problems": [{"code": e.code, "rule": rule_label(e.code), "message": e.message,
                                               **({"fix": e.fix} if e.fix else {})} for e in p.items],
                                 "can_force": True}, status_code=422)
        except NoteError as e:
            if e.code == "conflict":
                return JSONResponse({"error": "편집을 연 뒤에 이 노트가 바뀌었어요(AI나 다른 기기). 고친 내용을 복사해 두고 "
                                              "새로 고침해서 다시 고쳐 주세요."}, status_code=409)
            if e.code == "working":
                return JSONResponse({"error": e.message + " 고친 글을 복사해 두고, 끝난 뒤 노트를 다시 열어 고쳐 주세요."}, status_code=423)
            return JSONResponse({"error": e.message + (f" {e.fix}" if e.fix else "")},
                                status_code=400 if e.code != "not_found" else 404)
        return JSONResponse({"ok": True, "url": note_url(vault, r["path"]), "version": r["version"]})

    async def static_file(self, request: Request) -> Response:
        name = request.path_params["name"]
        if name not in EDITOR_FILES:
            return Response(status_code=404)
        return Response((STATIC / name).read_bytes(), media_type=EDITOR_FILES[name],
                        headers={"Cache-Control": "max-age=86400"})

    # --- 지우기·휴지통 ---
    async def delete(self, request: Request) -> Response:
        """지우기 확인 화면(GET)과 실제 지우기(POST). 지운 노트는 휴지통으로 간다."""
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        sid = request.cookies.get(COOKIE, "")
        error = ""
        if request.method == "POST":
            form = await request.form()
            path = str(form.get("path", ""))
            if not self.r._check_csrf(sid, form):
                error = "요청이 만료됐습니다. 다시 시도해 주세요."
            else:
                try:
                    r = vault.delete(Agent(user.username, "full"), note=path,
                                     base_hash=str(form.get("version", "")) or None,
                                     reason=str(form.get("reason", "")) or "웹 화면에서")
                    # 주소에 제목을 남기지 않는다: 번호만
                    what = f"#{r['number']} " if r.get("number") else ""
                    return RedirectResponse(f"/notes/trash?ok={quote(what + '휴지통으로 옮김')}", status_code=303)
                except NoteError as e:
                    error = e.message + (f" {e.fix}" if e.fix else "")
        try:
            if request.method != "POST":
                path = target(vault, request.query_params)
            data = vault.read(path)
        except NoteError as e:
            body = f'<div class="inner"><p class="flash err">{html.escape(e.message)}</p><a href="/notes">← 노트</a></div>'
            return self._shell(request, user, "삭제", body, status=404)
        if data.get("sealed"):
            body = '<div class="inner"><p class="flash err">비밀 노트는 웹에서 지울 수 없어요.</p></div>'
            return self._shell(request, user, "삭제", body, status=403)
        props = data["properties"]
        is_task = props.get("type") == "task"
        what = "일정" if is_task else "노트"
        no = f"#{data['number']} " if data.get("number") else ""
        bl = data.get("backlinks") or []
        warn = (f'<p class="lead">이 {what}를 가리키는 노트가 {len(bl)}개 있어요. 지우면 그 링크는 빈 링크가 돼요.</p>'
                if bl else "")
        back = (f"/schedule/edit?{ref_q(vault, data['path'])}" if is_task else self._orig_url(vault, data["path"]))
        main = (f'<div class="inner"><h1 class="title">{what} 지우기</h1>'
                + (f'<p class="flash err">{html.escape(error)}</p>' if error else "")
                + f'<div class="card"><p><b>{html.escape(no + data["title"])}</b></p>'
                f'<p class="tiny">{html.escape(data["path"])}</p></div>{warn}'
                f'<p class="lead">휴지통으로 옮겨요. {TRASH_DAYS}일 안에는 휴지통에서 원래 자리·번호 그대로 되돌릴 수 있어요.</p>'
                f'<form method="post" action="/notes/delete" class="form">'
                f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                f'<input type="hidden" name="path" value="{html.escape(data["path"])}">'
                f'<input type="hidden" name="version" value="{html.escape(data["version"])}">'
                f'<label>이유 (선택)<input type="text" name="reason" maxlength="300" placeholder="예: 중복, 잘못 만듦"></label>'
                f'<div class="row2"><button class="pri delgo">휴지통으로 옮기기</button>'
                f'<a class="gh" href="{back}">취소</a></div></form></div>')
        return self._shell(request, user, f"{what} 지우기", main)

    async def again(self, request: Request) -> Response:
        """수집함 노트를 AI에게 다시 정리하라고 돌려보내기(의견을 붙여 status를 new로)."""
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        sid = request.cookies.get(COOKIE, "")
        error = ""
        if request.method == "POST":
            form = await request.form()
            path = str(form.get("path", ""))
            if not self.r._check_csrf(sid, form):
                error = "요청이 만료됐습니다. 다시 시도해 주세요."
            else:
                try:
                    r = vault.reopen_inbox(user.username, path=path, base_hash=str(form.get("version", "")),
                                           comment=str(form.get("comment", "")))
                    return RedirectResponse(note_url(vault, r["path"]), status_code=303)
                except NoteError as e:
                    error = e.message
        try:
            if request.method != "POST":
                path = target(vault, request.query_params)
            data = vault.read(path)
        except NoteError as e:
            body = f'<div class="inner"><p class="flash err">{html.escape(e.message)}</p><a href="/notes">← 노트</a></div>'
            return self._shell(request, user, "다시 정리 요청", body, status=404)
        if not data["path"].startswith(INBOX + "/"):
            body = '<div class="inner"><p class="flash err">수집함 노트만 다시 정리 요청을 보낼 수 있어요.</p></div>'
            return self._shell(request, user, "다시 정리 요청", body, status=400)
        st = data["properties"].get("status")
        no = f"#{data['number']} " if data.get("number") else ""
        made = data["properties"].get("notes") or []
        made_html = (f'<p class="lead">이미 만든 노트: {_mark_links(_links(html.escape(", ".join(map(str, made)))), self._link_kind(user, vault))}. '
                     'AI는 새로 만들지 않고 이 노트를 고쳐요.</p>' if made else "")
        main = (f'<div class="inner"><h1 class="title">다시 정리 요청</h1>'
                + (f'<p class="flash err">{html.escape(error)}</p>' if error else "")
                + f'<div class="card"><p><b>{html.escape(no + data["title"])}</b></p>'
                f'<p class="tiny">{STATUS_KO[st] if st in ("done", "merged") else "정리 전"}</p></div>{made_html}'
                '<p class="lead">수집함 노트를 정리 전 상태로 돌리고 의견을 남겨요. AI에게 "수집함 정리해줘"라고 하면 '
                '의견대로 다시 정리해요.</p>'
                f'<form method="post" action="/notes/again" class="form">'
                f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                f'<input type="hidden" name="path" value="{html.escape(data["path"])}">'
                f'<input type="hidden" name="version" value="{html.escape(data["version"])}">'
                f'<label>의견{" (선택)" if st in ("done", "merged") else ""}<textarea name="comment" rows="4" maxlength="2000" '
                'placeholder="예: 회의록이 아니라 작업 방법 노트로 정리해 줘"></textarea></label>'
                f'<div class="row2"><button class="pri">다시 정리 요청</button>'
                f'<a class="gh" href="{self._orig_url(vault, data["path"])}">취소</a></div></form></div>')
        return self._shell(request, user, "다시 정리 요청", main)

    async def tidy(self, request: Request) -> Response:
        """수집함 노트를 사람이 정리됨으로 바꾸기. 내용을 옮긴 노트를 고르면 서로 잇는다."""
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        sid = request.cookies.get(COOKIE, "")
        error = into = ""
        if request.method == "POST":
            form = await request.form()
            path, into = str(form.get("path", "")), str(form.get("into", ""))
            if not self.r._check_csrf(sid, form):
                error = "요청이 만료됐습니다. 다시 시도해 주세요."
            else:
                try:
                    r = vault.tidy_inbox(user.username, path=path, base_hash=str(form.get("version", "")), into=into)
                    return RedirectResponse(note_url(vault, r["path"]), status_code=303)
                except NoteError as e:
                    error = e.message
        try:
            if request.method != "POST":
                path = target(vault, request.query_params)
            data = vault.read(path)
        except NoteError as e:
            body = f'<div class="inner"><p class="flash err">{html.escape(e.message)}</p><a href="/notes">← 노트</a></div>'
            return self._shell(request, user, "정리됨으로 표시", body, status=404)
        if not data["path"].startswith(INBOX + "/"):
            body = '<div class="inner"><p class="flash err">수집함 노트만 정리됨으로 바꿀 수 있어요.</p></div>'
            return self._shell(request, user, "정리됨으로 표시", body, status=400)
        no = f"#{data['number']} " if data.get("number") else ""
        options = "".join(
            f'<option value="{html.escape((f"#{d["number"]} " if d.get("number") else "") + d["title"])}">'
            for d in vault.index.recent(500) if d["path"].split("/", 1)[0] not in (INBOX, META))
        main = ('<div class="inner"><h1 class="title">정리됨으로 표시</h1>'
                + (f'<p class="flash err">{html.escape(error)}</p>' if error else "")
                + f'<div class="card"><p><b>{html.escape(no + data["title"])}</b></p></div>'
                f'<form method="post" action="/notes/tidy" class="form">'
                f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
                f'<input type="hidden" name="path" value="{html.escape(data["path"])}">'
                f'<input type="hidden" name="version" value="{html.escape(data["version"])}">'
                f'<label>합친 노트 <small>(선택)</small><input name="into" list="tidy-notes" autocomplete="off" '
                f'value="{html.escape(into)}" placeholder="제목이나 #번호"></label>'
                f'<datalist id="tidy-notes">{options}</datalist>'
                f'<div class="row2"><button class="pri">정리됨으로 표시</button>'
                f'<a class="gh" href="{note_url(vault, data["path"])}">취소</a></div></form></div>')
        return self._shell(request, user, "정리됨으로 표시", main)

    async def trash(self, request: Request) -> Response:
        """휴지통: 지운 노트·일정 목록. 고른 것 되돌리기, 고른 것 영구 삭제, 전체 비우기(영구 삭제는 확인 화면을 거친다)."""
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        vault = self.r.vault_for(user)
        who = Agent(user.username, "full")
        sid = request.cookies.get(COOKIE, "")
        q = request.query_params
        notice = f'<p class="flash">✓ {html.escape(q["ok"][:200])}</p>' if q.get("ok") else ""
        csrf = f'<input type="hidden" name="csrf" value="{_csrf(sid)}">'
        if request.method == "POST":
            form = await request.form()
            action = str(form.get("action", "restore"))
            ids = [str(x) for x in form.getlist("id") if str(x)]
            if not self.r._check_csrf(sid, form):
                notice = '<p class="flash err">요청이 만료됐습니다. 다시 시도해 주세요.</p>'
            elif action == "restore":
                if not ids:
                    notice = '<p class="flash err">되돌릴 항목을 골라 주세요.</p>'
                else:
                    done, errs = [], []
                    for tid in ids:
                        try:
                            done.append(vault.restore(who, tid))
                        except NoteError as e:
                            errs.append(e.message + (" " + e.fix if e.fix else ""))
                    if len(done) == 1 and not errs:
                        return RedirectResponse(note_url(vault, done[0]["path"]), status_code=303)
                    if done and not errs:
                        return RedirectResponse(f"/notes/trash?ok={quote(f'{len(done)}개 되돌림')}", status_code=303)
                    notice = ((f'<p class="flash">✓ {len(done)}개 되돌림</p>' if done else "")
                              + "".join(f'<p class="flash err">{html.escape(m)}</p>' for m in errs))
            elif action in ("erase", "empty"):
                every = action == "empty"
                if not every and not ids:
                    notice = '<p class="flash err">영구 삭제할 항목을 골라 주세요.</p>'
                elif form.get("confirm") == "1":
                    try:
                        n = vault.erase(who, None if every else ids)
                        return RedirectResponse(f"/notes/trash?ok={quote(f'{n}개 영구 삭제')}", status_code=303)
                    except NoteError as e:
                        notice = f'<p class="flash err">{html.escape(e.message)}</p>'
                else:  # 확인 화면
                    items = vault.trash()
                    pick = items if every else [m for m in items if m["id"] in set(ids)]
                    lis = "".join(f'<li>{html.escape((f"#{m["number"]} " if m.get("number") else "") + m.get("title", ""))}</li>'
                                  for m in pick[:50]) + (f"<li>… 외 {len(pick) - 50}개</li>" if len(pick) > 50 else "")
                    hidden = "".join(f'<input type="hidden" name="id" value="{html.escape(m["id"])}">' for m in pick)
                    main = (f'<div class="inner"><h1 class="title">{"휴지통 비우기" if every else "영구 삭제"}</h1>'
                            f'<p class="flash err">{len(pick)}개를 아주 지워요. 휴지통에서 되돌릴 수 없어요.</p>'
                            f'<ul class="tlist">{lis}</ul>'
                            f'<form method="post" action="/notes/trash" class="form">{csrf}{hidden}'
                            f'<input type="hidden" name="action" value="{action}"><input type="hidden" name="confirm" value="1">'
                            f'<div class="row2"><button class="pri delgo">{len(pick)}개 영구 삭제</button>'
                            f'<a class="gh" href="/notes/trash">취소</a></div></form></div>')
                    return self._shell(request, user, "휴지통", main, tab="settings")
        vault.purge_trash()
        items = vault.trash()
        rows = "".join(
            f'<label class="card trow"><input type="checkbox" name="id" value="{html.escape(m["id"])}" form="tsel">'
            f'<div class="tx"><b>{html.escape((f"#{m["number"]} " if m.get("number") else "") + m.get("title", ""))}</b>'
            f'<div class="tiny">{html.escape(m.get("path", ""))}</div>'
            f'<div class="tiny">{html.escape(_when(m.get("at", "")))} · {html.escape(m.get("by", ""))}'
            + (f' · {html.escape(m["reason"])}' if m.get("reason") else "") + '</div></div>'
            f'<button class="gh" form="tone" name="id" value="{html.escape(m["id"])}">되돌리기</button></label>'
            for m in items)
        bar = (f'<form id="tsel" method="post" action="/notes/trash" class="tbar">{csrf}'
               '<label class="tall"><input type="checkbox" data-checkall="id"> 모두 고르기</label>'
               '<button class="gh" name="action" value="restore">고른 것 되돌리기</button>'
               '<button class="gh" name="action" value="erase">고른 것 영구 삭제</button>'
               '<button class="gh delx2" name="action" value="empty">휴지통 비우기</button></form>'
               f'<form id="tone" method="post" action="/notes/trash" hidden>{csrf}'
               '<input type="hidden" name="action" value="restore"></form>') if items else ""
        main = (f'<div class="inner"><div class="phead"><h1 class="title">휴지통</h1></div>{notice}'
                f'<p class="lead">지운 노트·일정은 {TRASH_DAYS}일 동안 여기 남아요. 그 뒤엔 자동으로 비워져요.</p>'
                + (bar + rows if items else '<p class="empty">휴지통이 비었어요.</p>') + '</div>')
        return self._shell(request, user, "휴지통", main, tab="settings")

    async def secret(self, request: Request) -> Response:
        """비밀 노트 보기. 사람 계정(로그인)만, 자기 공간의 비밀 노트만. 기기·프록시에 사본을 남기지 않는다."""
        user = self.r._user(request)
        if not user:
            return RedirectResponse("/notes", status_code=303)
        left = self.r.accounts.secret_left(request.cookies.get(COOKIE, ""), user)
        if not left:
            return RedirectResponse(unlock_url(f"/notes/secret?{request.url.query}"), status_code=303)
        key = request.query_params.get("k", "")
        title = request.query_params.get("title", "")
        if title and not key:  # 예전 주소: 열쇠 주소로 넘긴다
            return RedirectResponse(_secret_url(title), status_code=301)
        full = self._secret_by_key(user, key)
        title = full.stem if full else ""
        vault = self.r.vault_for(user)
        if not full:
            body = (f'<p><a href="/notes">← 노트</a></p><h1 class="title">{html.escape(title)}</h1>'
                    '<p class="empty">비밀 노트를 찾지 못했습니다.</p>')
            return self._shell(request, user, "없는 노트", f'<div class="inner">{body}</div>', status=404,
                               keep_copy=False)
        props_d, text = _split(full.read_text(encoding="utf-8"))
        props = _secret_values(props_d)
        rendered, toc = _outline(_mark_links(md_render(text), self._link_kind(user, vault)))
        main = (f'<div class="inner"><nav aria-label="경로" class="crumb"><a href="/collect/secret">{I_LOCK} 비밀 노트</a></nav>'
                f'<h1 class="title">{html.escape(full.stem)}</h1>'
                '<div class="meta"><span class="pill long">이 화면은 기기에 사본을 남기지 않습니다</span>'
                + (f'<a class="gh" href="/collect/secret/edit?t={quote(full.stem, safe="")}">비밀 작업실에서 고치기</a>'
                   if user.reviewer else "") + '</div>'
                + (f'<details class="props svals" open><summary>값</summary><dl>{props}</dl></details>' if props else "")
                + f'<article class="body">{rendered}</article></div>')
        g, center, cards = self._secret_graph(user, vault, full)
        gq = _secret_url(full.stem).split("?", 1)[1]
        right = self._side([self._subgraph(user, vault, center, depth=d, g=g) for d in (1, 2)], gq, toc,
                           f'<section><h3>이 노트를 가리키는 노트 {len(cards)}</h3>'
                           + ("".join(f'<a class="card" href="{url}"><b>{html.escape(t)}</b><div class="tiny">{html.escape(k)}</div></a>'
                                      for url, t, k in cards[:50]) or '<p class="empty">아직 없어요.</p>') + "</section>")
        mhead = (f'<header class="mhead"><a href="/notes" aria-label="노트 목록으로">{I_BACK}</a>'
                 f'<div class="mt"><small>비밀 노트</small><b>{html.escape(full.stem)}</b></div>'
                 f'<a href="/notes/graph?{gq}" aria-label="연결 그래프 보기">{I_GRAPH}</a></header>')
        page = self._shell(request, user, full.stem, main, left=self._tree(vault, self._mode(request)), right=right,
                           mhead=mhead, keep_copy=False)
        if user.secret_lock:  # 열어 둔 채 자리를 비워도 시간이 지나면 스스로 인증 화면으로 넘어간다
            page.headers["Refresh"] = str(int(left) + 1)
        return page

    # --- 연결 그래프 ---
    def _graph(self, vault) -> dict:
        """공간 전체 그래프(노트·링크). 색인이 바뀔 때만 다시 만든다."""
        key = vault.index.version()
        with self._glock:
            hit = self._gcache.get(id(vault))
            if hit and hit[0] == key:
                return hit[1]
        rows = vault.index.link_rows()
        titles = vault.index.titles()
        view = vault.areas()
        nums = {p: no for p, no, *_ in vault.index.numbers()}
        texts = vault.index.texts()
        nodes: dict[str, dict] = {}
        for r in rows:
            nodes[r["path"]] = {"id": r["path"], "t": r["title"], "k": "note",
                                "f": FOLDER_GROUP.get(r["path"].split("/", 1)[0], "note"),
                                "h": note_url(vault, r["path"]),
                                "st": _status_ko(r["status"], vault.needs_approval(r["path"])), "ty": KIND_KO.get(r["type"] or "", ""),
                                "m": _plain(r["summary"] or "")[:120], "no": nums.get(r["path"]) or 0,
                                "a": view.path_of(view.area_of(r["path"])),
                                "al": " ".join(texts.get(r["path"], {}).get("aliases", ()))[:200]}
        adj: dict[str, set[str]] = {k: set() for k in nodes}
        sadj: dict[str, set[str]] = {k: set() for k in nodes}  # 출처(source) 링크
        for r in rows:
            for t, a in [*((x, adj) for x in r["links"]), *((x, sadj) for x in r.get("src", ()))]:
                p = titles.get(t.lower())
                if p in nodes:
                    tid = p
                else:
                    tid = "t:" + t.lower()
                    nodes.setdefault(tid, {"id": tid, "t": t, "k": "ext", "f": "", "st": "", "ty": "", "m": "", "no": 0, "a": "", "al": "",
                                           "h": f"/notes/open?title={quote(t)}"})
                    adj.setdefault(tid, set())
                    sadj.setdefault(tid, set())
                if tid != r["path"]:
                    a.setdefault(r["path"], set()).add(tid)
                    a.setdefault(tid, set()).add(r["path"])
        # 계층 정렬용 위 노트 후보: 노트·일정은 프로젝트 → 고객사, 프로젝트는 고객사
        up: dict[str, list[str]] = {}
        for r in rows:
            top = r["path"].split("/", 1)[0]
            if top in (CUSTOMERS, HUBS, AREAS):
                continue
            cand = [(t, CUSTOMERS) for t in r["customer"]]
            if top != PROJECTS:
                cand = [(t, PROJECTS) for t in r["project"]] + cand
            up[r["path"]] = [q for t, f in cand if (q := titles.get(t.lower())) in nodes and q.startswith(f + "/")]
        # 영역 색: 이름으로 정한 추천 색(두 테마 모두에서 보이고 서로 겹치지 않게)
        areas: list[dict] = []
        for a in view.tree():
            col = candidates(a["name"], [x["c"] for x in areas], "both", 1)
            areas.append({"p": a["path"], "t": a["name"], "d": a["depth"], "n": a["notes_with_children"],
                          "past": a["state"] == "past", "c": col[0] if col else "#8a918d"})
        hidden = {r["path"] for r in rows if _tucked(r)}
        found = graph_check.check({k: n for k, n in nodes.items() if n["k"] == "note"}, adj, sadj, texts, hidden)
        g = {"nodes": nodes, "adj": adj, "sadj": sadj, "hidden": hidden, "areas": areas, "check": found, "up": up}
        with self._glock:
            self._gcache[id(vault)] = (key, g)
        return g

    def _secret_graph(self, user, vault, full: Path) -> tuple[dict, str, list[tuple[str, str, str]]]:
        """비밀 노트를 가운데에 둘 그래프: (그래프, 가운데 점, 가리키는 노트 카드).
        비밀 노트가 거는 링크는 색인에 없으므로 그때 파일에서 읽어 사본에만 더한다(공용 그래프 캐시에는 넣지 않는다)."""
        base, titles = self._graph(vault), vault.index.titles()
        root = self._secret_root(user)
        files = {p.stem.lower(): p for p in sorted(root.rglob("*.md"), reverse=True)
                 if not any(part.startswith(".") for part in p.relative_to(root).parts)
                 and root.resolve() in p.resolve().parents} if root else {}
        files[full.stem.lower()] = full

        def secret_of(title: str) -> str:
            """링크가 가리키는 비밀 노트(소문자 이름). 보통 노트나 없는 노트면 빈 글자."""
            name = _secret_name(title).lower()
            return name if titles.get(title.strip().lower()) not in base["nodes"] and name in files else ""

        def ext(k: str, title: str) -> dict:
            return {"id": k, "t": title, "k": "ext", "f": "", "st": "", "ty": "", "m": "", "no": 0, "a": "", "al": "",
                    "h": f"/notes/open?title={quote(title)}"}

        # [[이름]]과 [[폴더/이름]]처럼 적는 법이 달라 여러 점으로 나뉜 비밀 노트를 한 점(s:이름)으로 모은다
        nodes: dict[str, dict] = {}
        new: dict[str, str] = {}
        for k, n in base["nodes"].items():
            sec = secret_of(n["t"]) if n["k"] == "ext" else ""
            new[k] = f"s:{sec}" if sec else k
            nodes.setdefault(new[k], ext(new[k], files[sec].stem) if sec else n)
        center = f"s:{full.stem.lower()}"
        nodes.setdefault(center, ext(center, full.stem))
        adj: dict[str, set[str]] = {k: set() for k in nodes}
        sadj: dict[str, set[str]] = {k: set() for k in nodes}
        for old, out in ((base["adj"], adj), (base["sadj"], sadj)):
            for k, v in old.items():
                out[new[k]] |= {new[x] for x in v}

        cards = []
        for r in vault.index.link_rows():
            if any(secret_of(t) == full.stem.lower() for t in (*r["links"], *r["src"])):
                cards.append((note_url(vault, r["path"]), r["title"],
                              KIND_KO.get(r["type"] or "", "") or FOLDER_KO.get(r["path"].split("/", 1)[0], "")))
        for name, p in sorted(files.items()):
            try:
                props, text = _split(p.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
            me = f"s:{name}"
            for t in [*body_links(text), *(x for v in props.values() for x in link_targets(v))]:
                sec, path = secret_of(t), titles.get(t.lower())
                to = f"s:{sec}" if sec else path if path in base["nodes"] else f"t:{t.lower()}"
                if to == me or center not in (me, to):
                    continue  # 이 노트와 이어진 링크만 더한다
                for k, title in ((me, p.stem), (to, files[sec].stem if sec else t)):
                    nodes.setdefault(k, ext(k, title))
                    adj.setdefault(k, set())
                    sadj.setdefault(k, set())
                adj[me].add(to)
                adj[to].add(me)
                card = (_secret_url(p.stem), p.stem, "비밀 노트")
                if to == center and card not in cards:
                    cards.append(card)
        return {**base, "nodes": nodes, "adj": adj, "sadj": sadj}, center, cards

    def _subgraph(self, user, vault, center: str | None, depth: int = 1, everything: bool = False,
                  show: frozenset[str] | None = None, g: dict | None = None) -> dict:
        """show: 켠 표시 항목(GRAPH_FILTERS 키). 없으면 기본값. g: 비밀 노트를 더한 그래프(없으면 공용)."""
        g = g or self._graph(vault)
        nodes = g["nodes"]
        show = GRAPH_DEFAULT if show is None else show
        secrets = self._secret_stems(user)

        def kind(k: str) -> str:
            n = nodes[k]
            if n["k"] != "ext":
                return "note"
            return "secret" if n["t"].rsplit("/", 1)[-1].lower() in secrets else "missing"

        off = {f for key, (folder, _) in GRAPH_FILTERS.items() if folder and key not in show for f in (folder,)}
        hidden = {k for k, n in nodes.items() if n["k"] == "note" and k.split("/", 1)[0] in off}
        if "missing" not in show:
            hidden |= {k for k, n in nodes.items() if n["k"] == "ext" and kind(k) == "missing"}
        # 정리된 수집함 노트도 빼고 잇는다. 지금 보는 노트는 늘 가운데에 둔다.
        # 영역 노트는 분류라 선을 긋지 않는다. 본문 링크도 없으면 떠 있는 점일 뿐이라 뺀다(영역은 색·필터·묶기로 본다).
        bare = {k for k in nodes if k.split("/", 1)[0] == AREAS and not g["adj"].get(k)}
        hidden = (hidden | g["hidden"] | bare) - {center}
        src_on = "source" in show
        adj = {k: {n for n in (v | (g["sadj"].get(k, set()) if src_on else set())) if n not in hidden}
               for k, v in g["adj"].items() if k not in hidden}
        if everything or not center or center not in nodes:
            keep = [k for k in nodes if k not in hidden and (adj.get(k) or (nodes[k]["k"] == "note" and "orphan" in show)
                                                              or k == center)]
        else:
            seen = {center: 0}
            dq = deque([center])
            while dq:
                cur = dq.popleft()
                if seen[cur] >= depth:
                    continue
                for n in sorted(adj.get(cur, ())):
                    if n not in seen:
                        seen[n] = seen[cur] + 1
                        dq.append(n)
            keep = list(seen)
        idx = {k: i for i, k in enumerate(keep)}
        out_nodes = []
        for k in keep:
            n = dict(nodes[k])
            if n["k"] == "ext":
                n["k"] = kind(k)
                n["ty"] = "비밀 노트" if n["k"] == "secret" else "아직 없는 노트"
                if n["k"] == "secret":
                    n["h"] = _secret_url(n["t"])
            n["d"] = len(adj.get(k, ()))
            n["c"] = k == center
            n["u"] = next((idx[q] for q in g["up"].get(k, ()) if q in idx), -1)
            del n["id"]
            out_nodes.append(n)
        edges = sorted({(min(idx[a], idx[b]), max(idx[a], idx[b])) for a in keep for b in adj.get(a, ()) if b in idx})
        return {"nodes": out_nodes, "edges": [list(e) for e in edges]}

    def _check_panel(self, vault, g: dict, is_open: bool, missing: str) -> str:
        """점검 모드 옆 칸: 빠진 연결(missing), 고립 노트·약한 연결(이어 볼 노트 제안)·허브 후보·설명 없는 허브."""
        e, nodes, chk = html.escape, g["nodes"], g["check"]

        def name(p: str) -> str:
            n = nodes[p]
            return (f'<button type="button" class="gct" data-h="{e(n["h"])}">'
                    + (f'<small>#{n["no"]}</small> ' if n["no"] else "") + f'{e(n["t"])}</button>')

        def item(it: dict) -> str:
            p = it["path"]
            extra = f'<span class="pill">{it["n"]}개</span>' if "n" in it else ""
            if self._editable(p) and "sug" in it:
                extra += f'<a class="gce" href="/notes/edit?{ref_q(vault, p)}">편집</a>'
            sug = "".join(f'<button type="button" class="gcs" data-h="{e(nodes[p]["h"])}" data-to="{e(nodes[x["path"]]["h"])}">'
                          f'<b>{e(nodes[x["path"]]["t"])}</b><small>{e(x["why"])}</small></button>' for x in it.get("sug", ()))
            return f'<div class="gci"><div class="row">{name(p)}{extra}</div>{sug}</div>'

        out = []
        for key, label, desc in (
                ("isolated", "고립 노트", "어디로도 이어지지 않은 노트예요."),
                ("weak", "약한 연결", "허브·고객사·프로젝트에만 걸려 있고, 다른 내용 노트와는 이어지지 않았어요."),
                ("hubs", "허브 후보", f"허브가 아닌데 내용 노트 {graph_check.HUB_MIN}개 이상과 이어져 있어요. 길잡이 노트로 다듬어 볼 만해요."),
                ("nohub", "설명 없는 허브", "허브인데 요약이 비어 있어요. 한두 줄이라도 적어 두면 길잡이가 돼요.")):
            items = chk[key]
            top = graph_check.MAX_ITEMS
            body = "".join(item(i) for i in items[:top]) or '<p class="tiny">없어요 ✓</p>'
            if len(items) > top:
                body += f'<p class="tiny">외 {len(items) - top}개</p>'
            out.append(f'<details{" open" if items else ""} data-sec="{key}"><summary>{label}<span class="n">{len(items)}</span></summary>'
                       f'<p class="tiny">{desc}</p>{body}</details>')
        return (f'<aside class="gcheck" aria-label="그래프 점검"{"" if is_open else " hidden"}><div class="gch"><b>점검</b>'
                '<button type="button" class="gcx" aria-label="점검 닫기">✕</button></div>'
                + missing + "".join(out) + '<p class="tiny"><a href="/notes/lint">볼트 점검 전체 보기</a></p></aside>')

    def _space_box(self, user) -> str:
        """설정의 '저장 공간': 내 공간이 쓴 양과 한도."""
        from .quota import BAR_CSS, Room, size_ko

        q = self.r.members.quotas
        u = q.measure(user.space)
        room = Room(q.limit(user.space), u.total)
        raw = u.raw.bytes if u.raw else 0
        rows = "".join(f"<li><span>{k}</span><span>{human(n)}</span></li>" for k, n in (
            ("넣은 원본 (녹음·파일)", raw), ("첨부 파일", u.attach.bytes), ("노트와 변경 이력", u.total - raw - u.attach.bytes)))
        side, foot = ("", "") if not room.limit else (
            f"<span>{size_ko(room.limit)} 중 {min(100, room.percent)}%</span>",
            '<p class="tiny">다 차면 파일은 넣을 수 없지만 글은 계속 저장돼요. 더 필요하면 관리자에게 말해 주세요.</p>')
        return (f'<section class="setbox" id="space"><style>{BAR_CSS}.u2{{list-style:none;padding:0;margin:14px 0 0;font-size:14px}}'
                '.u2 li{display:flex;justify-content:space-between;border-top:1px solid var(--line);padding:9px 0}.u2 li:first-child{border-top:0}'
                '.qm{display:flex;justify-content:space-between;align-items:baseline}.qm b{font-size:20px}.qm span{color:var(--mut);font-size:14px}</style>'
                f'<h2>저장 공간</h2><div class="qm"><b>{human(room.used)}</b>{side}</div>{room.bar()}<ul class="u2">{rows}</ul>{foot}</section>')

    async def settings(self, request: Request) -> Response:
        """회원 설정. 일정 칸은 계정(공간)에 저장돼 모든 기기에 같고, 단축키 칸은 이 브라우저(localStorage)에만 둔다."""
        from .schedule_page import settings_forms

        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes/settings")
        qp = request.query_params
        notice = ""
        if qp.get("ok"):
            notice = f'<p class="flash">✓ {html.escape(qp["ok"][:200])}</p>'
        elif qp.get("err"):
            notice = f'<p class="flash err">{html.escape(qp["err"][:200])}</p>'
        sched = settings_forms(self.r.vault_for(user), request.cookies.get(COOKIE, ""))
        from .areas_page import area_forms

        areas = area_forms(self.r.vault_for(user), request.cookies.get(COOKIE, ""))
        rows = "".join(f'<tr><td>{html.escape(w)}</td><td>{"".join(f"<kbd>{html.escape(k)}</kbd>" for k in keys)}</td></tr>'
                       for w, *keys in SHORTCUTS)
        e = html.escape
        csrf = f'<input type="hidden" name="csrf" value="{_csrf(request.cookies.get(COOKIE, ""))}">'
        grade = {"read": "읽기", "draft": "초안 쓰기", "full": "전체"}
        rm = ('<button class="gh" name="action" value="remove">사진 지우기</button>' if user.avatar else "")
        prof = (f'<section class="setbox" id="profile"><h2>내 계정</h2>{notice if qp.get("at") == "profile" else ""}'
                f'<div class="prof"><span class="avatar">{self._avatar(user)}</span>'
                f'<div class="pinfo"><b>{e(user.display)}</b><small>아이디 {e(user.username)} · 공간 {e(self._space_label(user))} · 권한 '
                f'{e(grade.get(user.grade, user.grade))} · AI 연결 {e(grade.get(user.mcp_grade, user.mcp_grade))}'
                f'{" · 관리자" if user.admin else ""}</small></div>'
                f'<form method="post" action="/notes/settings/avatar" enctype="multipart/form-data" class="avform">{csrf}'
                '<label class="gh upl">사진 고르기<input type="file" name="photo" accept="image/png,image/jpeg,image/webp,image/*"></label>'
                f'<button class="pri" name="action" value="upload">올리기</button>{rm}</form></div>'
                '<p class="tiny">사진을 고르면 위치와 크기를 맞추는 창이 열리고, 적용을 누르면 바로 올라가요. 동그라미 크기로 잘라 파일을 최대한 작게 줄여 올려요.</p>'
                f'<form method="post" action="/notes/settings/profile" class="nickf">{csrf}'
                f'<label for="nick">닉네임</label><input id="nick" name="nickname" value="{e(user.nickname)}" maxlength="20" '
                f'placeholder="{e(user.username)}"><button class="pri">저장</button></form>'
                '<p class="tiny">화면에 보이는 이름이에요. 비워 두면 아이디가 보여요. 로그인은 계속 아이디로 해요.</p></section>')
        from .security_page import connections_box, security_box

        sec = security_box(self.r, request, user, notice if qp.get("at") == "security" else "")
        conn = connections_box(self.r, request, user, notice if qp.get("at") == "connections" else "")
        leave = self.r.joins.box(request, user, notice if qp.get("at") == "leave" else "") if self.r.joins else ""
        from .claude_page import claude_box

        claude = claude_box(self.r, request, user, notice if qp.get("at") == "claude" else "")
        space = await run_in_threadpool(self._space_box, user)
        lint = (f'''<section class="setbox" id="lint"><h2>볼트 점검</h2><p class="lead">깨진 링크·빠진 속성처럼 노트에서 손볼 곳을 모아 보여 줘요.</p>
{self._lint_line(self.r.vault_for(user))}<p><a class="gh" href="/notes/lint">점검 결과 보기</a></p></section>''')
        keys = f'''<section class="setbox" id="keys"><h2>단축키</h2><p class="lead">이 기기(브라우저)에만 적용돼요.</p>
<label class="tgl"><input type="checkbox" id="opt-khint" checked><span class="sw" aria-hidden="true"></span>
<span><b>단축키 힌트 보기</b><small>Ctrl·Alt·Ctrl+Alt를 누르고 있으면 화면의 버튼 옆에 단축키를 띄워요. 꺼도 단축키는 그대로 써요.</small></span></label>
<table class="ktable"><thead><tr><th>기능</th><th>단축키</th></tr></thead><tbody>{rows}</tbody></table></section>'''
        trash = (f'<section class="setbox" id="trash"><h2>휴지통</h2><p class="tiny">지운 노트·일정은 {TRASH_DAYS}일 동안 남아 되돌릴 수 있어요.</p>'
                 '<a class="gh" href="/notes/trash">휴지통 열기</a></section>')
        alerts = ('<section class="setbox" id="alerts"><h2>알림</h2><p class="lead">알림 받을 기기와 조용한 시간을 정해요.</p>'
                  '<a class="gh" href="/alerts">알림 화면 열기</a></section>') if getattr(self.r, "push", None) else ""
        at = qp.get("at") or ("sched" if notice else "")  # 일정 저장은 at 없이 돌아온다
        boxes = {
            "profile": prof, "space": space, "leave": leave, "security": sec, "connections": conn, "claude": claude,
            "areas": '<section class="setbox sched-set" id="areas"><h2>영역</h2><p class="lead">노트·일정을 개인/업무와 그 아래 소속·주제로 나눠요.</p>'
                     f'{notice if at == "areas" else ""}{areas}</section>',
            "sched": '<section class="setbox sched-set" id="sched"><h2>일정</h2><p class="lead">내 계정에 저장돼 모든 기기에 같이 적용돼요.</p>'
                     f'{notice if at == "sched" else ""}{sched}</section>',
            "alerts": alerts, "lint": lint, "shares": self._shares_box(request, user, notice if at == "shares" else ""),
            "trash": trash, "keys": keys}
        links = (("저장 규칙 설정", "볼트 점검 화면", "무시하고 저장 규칙", "/notes/lint#rules"),)
        main = ('<div class="inner wide"><div class="phead"><h1 class="title">설정</h1></div>'
                + settings_page.render(boxes, at=at, links=links) + "</div>")
        return self._shell(request, user, "설정", main, tab="settings")

    async def avatar(self, request: Request) -> Response:
        """내 프로필 사진. 주소에 버전이 붙어 있어 오래 캐시해도 된다."""
        from .accounts import avatar_type

        user = self.r._user(request)
        data = self.r.accounts.get_avatar(user.username) if user else None
        if not data:
            return Response(status_code=404)
        mime = avatar_type(data)
        if not mime:
            return Response(status_code=404)
        return Response(data, media_type=mime, headers={
            "Cache-Control": "private, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox", "Cross-Origin-Resource-Policy": "same-origin",
            "Content-Disposition": 'inline; filename="avatar"'})

    async def profile_save(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes/settings")
        form = await request.form(max_files=0, max_fields=4, max_part_size=4096)
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            q = {"err": "요청이 만료됐습니다. 다시 시도해 주세요."}
        else:
            try:
                nick = self.r.accounts.set_nickname(user.username, str(form.get("nickname", "")))
                q = {"ok": f"닉네임: {nick}" if nick else "닉네임을 지웠어요(아이디로 보여요)."}
            except ValueError as ex:
                q = {"err": str(ex)}
        q["at"] = "profile"
        return RedirectResponse(f"/notes/settings?{urlencode(q)}#profile", status_code=303)

    async def avatar_save(self, request: Request) -> Response:
        from .accounts import AVATAR_MAX, avatar_type

        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes/settings")
        if request_too_big(request.headers, AVATAR_MAX + 64 * 1024):
            return RedirectResponse("/notes/settings?" + urlencode(
                {"err": "사진이 너무 큽니다(300KB 이하).", "at": "profile"}) + "#profile", status_code=303)
        form = await request.form(max_files=1, max_fields=4, max_part_size=4096)
        if not self.r._check_csrf(request.cookies.get(COOKIE, ""), form):
            q = {"err": "요청이 만료됐습니다. 다시 시도해 주세요."}
        elif form.get("action") == "remove":
            self.r.accounts.set_avatar(user.username, None)
            q = {"ok": "프로필 사진을 지웠어요."}
        else:
            f = form.get("photo")
            data = await f.read(AVATAR_MAX + 1) if f is not None and hasattr(f, "read") else b""
            if not data:
                q = {"err": "사진을 먼저 골라 주세요."}
            elif len(data) > AVATAR_MAX or not avatar_type(data):
                q = {"err": "사진은 PNG·JPEG·WebP, 300KB 이하만 됩니다."}
            else:
                self.r.accounts.set_avatar(user.username, data)
                q = {"ok": "프로필 사진을 바꿨어요."}
        q["at"] = "profile"
        return RedirectResponse(f"/notes/settings?{urlencode(q)}#profile", status_code=303)

    async def graph(self, request: Request) -> Response:
        user = self.r._user(request)
        if not user:
            return self.r._login_page(next_="/notes")
        key, left = request.query_params.get("k", ""), 0.0  # k: 비밀 노트 열쇠. 비밀 노트 화면과 같은 인증을 거친다
        if key:
            left = self.r.accounts.secret_left(request.cookies.get(COOKIE, ""), user)
            if not left:
                return RedirectResponse(unlock_url(f"/notes/graph?{request.url.query}"), status_code=303)
        vault = self.r.vault_for(user)
        vault.maybe_sync()
        secret = self._secret_by_key(user, key)
        try:
            path = target(vault, request.query_params) if (request.query_params.get("n")
                                                            or request.query_params.get("path")) else ""
        except NoteError:
            path = ""
        if path and not request.query_params.get("n"):
            try:
                path = vault.locate(path)
            except NoteError:
                path = ""
        mode = request.query_params.get("mode", "")
        depth = 2 if request.query_params.get("depth") == "2" else 1
        raw = request.query_params.get("show")
        show = GRAPH_DEFAULT if raw is None else frozenset(x for x in raw.split(",") if x in GRAPH_FILTERS)
        g0 = self._graph(vault)
        center = path if path in g0["nodes"] else None
        if secret:
            g0, center, _ = self._secret_graph(user, vault, secret)
        everything = mode == "all" or center is None
        data = self._subgraph(user, vault, center, depth=depth, everything=everything, show=show, g=g0)
        data["areas"] = g0["areas"]
        title = g0["nodes"][center]["t"] if center else "전체 노트"

        def href(**kw) -> str:
            q = {"k": key if secret else "", "n": vault.ref_of(path) if path and not secret else "", "mode": mode, "depth": str(depth)}
            if raw is not None:
                q["show"] = ",".join(k for k in GRAPH_FILTERS if k in show) or "-"
            q.update(kw)
            return "/notes/graph?" + "&".join(f"{k}={quote(v)}" for k, v in q.items() if v)

        def toggle(key: str) -> str:
            nxt = show ^ {key}
            return href(show=",".join(k for k in GRAPH_FILTERS if k in nxt) or "-")

        n_off = sum(1 for k in GRAPH_FILTERS if k not in show)
        chips = "".join(f'<a class="{"on" if k in show else ""}" href="{toggle(k)}" aria-pressed="{str(k in show).lower()}">'
                        f'{lbl}</a>' for k, (_, lbl) in GRAPH_FILTERS.items())
        filt = (f'<details class="gfilt gshow"><summary>표시 설정<span class="n">{n_off}개 숨김</span></summary>'
                f'<div class="gpanel"><div class="fchips">{chips}</div><p>끈 항목은 그래프에서 빠져요. '
                f'<a href="{href(show=",".join(sorted(GRAPH_DEFAULT)))}">기본값으로</a></p></div></details>')

        sort = ('<details class="gfilt gsort"><summary>정렬<span class="n">자동 배치</span></summary><div class="gpanel"><div class="fchips">'
                + "".join(f'<button type="button" data-lay="{k}" title="{tip}">{v}</button>' for k, v, tip in (
                    ("force", "자동 배치", "이어진 노트끼리 가까이"),
                    *([] if everything else [("rings", "단계별", "가운데 노트에서 몇 단계 떨어졌는지")]),
                    ("tree", "계층", "고객사 › 프로젝트 › 노트")))
                + '</div><h4>묶기</h4><div class="fchips">'
                + "".join(f'<button type="button" data-grp="{k}">{v}</button>' for k, v in (
                    ("none", "묶지 않음"), ("hub", "허브별"), ("customer", "고객사별"), ("project", "프로젝트별"), ("area", "영역별"), ("folder", "폴더별")))
                + '</div><div class="fchips fold"><button type="button" data-fold="all">모두 접기</button>'
                '<button type="button" data-fold="none">모두 펼치기</button></div>'
                + ('<p>점을 끌면 이어진 점이 함께 움직여요. ' if not everything else '<p>점을 끌어 옮기면 그 자리에 고정돼요. 두 번 누르면 고정을 풀어요. ')
                + '자동 배치를 다시 누르면 처음부터 펼쳐요. 단계별·계층에서 끌어 옮긴 자리는 기억하지 않아요. '
                '묶음 이름을 누르면 그 묶음이 점 하나로 접히고, 접힌 점을 누르면 다시 펼쳐져요. 묶음은 끌어서 통째로 옮길 수 있어요.</p></div></details>')
        find = ('<input type="search" class="gq" placeholder="그래프에서 찾기" aria-label="그래프에서 노트 찾기" autocomplete="off" '
                'title="제목·별칭·요약·번호(#12)로 찾아요">')
        rows = "".join(f'<button type="button" data-area="{html.escape(a["p"])}" class="dp{min(a["d"], 4)}">'
                       f'<i style="background:{a["c"]}"></i>{html.escape(a["t"])}{" (지난)" if a["past"] else ""}'
                       f'<small>{a["n"]}</small></button>' for a in g0["areas"])
        area = ('<details class="gfilt garea"><summary>영역<span class="n">전체</span></summary><div class="gpanel">'
                f'<div class="alist"><button type="button" data-area="">전체</button>{rows}</div>'
                '<h4>점 색</h4><div class="fchips"><button type="button" data-color="kind">종류별</button>'
                '<button type="button" data-color="area">영역별</button></div>'
                '<p>영역을 고르면 그 아래 영역까지 함께 보여요. 이어진 허브·고객사·프로젝트는 흐리게 남겨요.</p></div></details>')
        n_chk = len(g0["check"]["isolated"]) + len(g0["check"]["weak"])
        chk_n = f'<span class="n">{n_chk}</span>' if n_chk else ""
        chk_on = everything and request.query_params.get("check") == "1"
        chk = (f'<button type="button" class="gchk" aria-pressed="{str(chk_on).lower()}">점검{chk_n}</button>' if everything
               else f'<a class="gchk" href="{href(mode="all", check="1")}">점검{chk_n}</a>')
        panel = ""
        if everything:
            missing = missing_view.panel(vault, _csrf(request.cookies.get(COOKIE, "")), bool(self.r.accounts and self.r.accounts.claude(user.username)),
                                         request.query_params.get("mlerr", ""))
            panel = self._check_panel(vault, g0, chk_on, missing)
        seg = ""
        if center:
            seg = (f'<span class="seg"><a{" class=on" if not everything else ""} href="{href(mode="")}">이 노트 주변</a>'
                   f'<a{" class=on" if everything else ""} href="{href(mode="all")}">전체 노트</a></span>')
            if not everything:
                seg += (f'<span class="gdist"><span class="lbl">거리</span><span class="seg"><a{" class=on" if depth == 1 else ""} '
                        f'href="{href(depth="1")}">1단계</a><a{" class=on" if depth == 2 else ""} '
                        f'href="{href(depth="2")}">2단계</a></span></span>')
        back = (f'<a href="{_secret_url(secret.stem) if secret else note_url(vault, path)}" aria-label="노트로 돌아가기">{I_BACK}</a>' if center
                else f'<a href="/notes" aria-label="노트 목록으로">{I_BACK}</a>')
        legend = "".join(f'<button type="button" data-cat="{k}" aria-pressed="true"><i class="{k}"></i>{v}</button>' for k, v in (
            ("note", "노트·개념"), ("customer", "고객사"), ("project", "프로젝트"), ("hub", "허브"), ("log", "기록"),
            ("task", "일정"), ("inbox", "수집함"), ("missing", "아직 없는 노트"), ("secret", "비밀 노트")))
        main = (f'<div class="gpage"><div class="gbar"><span class="dk">{back}</span><span class="ttl"><span class="dk">{html.escape(title)} </span>'
                f'<span class="chip gcount">{len(data["nodes"])}개</span></span>{seg}{find}<span class="gbtns">{area}{sort}{filt}{chk}</span></div><div class="gmain">'
                f'<div class="gbox" data-graph="full"><script type="application/json" class="gdata">{_json_attr(data)}</script>'
                f'<details class="legend" open><summary>색인</summary><div class="lgi">{legend}</div></details><div class="zoom"><button type="button" data-z="in" aria-label="확대">+</button>'
                f'<button type="button" data-z="out" aria-label="축소">−</button>'
                f'<button type="button" data-z="fit" aria-label="전체 맞추기">{I_TARGET}</button></div>'
                '<p class="hint">빈 곳을 끌면 화면 이동, 점을 끌면 점 이동. 두 손가락이나 휠로 확대. 점을 누르면 미리보기</p></div>'
                f'{panel}</div>'
                '<section class="sheet" hidden aria-live="polite"><div class="row"><div><b class="st"></b>'
                '<div class="tiny sm2"></div></div><a class="open" href="#">열기</a></div><p class="sp"></p>'
                '<p><a class="center" href="#">이 노트 주변만 보기</a> <a class="unpin" href="#" hidden>고정 풀기</a></p></section></div>'
                '<script src="/notes/viewer.js" defer></script>')
        mhead = (f'<header class="mhead">{back}<div class="mt"><small>연결 그래프</small><b>{html.escape(title)}</b></div>'
                 '</header>')
        page = self._shell(request, user, f"그래프: {title}", main, tab="graph", mhead=mhead, wrap=False,
                           keep_copy=not key)
        if key and user.secret_lock:
            page.headers["Refresh"] = str(int(left) + 1)
        return page

    # --- 웹 앱 파일 ---
    async def manifest(self, request: Request) -> Response:
        return JSONResponse({
            "id": "/notes", "name": "NeuroNote", "short_name": "NeuroNote", "start_url": "/notes", "scope": "/",
            "display": "standalone", "background_color": "#2B426E", "theme_color": "#2B426E", "lang": "ko",
            "icons": [{"src": "/notes/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/notes/icon-512.png", "sizes": "512x512", "type": "image/png"},
                      {"src": "/notes/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
                       "purpose": "maskable"},
                      {"src": "/notes/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
            # 휴대폰 공유 메뉴에 나온다(안드로이드 Chrome으로 설치했을 때). 받는 쪽은 서비스 워커의 keepShared
            "share_target": {"action": "/collect/share", "method": "POST", "enctype": "multipart/form-data",
                             "params": {"title": "title", "text": "text", "url": "url",
                                        # 녹음과 스크립트를 함께 고르면 보내는 앱이 형식을 넓게 적어 좁은 목록에는 안 걸린다.
                                        # 안드로이드는 MIME으로만 고르므로 확장자(.m4a 등)는 섞지 않는다
                                        "files": [{"name": "files", "accept": ["*/*"]}]}},
            "shortcuts": [{"name": "일정", "url": "/schedule"}, {"name": "알림", "url": "/alerts"}],
        }, media_type="application/manifest+json")

    async def hl(self, request: Request) -> Response:
        """코드 블록 언어를 바꿨을 때 그 언어로 색을 다시 입힌다(읽기 전용, 저장 안 함)."""
        if not self.r._user(request):
            return Response("login required", status_code=401)
        try:
            data = await request.json()
            code, lang = str(data["code"]), str(data["lang"])
        except Exception:  # noqa: BLE001 - 잘못된 요청은 400
            return Response("bad request", status_code=400)
        if len(code) > 200_000 or len(lang) > 40:
            return Response("too large", status_code=413)
        return Response(code_html(code, lang), media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    async def app_js(self, request: Request) -> Response:
        return Response(APP_JS, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    async def viewer_js(self, request: Request) -> Response:
        return Response(VIEWER_JS, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    async def sw_js(self, request: Request) -> Response:
        return Response(SW_JS, media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    async def icon(self, request: Request) -> Response:
        return Response(ICON, media_type="image/svg+xml", headers={"Cache-Control": "max-age=86400"})

    async def push_js(self, request: Request) -> Response:
        return Response(PUSH_JS, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    async def png(self, request: Request) -> Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if name not in PNGS:
            return Response(status_code=404)
        return Response((STATIC / name).read_bytes(), media_type="image/png",
                        headers={"Cache-Control": "max-age=86400"})

    def mount(self, server) -> None:
        for path, fn in (("/notes", self.index), ("/notes/find", self.find), ("/notes/folder", self.folder), ("/notes/open", self.open_title),
                         ("/notes/view", self.view_legacy), ("/notes/n/{ref}", self.view), ("/notes/settings", self.settings), ("/notes/avatar", self.avatar), ("/notes/secret", self.secret), ("/notes/graph", self.graph),
                         ("/notes/manifest.webmanifest", self.manifest), ("/notes/app.js", self.app_js),
                         ("/notes/viewer.js", self.viewer_js), ("/notes/file", self.file), ("/notes/sw.js", self.sw_js),
                         ("/notes/icon.svg", self.icon), ("/notes/push.js", self.push_js),
                         *((f"/notes/{n}", self.png) for n in PNGS)):
            server.custom_route(path, methods=["GET"], include_in_schema=False)(fn)
        server.custom_route("/notes/hl", methods=["POST"], include_in_schema=False)(self.hl)
        server.custom_route("/notes/edit", methods=["GET"], include_in_schema=False)(self.edit)
        server.custom_route("/notes/edit", methods=["POST"], include_in_schema=False)(self.edit_save)
        server.custom_route("/notes/export", methods=["GET"], include_in_schema=False)(self.export)
        server.custom_route("/notes/share", methods=["GET"], include_in_schema=False)(self.share_state)
        server.custom_route("/notes/share", methods=["POST"], include_in_schema=False)(self.share)
        server.custom_route("/notes/share/off", methods=["POST"], include_in_schema=False)(self.share_off)
        server.custom_route("/share/{token}", methods=["GET"], include_in_schema=False)(self.public_note)
        server.custom_route("/share/{token}", methods=["POST"], include_in_schema=False)(self.public_unlock)
        server.custom_route("/share/{token}/file", methods=["GET"], include_in_schema=False)(self.public_file)
        server.custom_route("/notes/static/{name}", methods=["GET"], include_in_schema=False)(self.static_file)
        server.custom_route("/notes/delete", methods=["GET", "POST"], include_in_schema=False)(self.delete)
        server.custom_route("/notes/again", methods=["GET", "POST"], include_in_schema=False)(self.again)
        server.custom_route("/notes/progress", methods=["POST"], include_in_schema=False)(self.progress)
        server.custom_route("/notes/missing", methods=["POST"], include_in_schema=False)(self.missing)
        server.custom_route("/notes/unlink", methods=["POST"], include_in_schema=False)(self.unlink)
        server.custom_route("/notes/work", methods=["GET", "POST"], include_in_schema=False)(self.work)
        server.custom_route("/notes/tidy", methods=["GET", "POST"], include_in_schema=False)(self.tidy)
        server.custom_route("/notes/trash", methods=["GET", "POST"], include_in_schema=False)(self.trash)
        server.custom_route("/notes/settings/avatar", methods=["POST"], include_in_schema=False)(self.avatar_save)
        server.custom_route("/notes/settings/profile", methods=["POST"], include_in_schema=False)(self.profile_save)
        from .security_page import SecurityPage

        SecurityPage(self.r).mount(server)
        from .claude_page import ClaudePage

        ClaudePage(self.r).mount(server)
        from .history_page import HistoryPage

        HistoryPage(self).mount(server)


# 연결 그래프 그리기: 힘 배치(반발·인력·중심) 뒤 SVG로. 점 끌기(놓은 자리 고정, 이웃이 따라옴)·정렬(단계별·계층), 빈 곳 끌어서 이동, 휠·두 손가락 확대, 점 누르면 미리보기(전체 화면)
# 또는 바로 열기(작은 그래프).
VIEWER_JS = r"""'use strict';
(function () {  // AI가 작업 중인 노트: 끝나면(잠금이 풀리면) 새 내용으로 다시 연다
  const w = document.querySelector('[data-work]');
  if (!w) return;
  const t = setInterval(async () => {
    if (document.hidden) return;
    try {
      const r = await fetch('/notes/work?n=' + encodeURIComponent(w.dataset.work), {credentials: 'same-origin'});
      if (r.ok && !(await r.json()).working) { clearInterval(t); location.reload(); }
    } catch (e) { /* 다음에 다시 */ }
  }, 10000);
})();
(function () {
  const NS = 'http://www.w3.org/2000/svg';
  function el(name, attrs) { const e = document.createElementNS(NS, name);
    for (const k in attrs) e.setAttribute(k, attrs[k]); return e; }
  // 힘 배치 한 걸음: 반발·인력·중심. 고정된 점(d.fx)은 움직이지 않는다.
  // G(묶기): gid[i] 묶음 키, anc[i] 그 묶음의 자리. 같은 묶음끼리는 자기 자리로 모이고, 다른 묶음 사이 선은 약하게 당긴다.
  function tick(nodes, edges, alpha, G) {
    const n = nodes.length, k = 70;
    for (let i = 0; i < n; i++) { const a = nodes[i];
      for (let j = i + 1; j < n; j++) { const b = nodes[j];
        let dx = a.x - b.x, dy = a.y - b.y, d2 = dx * dx + dy * dy || 0.01;
        if (d2 > 250000) continue;
        const f = (k * k) / d2 * 0.08 * alpha; a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f; } }
    for (const [i, j] of edges) { const a = nodes[i], b = nodes[j];
      const dx = b.x - a.x, dy = b.y - a.y, d = Math.sqrt(dx * dx + dy * dy) || 0.01;
      const w = G && G.gid[i] !== G.gid[j] ? 0.03 : 1;
      const f = (d - k) / d * 0.12 * alpha * w; a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f; }
    for (let i = 0; i < n; i++) { const d = nodes[i];
      if (G) { const [ax, ay] = G.anc[i]; const p = d.d ? 0.08 : 0.3; d.vx += (ax - d.x) * p * alpha; d.vy += (ay - d.y) * p * alpha; }
      else { const p = d.d ? 0.02 : 0.05; d.vx -= d.x * p * alpha; d.vy -= d.y * p * alpha; } // 연결 없는 점은 잡아 줄 선이 없어 더 세게 당긴다
      if (d.fx != null) { d.x = d.fx; d.y = d.fy; d.vx = 0; d.vy = 0; continue; }
      d.x += Math.max(-30, Math.min(30, d.vx)); d.y += Math.max(-30, Math.min(30, d.vy)); d.vx *= 0.5; d.vy *= 0.5; }
  }
  function layout(nodes, edges, G) {
    const n = nodes.length, R = Math.max(60, Math.sqrt(n) * 40);
    nodes.forEach((d, i) => { const a = i * 2.399963, r = d.c ? 0 : (G ? 30 : R) * Math.sqrt((i + 0.5) / n);
      const [ox, oy] = G ? G.anc[i] : [0, 0];
      d.x = ox + Math.cos(a) * r; d.y = oy + Math.sin(a) * r; d.vx = 0; d.vy = 0;
      if (d.c && !G) { d.fx = 0; d.fy = 0; } else { d.fx = d.fy = null; } });
    const ticks = n > 400 ? 90 : n > 150 ? 160 : 260;
    for (let t = 0; t < ticks; t++) tick(nodes, edges, 1 - t / ticks, G);
  }
  // 묶음 나누기. by: hub·customer·project(그 노트에 이어진 것 중 연결이 가장 적은 = 가장 구체적인 것),
  // folder(폴더 종류). 바로 이어진 게 없으면 이웃이 많이 속한 묶음을 따른다. 그래도 없으면 미분류('_').
  const CAT_NAME = {note: '노트·개념', customer: '고객사', project: '프로젝트', hub: '허브', log: '기록', task: '일정',
    inbox: '수집함', missing: '아직 없는 노트', secret: '비밀 노트', _: '미분류'};
  const catOf = d => d.k === 'note' ? (d.f || 'note') : d.k;
  function groupNodes(by, nodes, edges) {
    const n = nodes.length, gid = new Array(n).fill(null), names = new Map();
    if (by === 'area') { // 영역 경로로 나눈다. 영역이 없는 점(없는 노트·비밀 노트)은 이웃이 많은 쪽을 따른다
      const adj = nodes.map(() => []); for (const [a, b] of edges) { adj[a].push(b); adj[b].push(a); }
      nodes.forEach((d, i) => { if (d.a) { gid[i] = 'a:' + d.a; names.set(gid[i], d.a.split('/').pop()); } });
      const own = gid.slice();
      nodes.forEach((d, i) => { if (own[i]) return; const cnt = new Map();
        for (const j of adj[i]) if (own[j]) cnt.set(own[j], (cnt.get(own[j]) || 0) + 1);
        let bk = '_', bv = 0; cnt.forEach((v, k) => { if (v > bv) { bk = k; bv = v; } }); gid[i] = bk; if (bk === '_') names.set('_', CAT_NAME._); });
    } else if (by === 'folder') { nodes.forEach((d, i) => { gid[i] = catOf(d); names.set(gid[i], CAT_NAME[gid[i]] || gid[i]); }); }
    else {
      const adj = nodes.map(() => []); for (const [a, b] of edges) { adj[a].push(b); adj[b].push(a); }
      const isT = d => d.k === 'note' && d.f === by;
      nodes.forEach((d, i) => { if (isT(d)) { gid[i] = 'n' + i; names.set(gid[i], d.t); } });
      nodes.forEach((d, i) => { if (gid[i]) return; let best = -1;
        for (const j of adj[i]) if (isT(nodes[j]) && (best < 0 || (nodes[j].d || 0) < (nodes[best].d || 0))) best = j;
        if (best >= 0) gid[i] = 'n' + best; });
      for (let pass = 0; pass < 2; pass++) { const nxt = gid.slice();
        nodes.forEach((d, i) => { if (gid[i]) return; const cnt = new Map();
          for (const j of adj[i]) if (gid[j]) cnt.set(gid[j], (cnt.get(gid[j]) || 0) + 1);
          let bk = null, bv = 0; cnt.forEach((v, k) => { if (v > bv) { bk = k; bv = v; } }); if (bk) nxt[i] = bk; });
        nxt.forEach((g, i) => { gid[i] = g; }); }
      nodes.forEach((d, i) => { if (!gid[i]) { gid[i] = '_'; names.set('_', CAT_NAME._); } });
    }
    // 묶음 자리: 큰 묶음부터 큰 원 위에. 이웃한 덩어리가 겹치지 않을 만큼 띄운다.
    const size = new Map(); gid.forEach(g => size.set(g, (size.get(g) || 0) + 1));
    const list = [...size.keys()].sort((a, b) => (a === '_') - (b === '_') || size.get(b) - size.get(a));
    const rad = list.map(g => Math.sqrt(size.get(g)) * 55 + 50), m = list.length;
    const R = m < 2 ? 0 : Math.max(...rad.map((r, q) => (r + rad[(q + 1) % m] + 60) / (2 * Math.sin(Math.PI / m))));
    const at = new Map(); list.forEach((g, q) => { const a = q / m * 2 * Math.PI - Math.PI / 2; at.set(g, [Math.cos(a) * R, Math.sin(a) * R]); });
    return {by, gid, names, list, size, anc: gid.map(g => at.get(g))};
  }
  // 정렬: 점마다 목표 자리(out)·이름 놓는 법(lab)·흐리게 할 선(soft)·배경 그림(deco)을 계산한다. show[i]가 거짓이면 숨은 점이라 자리를 주지 않는다.
  const grp = d => d.k === 'note' ? (d.f || 'note') : d.k;
  const byName = (a, b) => grp(a).localeCompare(grp(b)) || a.t.localeCompare(b.t, 'ko', {numeric: true});
  function arrange(kind, nodes, edges, show, narrow) {
    const out = [], lab = [], deco = [], ids = nodes.map((d, i) => i).filter(i => show[i]);
    const sorted = l => l.sort((a, b) => byName(nodes[a], nodes[b]));
    if (kind === 'rings') {
      // 단계별: 가운데 노트에서 몇 단계 떨어졌는지로 고리를 만든다. 바깥 고리는 안쪽 이웃과 가까운 쪽에 놓아 선이 덜 엉킨다
      const adj = nodes.map(() => []); for (const [a, b] of edges) { adj[a].push(b); adj[b].push(a); }
      const root = Math.max(0, nodes.findIndex(d => d.c)), lv = nodes.map(() => -1), ang = []; lv[root] = 0;
      const q = [root]; while (q.length) { const v = q.shift(); for (const w of adj[v]) if (lv[w] < 0) { lv[w] = lv[v] + 1; q.push(w); } }
      out[root] = [0, 0]; const max = Math.max(...lv); let R = 0, spoke = false;
      for (let L = 1; L <= max; L++) { const ring = sorted(ids.filter(i => lv[i] === L)); if (!ring.length) continue;
        if (L > 1) { const mid = new Map(ring.map(i => { let x = 0, y = 0; for (const j of adj[i]) if (lv[j] === L - 1 && ang[j] != null) { x += Math.cos(ang[j]); y += Math.sin(ang[j]); }
            return [i, (Math.atan2(y, x) + 2.5 * Math.PI) % (2 * Math.PI)]; })); ring.sort((a, b) => mid.get(a) - mid.get(b)); }
        const many = ring.length > 10; // 많으면 이름을 바퀴살처럼 바깥으로 눕혀 겹치지 않게
        R = Math.max(R + (spoke ? 260 : 130), ring.length * (many ? 26 : 95) / (2 * Math.PI)); spoke = many;
        ring.forEach((i, m) => { const a = (m + 0.5) / ring.length * 2 * Math.PI - Math.PI / 2; ang[i] = a; out[i] = [Math.cos(a) * R, Math.sin(a) * R]; if (many) lab[i] = {a}; });
        deco.push({r: R, x: 0, y: (many ? 24 : 4) - R, t: L + '단계 · ' + ring.length + '개', mid: true}); }
      return {out, lab, deco, soft: edges.map(([a, b]) => lv[a] === lv[b])};
    }
    // 계층: 왼쪽부터 고객사 › 프로젝트 › 노트. 위 노트가 숨었으면 그 위를 따르고, 아무 데도 안 속하면 아래에 따로 모은다
    // 노트는 여러 줄로 세우고 묶음 괄호로 위 노트와 잇는다(줄마다 선을 그으면 이름 위로 지나간다)
    const row = 30, W = 250, up = i => { let u = nodes[i].u; while (u >= 0 && !show[u]) u = nodes[u].u; return u; };
    const par = nodes.map((d, i) => show[i] ? up(i) : -1), kids = i => ids.filter(j => par[j] === i);
    const is = f => i => nodes[i].k === 'note' && nodes[i].f === f, isP = is('project'), isC = is('customer');
    ids.forEach(i => { lab[i] = isP(i) || isC(i) ? {under: true} : {side: true}; }); let y = 0;
    const leaves = (list, x, rows) => { sorted(list).forEach((i, m) => { out[i] = [x + Math.floor(m / rows) * W, y + (m % rows) * row]; }); return Math.min(rows, list.length); };
    const block = (list, x) => leaves(list, x, Math.max(4, Math.min(14, Math.ceil(Math.sqrt(list.length * 3)))));
    const brace = (h, from) => { const x = W * 2 - 22, a = y - 8, b = y + (h - 1) * row + 8, m = (a + b) / 2;
      deco.push({d: 'M' + (x + 8) + ' ' + a + 'H' + x + 'V' + b + 'H' + (x + 8) + 'M' + from + ' ' + m + 'H' + x}); };
    const project = p => { const l = kids(p), h = Math.max(1, block(l, W * 2)); out[p] = [W, y + (h - 1) * row / 2];
      if (l.length) brace(h, W); else deco.push({x: W * 2 - 4, y: y + 4, t: '노트 없음', none: true}); y += h * row + 16; };
    const size = i => kids(i).reduce((n, j) => n + 1 + (isP(j) ? kids(j).length : 0), 0);
    const bySize = l => l.sort((a, b) => size(b) - size(a) || byName(nodes[a], nodes[b]));
    const heads = ids.filter(i => isC(i) || isP(i)), y0 = y, soft = edges.map(([a, b]) => !((isP(a) && par[a] === b) || (isP(b) && par[b] === a)));
    if (narrow) { // 좁은 화면: 폴더 트리처럼 한 줄에 하나씩 들여 쓴다
      const line = (i, x) => { lab[i] = {side: true}; out[i] = [x, y]; const at = y, l = kids(i); y += row; let last = at;
        const down = j => { last = y; deco.push({d: 'M' + x + ' ' + y + 'H' + (x + 26)}); line(j, x + 26); };
        bySize(l.filter(isP)).forEach(down); sorted(l.filter(j => !isP(j))).forEach(down);
        if (!l.length && (isP(i) || isC(i))) { deco.push({x: x + 26, y: y + 4, t: '노트 없음', none: true}); y += row; }
        if (last > at) deco.push({d: 'M' + x + ' ' + at + 'V' + last}); };
      bySize(ids.filter(isC)).concat(bySize(ids.filter(i => isP(i) && par[i] < 0))).forEach(i => { line(i, 0); y += 10; });
      const rest = ids.filter(i => !out[i]);
      if (rest.length) { if (heads.length) { deco.push({x: -6, y: y + 14, t: '고객사·프로젝트에 속하지 않음'}); y += 40; } sorted(rest).forEach(i => { out[i] = [0, y]; y += row; }); }
      return {out, lab, deco, soft: edges.map(() => true)}; }
    bySize(ids.filter(isC)).forEach(c => { const top = y, l = kids(c), direct = l.filter(i => !isP(i));
      bySize(l.filter(isP)).forEach(project);
      let own = -1; if (direct.length) { const h = block(direct, W * 2); own = y + (h - 1) * row / 2; brace(h, 0); y += h * row + 16; }
      if (y === top) { deco.push({x: W - 4, y: y + 4, t: '프로젝트·노트 없음', none: true}); y += row + 16; }
      out[c] = [0, (top + y - 16 - row) / 2];
      if (own >= 0) deco.push({d: 'M0 ' + own + 'V' + out[c][1]}); y += 22; });
    bySize(ids.filter(i => isP(i) && par[i] < 0)).forEach(project);
    if (heads.length) [['고객사', 0], ['프로젝트', W], ['노트', W * 2]].forEach(([t, x], n) => deco.push({x: n === 2 ? x - 6 : x, y: y0 - 34, t, mid: n < 2}));
    const rest = ids.filter(i => !out[i]);
    if (rest.length) { if (heads.length) { y += 40; deco.push({x: -6, y: y - 34, t: '고객사·프로젝트에 속하지 않음'}); } leaves(rest, 0, Math.max(4, Math.ceil(rest.length / 4))); }
    return {out, lab, deco, soft};
  }
  function draw(box) {
    const data = JSON.parse(box.querySelector('.gdata').textContent);
    const nodes = data.nodes, edges = data.edges, mini = box.dataset.graph === 'mini';
    if (!nodes.length) { box.insertAdjacentHTML('afterbegin', '<p class="hint">연결된 노트가 없어요.</p>'); return; }
    // 끌어 옮긴 자리·정렬 방식은 보는 범위(어느 노트 주변·몇 단계·전체)마다 기억한다. 점은 링크 주소(d.h)로 구분한다.
    // '표시 설정'이 달라도 같은 범위면 같은 자리를 쓴다. 예전에는 주소 전체로 기억했으므로 없으면 그것을 읽는다.
    const qp = new URLSearchParams(location.search), oldKey = 'ngraph:' + (mini ? 'mini:' + (box.dataset.depth === '2' ? '2:' : '') : '') + location.pathname + location.search;
    const ref = qp.get('n') || qp.get('k') || qp.get('path') || '';
    const key = mini ? oldKey : 'ngraph:v2:' + (ref ? ref + ':' + (qp.get('mode') === 'all' ? 'all' : qp.get('depth') === '2' ? '2' : '1') : 'all');
    let saved = null; try { saved = JSON.parse(localStorage.getItem(key) || localStorage.getItem(oldKey) || 'null'); } catch (e) { saved = null; }
    // 없어진 정렬(원형·격자·종류별)이나 여기서 못 쓰는 정렬로 기억돼 있으면 자동 배치로. 그 정렬이 남긴 자리도 버린다
    const can = m => m === 'force' || (!mini && !!(box.closest('.gpage') || box).querySelector('[data-lay="' + m + '"]'));
    if (saved && saved.m && !(['force', 'rings', 'tree'].includes(saved.m) && can(saved.m))) saved = {g: saved.g, f: saved.f};
    let mode = saved && saved.m || 'force', arr = null; // arr: 지금 정렬의 자리·이름·선·배경(자동 배치면 null)
    let groupBy = !mini && saved && saved.g || 'none', fold = new Set(!mini && saved && saved.f || []);
    let G = groupBy !== 'none' ? groupNodes(groupBy, nodes, edges) : null;
    // 노트 주변 보기와 노트 옆 작은 그래프는 점이 몇 개뿐이라, 가운데나 옮긴 점을 고정하면 금세 전부 굳는다.
    // 그래서 여기서는 아무것도 고정하지 않고 늘 같이 움직이게 둔다(전체 보기만 놓은 자리에 고정)
    const loose = mini || (nodes.some(d => d.c) && qp.get('mode') !== 'all');
    const free = () => { if (loose) nodes.forEach(d => { d.fx = d.fy = null; }); };
    layout(nodes, edges, G); free();
    if (saved && saved.p && mode === 'force') nodes.forEach(d => { const p = saved.p[d.h]; if (!p) return; d.x = p[0]; d.y = p[1];
      if (p[2] && !loose) { d.fx = d.x; d.fy = d.y; } });
    // 기억에 없는 점(새 노트, 방금 켠 종류)은 이웃 곁에 놓고 그 점들만 자리를 잡게 한다
    if (saved && saved.p && mode === 'force') { const known = nodes.map(d => !!saved.p[d.h]);
      if (known.some(Boolean) && !known.every(Boolean)) {
        const fx = nodes.map(d => [d.fx, d.fy]);
        nodes.forEach((d, i) => { if (known[i]) { d.fx = d.x; d.fy = d.y; return; }
          let x = 0, y = 0, c = 0; for (const [a, b] of edges) { const o = a === i ? b : b === i ? a : -1; if (o >= 0 && known[o]) { x += nodes[o].x; y += nodes[o].y; c++; } }
          if (c) { d.x = x / c + Math.cos(i * 2.4) * 40; d.y = y / c + Math.sin(i * 2.4) * 40; } });
        for (let t = 0; t < 120; t++) tick(nodes, edges, 1 - t / 120, G);
        nodes.forEach((d, i) => { if (known[i]) { d.fx = fx[i][0]; d.fy = fx[i][1]; } d.vx = d.vy = 0; }); } }
    function save() { try { const p = Object.assign({}, saved && saved.p); if (mode === 'force') nodes.forEach(d => { p[d.h] = [Math.round(d.x), Math.round(d.y), d.fx != null && !d.c ? 1 : 0]; });
      saved = {m: mode, p, g: groupBy, f: [...fold]}; localStorage.setItem(key, JSON.stringify(saved)); } catch (e) { /* 저장 공간 없음: 무시 */ } }
    const svg = el('svg', {role: 'img', 'aria-label': '연결 그래프, 노트 ' + nodes.length + '개'});
    const view = el('g', {}); svg.appendChild(view);
    const gD = el('g', {}), gB = el('g', {class: 'gbg'}), gE = el('g', {}), gN = el('g', {}), gT = el('g', {}), gF = el('g', {});
    const sugL = el('line', {class: 'sug hide'}); let pair = null; // 점검의 '이어 볼 노트' 점선
    view.append(gD, gB, gE, sugL, gN, gT, gF);
    // 묶음 그림: 펼친 묶음은 옅은 원+이름(누르면 접기), 접은 묶음은 큰 점 하나(누르면 펼치기)
    let gfx = new Map();
    function buildGroups() {
      gB.textContent = ''; gF.textContent = ''; gfx = new Map(); if (!G) return;
      G.list.forEach(g => { const bg = el('circle', {class: 'gb'}), lb = el('text', {class: 'gbl', 'text-anchor': 'middle'});
        lb.textContent = G.names.get(g) || g; lb.dataset.g = g; bg.dataset.g = g;
        const tt = el('title', {}); tt.textContent = '눌러서 이 묶음 접기'; lb.appendChild(tt);
        gB.append(bg, lb);
        const bub = el('circle', {class: 'gbub', tabindex: 0}), bl = el('text', {class: 'gbubl', 'text-anchor': 'middle'});
        bub.dataset.g = g; const t2 = el('title', {}); t2.textContent = '눌러서 펼치기'; bub.appendChild(t2);
        bub.addEventListener('keydown', ev => { if (ev.key === 'Enter') toggleFold(g); });
        gF.append(bub, bl); gfx.set(g, {bg, lb, bub, bl}); });
    }
    buildGroups();
    const lines = edges.map(() => { const l = el('line', {class: 'e'}); gE.appendChild(l); return l; });
    const many = nodes.length > (mini ? 20 : 60), labels = [];
    const circles = nodes.map((d, i) => {
      const r = d.c ? 11 : Math.min(9, 4 + Math.sqrt(d.d || 0) * 1.4); d.r = r;
      const cls = 'nd ' + (d.c ? 'c' : d.k === 'note' ? 'g-' + d.f : 'k-' + d.k);
      const c = el('circle', {class: cls, r: r, tabindex: 0});
      c.dataset.i = i;
      const tt = el('title', {}); tt.textContent = d.t; c.appendChild(tt);
      c.addEventListener('click', ev => { ev.stopPropagation(); if (!dragged) pick(i); });
      c.addEventListener('keydown', ev => { if (ev.key === 'Enter') pick(i); });
      c.addEventListener('pointerenter', ev => { if (ev.pointerType === 'mouse' && !dragging) { hov = i; focus(); } });
      c.addEventListener('pointerleave', () => { if (hov === i && !dragging) { hov = -1; focus(); } });
      gN.appendChild(c);
      { const t = el('text', {'text-anchor': 'middle', class: d.c ? 'c' : ''});
        t.textContent = d.t.length > 18 ? d.t.slice(0, 17) + '…' : d.t; gT.appendChild(t); labels[i] = t; }
      return c; });
    let off = nodes.map(() => false), full = nodes.map(() => true);
    const near = nodes.map(() => new Set()); for (const [a, b] of edges) { near[a].add(b); near[b].add(a); }
    // 이웃 강조: 마우스를 올린 점(없으면 고른 점)과 바로 이어진 점만 또렷하게
    let sel = -1, hov = -1, finding = false;
    function focus() {
      const f = hov >= 0 ? hov : sel; svg.classList.toggle('foc', f >= 0);
      nodes.forEach((d, i) => { const nb = f >= 0 && (i === f || near[f].has(i) || (!!pair && f === pair[0] && i === pair[1]));
        circles[i].classList.toggle('nb', nb); labels[i].classList.toggle('nb', nb); });
      edges.forEach(([a, b], n) => lines[n].classList.toggle('hl', f >= 0 && (a === f || b === f)));
      names();
    }
    // 이름: 점이 많으면 연결 많은 것만 보이다가, 확대할수록 연결 적은 것까지 나온다. 찾은 점·강조한 점은 늘 보인다
    function names() {
      nodes.forEach((d, i) => { const show = !many || !!(arr && arr.lab[i]) || d.c || (mini ? s >= 1 : (d.d || 0) >= 4 || s >= 1.15 - (d.d || 0) * 0.15)
          || (finding && full[i]) || labels[i].classList.contains('nb');
        if (labels[i].lo === !show) return; labels[i].lo = !show; labels[i].classList.toggle('lo', !show); });
    }
    const folded = i => G && fold.has(G.gid[i]) && !nodes[i].c;
    function render() {
      // 묶음마다 보이는 점들의 가운데와 반지름
      const cen = new Map();
      if (G) { nodes.forEach((d, i) => { if (off[i]) return; const g = G.gid[i]; const c = cen.get(g) || {x: 0, y: 0, n: 0, pts: []};
          c.x += d.x; c.y += d.y; c.n++; c.pts.push(d); cen.set(g, c); });
        cen.forEach(c => { c.x /= c.n; c.y /= c.n; c.r = 0; for (const d of c.pts) c.r = Math.max(c.r, Math.hypot(d.x - c.x, d.y - c.y) + d.r); });
        gfx.forEach((f, g) => { const c = cen.get(g), isF = fold.has(g);
          const showBg = !!c && !isF && c.n > 1, showBub = !!c && isF;
          f.bg.classList.toggle('hide', !showBg); f.lb.classList.toggle('hide', !showBg);
          f.bub.classList.toggle('hide', !showBub); f.bl.classList.toggle('hide', !showBub);
          if (!c) return;
          if (showBg) { const R = c.r + 18; f.bg.setAttribute('cx', c.x); f.bg.setAttribute('cy', c.y); f.bg.setAttribute('r', R);
            f.lb.setAttribute('x', c.x); f.lb.setAttribute('y', c.y - R - 6); }
          if (showBub) { const R = 10 + Math.sqrt(c.n) * 3.5; f.bub.setAttribute('cx', c.x); f.bub.setAttribute('cy', c.y); f.bub.setAttribute('r', R);
            f.bl.setAttribute('x', c.x); f.bl.setAttribute('y', c.y + R + 14); f.bl.textContent = (G.names.get(g) || g) + ' (' + c.n + ')'; } }); }
      const pos = i => { if (off[i]) return null; if (folded(i)) { const c = cen.get(G.gid[i]); return c ? [c.x, c.y, G.gid[i]] : null; }
        return [nodes[i].x, nodes[i].y, null]; };
      edges.forEach(([i, j], m) => { const l = lines[m], a = pos(i), b = pos(j);
        const hide = !a || !b || (a[2] && a[2] === b[2]); l.classList.toggle('hide', hide); if (hide) return;
        l.classList.toggle('x', !!G && G.gid[i] !== G.gid[j]);
        l.setAttribute('x1', a[0]); l.setAttribute('y1', a[1]); l.setAttribute('x2', b[0]); l.setAttribute('y2', b[1]); });
      nodes.forEach((d, i) => { const h = off[i] || folded(i); circles[i].classList.toggle('hide', h); if (labels[i]) labels[i].classList.toggle('hide', h);
        circles[i].setAttribute('cx', d.x); circles[i].setAttribute('cy', d.y);
        circles[i].classList.toggle('pin', d.fx != null && !d.c && mode === 'force');
        const t = labels[i], L = arr && arr.lab[i]; let x = d.x, y = d.y + d.r + 13, end = 'middle', rot = '';
        if (L && L.side) { x = d.x + d.r + 6; y = d.y + 4; end = 'start'; }
        else if (L && L.a != null) { const left = Math.cos(L.a) < -1e-6, g = L.a * 180 / Math.PI + (left ? 180 : 0); x = d.x + (left ? -1 : 1) * (d.r + 6); y = d.y + 4; end = left ? 'end' : 'start'; rot = 'rotate(' + g + ' ' + d.x + ' ' + d.y + ')'; }
        t.setAttribute('x', x); t.setAttribute('y', y); t.setAttribute('text-anchor', end); if (rot) t.setAttribute('transform', rot); else t.removeAttribute('transform'); });
      const a = pair && pos(pair[0]), b = pair && pos(pair[1]); sugL.classList.toggle('hide', !a || !b);
      if (a && b) { sugL.setAttribute('x1', a[0]); sugL.setAttribute('y1', a[1]); sugL.setAttribute('x2', b[0]); sugL.setAttribute('y2', b[1]); }
    }
    let s = 1, tx = 0, ty = 0;
    render();
    box.prepend(svg);
    // 움직임: 힘 배치는 살아 있는 시뮬레이션(끄는 동안 이웃이 따라옴), 정렬은 목표 자리로 부드럽게 이동
    let alpha = 0, raf = 0, tween = null;
    function loop() {
      raf = 0;
      if (tween) { const t = Math.min(1, (performance.now() - tween.t0) / 450), e = 1 - Math.pow(1 - t, 3);
        nodes.forEach((d, i) => { const [x0, y0] = tween.from[i], [x1, y1] = tween.to[i]; d.x = x0 + (x1 - x0) * e; d.y = y0 + (y1 - y0) * e; });
        if (t >= 1) { nodes.forEach(d => { if (mode !== 'force' || (d.c && !loose)) { d.fx = d.x; d.fy = d.y; } }); tween = null; save(); } }
      else if (alpha > 0.005) { tick(nodes, edges, alpha, G); alpha *= dragging ? 1 : 0.95; if (alpha <= 0.005) save(); }
      render();
      if (tween || alpha > 0.005) raf = requestAnimationFrame(loop);
    }
    function heat(a) { if (mode !== 'force') return; alpha = Math.max(alpha, a); if (!raf) raf = requestAnimationFrame(loop); }
    // 정렬을 지금 보이는 점들로 다시 계산한다(kind가 force면 정렬을 걷어 낸다)
    function place() {
      arr = mode === 'force' ? null : arrange(mode, nodes, edges, off.map(o => !o), box.clientWidth < 600); gD.textContent = '';
      svg.classList.toggle('trunk', mode === 'tree' && box.clientWidth < 600);
      const hn = box.querySelector('.hint'); if (arr && hn) hn.hidden = true;
      (arr ? arr.deco : []).forEach(o => { if (o.r) gD.appendChild(el('circle', {class: 'ring', cx: 0, cy: 0, r: o.r}));
        if (o.d) { gD.appendChild(el('path', {class: 'brace', d: o.d})); return; }
        const t = el('text', {class: 'dl' + (o.none ? ' none' : ''), x: o.x, y: o.y, 'text-anchor': o.mid ? 'middle' : 'start'}); t.textContent = o.t; gD.appendChild(t); });
      lines.forEach((l, m) => l.classList.toggle('soft', !!arr && arr.soft[m])); names();
      return nodes.map((d, i) => arr && arr.out[i] || [d.x, d.y]);
    }
    function moveTo(targets) { tween = {t0: performance.now(), from: nodes.map(d => [d.x, d.y]), to: targets}; alpha = 0;
      if (!raf) raf = requestAnimationFrame(loop); }
    function apply() { view.setAttribute('transform', 'translate(' + tx + ',' + ty + ') scale(' + s + ')'); names(); }
    function bounds(pts) { let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (const [x, y] of pts) { x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x); y1 = Math.max(y1, y); }
      return [x0, y0, x1, y1]; }
    function fit(pts, pad = 40, whole = false) { const w = box.clientWidth, h = box.clientHeight;
      const all = !pts; let [x0, y0, x1, y1] = bounds(pts || (off.every(Boolean) ? nodes : nodes.filter((d, i) => !off[i])).map(d => [d.x, d.y]));
      if (arr && all) { if (mode === 'tree') { const nar = box.clientWidth < 600; x0 -= nar ? 10 : 150; x1 += 190; y0 -= nar ? 10 : 50; } else { const o = arr.lab.some(Boolean) ? 170 : 30; x0 -= o; x1 += o; y0 -= o; y1 += o; } } // 이름 자리까지
      if (G) { x0 -= 40; x1 += 40; y0 -= 80; y1 += 40; } // 묶음 원과 이름까지
      s = Math.min(1.5, (w - pad * 2) / Math.max(1, x1 - x0), (h - pad * 2) / Math.max(1, y1 - y0));
      tx = w / 2 - (x0 + x1) / 2 * s; ty = h / 2 - (y0 + y1) / 2 * s;
      // 계층은 글을 읽는 배치라 너무 작아지면 읽을 크기로 두고 왼쪽 위부터 보인다(◎ 버튼은 전체를 담는다)
      if (arr && all && !whole && mode === 'tree' && s < (w < 600 ? 0.95 : 0.7)) { s = w < 600 ? 0.95 : 0.7; tx = 14 - x0 * s; ty = (w < 600 ? 60 : pad) - y0 * s; } apply(); }
    function zoomAt(f, cx, cy) { const ns = Math.max(0.2, Math.min(5, s * f)); tx = cx - (cx - tx) * ns / s;
      ty = cy - (cy - ty) * ns / s; s = ns; apply(); }
    fit(); window.addEventListener('resize', () => { if (box.clientWidth) fit(); });
    const page = box.closest('.gpage') || box.parentElement, sheet = page.querySelector('.sheet');
    function pick(i) {
      const d = nodes[i];
      if (mini || !sheet) { location.href = d.h; return; }
      if (sel >= 0) circles[sel].classList.remove('sel');
      if (pair && pair[0] !== i) { pair = null; render(); }
      sel = i; circles[i].classList.add('sel'); focus();
      sheet.hidden = false; const hn = box.querySelector('.hint'); if (hn) hn.hidden = true;
      sheet.querySelector('.st').textContent = d.t;
      sheet.querySelector('.sm2').textContent = [d.no ? '#' + d.no : '', d.ty, d.st, d.a.split('/').join(' › '), '연결 ' + (d.d || 0) + '개'].filter(Boolean).join(' · ');
      sheet.querySelector('.sp').textContent = d.m || '';
      sheet.querySelector('.open').href = d.h;
      const c = sheet.querySelector('.center');
      c.hidden = d.k !== 'note' && d.k !== 'secret';
      c.href = d.k === 'note' ? '/notes/graph?n=' + d.h.split('/').pop() : d.k === 'secret' ? '/notes/graph?' + d.h.split('?')[1] : '#';
      const u = sheet.querySelector('.unpin');
      if (u) { u.hidden = !(mode === 'force' && d.fx != null && !d.c); u.onclick = ev => { ev.preventDefault();
        d.fx = d.fy = null; u.hidden = true; heat(0.3); }; }
    }
    function unpick() { if (sel < 0) return; circles[sel].classList.remove('sel'); sel = -1; pair = null; render(); focus(); if (sheet) sheet.hidden = true; }
    svg.addEventListener('click', ev => { if (ev.target === svg && !moved) unpick(); });
    // 왼쪽 색인: 눌러서 접고 펼친다. 상태 기억(처음엔 넓은 화면은 펼침, 휴대폰은 접음)
    // 색인 항목을 누르면 그 종류의 점(과 이어진 선)을 숨기거나 다시 보인다. 가운데 노트는 늘 보인다.
    const cat = d => d.k === 'note' ? (d.f || 'note') : d.k;
    const hideKey = 'ngraph:hide';
    let hidden = new Set(); try { hidden = new Set(JSON.parse(localStorage.getItem(hideKey) || '[]')); } catch (e) { hidden = new Set(); }
    // 좁혀 보기: 검색어·영역에 맞는 점은 또렷하게, 맥락이 되는 이웃은 흐리게, 나머지는 숨긴다.
    // 영역만 골랐을 때 남기는 이웃은 분류 노트(허브·고객사·프로젝트)와 영역이 없는 점(없는 노트·비밀 노트)뿐이다.
    const areas = data.areas || [], aCol = new Map(areas.map(a => [a.p, a.c])), viewKey = 'ngraph:view';
    let query = '', area = '', color = 'kind';
    if (!mini) try { const v = JSON.parse(localStorage.getItem(viewKey) || '{}'); if (aCol.has(v.area)) area = v.area; if (v.color === 'area') color = 'area'; } catch (e) { /* 무시 */ }
    function keepView() { try { localStorage.setItem(viewKey, JSON.stringify({area, color})); } catch (e) { /* 무시 */ } }
    const hay = nodes.map(d => [d.t, d.al, d.m, d.ty].join(' ').toLowerCase());
    function hits(i) { const no = /^(?:#(\d+)|(\d+)번)$/.exec(query); if (no) return nodes[i].no === +(no[1] || no[2]);
      return query.split(/\s+/).every(w => hay[i].includes(w)); }
    const inArea = d => d.a === area || d.a.startsWith(area + '/');
    const anchor = d => d.k !== 'note' || ['hub', 'customer', 'project'].includes(d.f);
    function applyHide() {
      const ok = nodes.map(d => d.c || !hidden.has(cat(d))), on = !!(query || area); finding = !!query;
      full = nodes.map((d, i) => ok[i] && (!area || inArea(d)) && (!query || hits(i)));
      const ctx = nodes.map((d, i) => on && ok[i] && !full[i] && (d.c || ((query || anchor(d)) && [...near[i]].some(j => full[j]))));
      off = nodes.map((d, i) => !full[i] && !ctx[i]); render();
      nodes.forEach((d, i) => { circles[i].classList.toggle('ctx', ctx[i]); labels[i].classList.toggle('ctx', ctx[i]); });
      if (sel >= 0 && off[sel]) unpick(); names();
      if (mode !== 'force') { tween = null; place().forEach(([x, y], i) => { const d = nodes[i]; d.x = d.fx = x; d.y = d.fy = y; }); render(); fit(); } // 거르면 빈자리 없이 다시 세운다
      const nF = full.filter(Boolean).length, cnt = page.querySelector('.gcount'); if (!mini && cnt) cnt.textContent = nF < nodes.length ? nF + '/' + nodes.length + '개' : nF + '개';
      let em = box.querySelector('.gnone'); if (!em && on && !nF) { em = document.createElement('p'); em.className = 'hint gnone'; em.textContent = '맞는 노트가 없어요.'; box.appendChild(em); }
      if (em) { em.hidden = !on || !!nF; const h = box.querySelector('.hint:not(.gnone)'); if (h && !em.hidden) h.hidden = true; }
      box.querySelectorAll('.lgi [data-cat]').forEach(b => { const o = hidden.has(b.dataset.cat);
        b.classList.toggle('off', o); b.setAttribute('aria-pressed', String(!o)); });
      const all = box.querySelector('.lgall'); if (all) all.hidden = !hidden.size;
      const ab = page.querySelector('.garea');
      if (ab) { ab.classList.toggle('act', !!area); ab.querySelector('summary .n').textContent = area ? area.split('/').pop() : '전체'; }
      page.querySelectorAll('[data-area]').forEach(b => { b.classList.toggle('on', b.dataset.area === area); b.setAttribute('aria-pressed', String(b.dataset.area === area)); });
    }
    function paint() { // 점 색: 종류별(CSS) 또는 영역별
      nodes.forEach((d, i) => { circles[i].style.fill = color === 'area' && d.k === 'note' && !d.c ? aCol.get(d.a) || 'var(--g-inbox)' : ''; });
      page.querySelectorAll('[data-color]').forEach(b => b.classList.toggle('on', b.dataset.color === color));
      const lg = box.querySelector('.legend'); if (!lg) return; lg.classList.toggle('byarea', color === 'area');
      let la = lg.querySelector('.lga');
      if (!la) { la = document.createElement('div'); la.className = 'lga'; const have = new Set(nodes.map(d => d.a));
        areas.filter(a => have.has(a.p)).forEach(a => { const b = document.createElement('button'), i = document.createElement('i'); b.type = 'button'; b.dataset.area = a.p;
          b.title = a.p.split('/').join(' › ') + ' · 눌러서 이 영역만 보기'; i.style.background = a.c; b.append(i, a.t); la.appendChild(b); });
        lg.appendChild(la); }
      la.hidden = color !== 'area' || !la.children.length; la.style.display = la.hidden ? 'none' : '';
    }
    const present = new Set(nodes.map(cat));
    box.querySelectorAll('.lgi [data-cat]').forEach(b => {
      if (!present.has(b.dataset.cat)) { b.remove(); return; }
      const n = nodes.filter(d => cat(d) === b.dataset.cat).length; b.title = n + '개 · 눌러서 숨기기/보이기';
      b.addEventListener('click', () => { const c = b.dataset.cat; if (hidden.has(c)) hidden.delete(c); else hidden.add(c);
        try { localStorage.setItem(hideKey, JSON.stringify([...hidden])); } catch (e) { /* 무시 */ } applyHide(); }); });
    const lgi = box.querySelector('.lgi');
    if (lgi) { const a = document.createElement('button'); a.type = 'button'; a.className = 'lgall'; a.textContent = '모두 보이기';
      a.addEventListener('click', () => { hidden.clear(); try { localStorage.removeItem(hideKey); } catch (e) { /* 무시 */ } applyHide(); });
      lgi.appendChild(a); }
    if (!mini) paint();
    applyHide(); if (area) fit();
    if (!mini) {
      page.querySelectorAll('[data-area]').forEach(b => b.addEventListener('click', () => {
        area = b.closest('.lga') && area === b.dataset.area ? '' : b.dataset.area; keepView(); applyHide(); fit();
        const d = b.closest('details.garea'); if (d) d.open = false; }));
      page.querySelectorAll('[data-color]').forEach(b => b.addEventListener('click', () => { color = b.dataset.color; keepView(); paint(); applyHide(); }));
      const inp = page.querySelector('.gq'); let wait = 0;
      if (inp) { const go = () => { const v = inp.value.trim().toLowerCase(); if (v === query) return; query = v; applyHide(); if (!off.every(Boolean)) fit(); };
        inp.addEventListener('input', () => { clearTimeout(wait); wait = setTimeout(go, 180); });
        inp.addEventListener('keydown', ev => { if (ev.isComposing) return;
          if (ev.key === 'Escape') { inp.value = ''; go(); }
          if (ev.key === 'Enter') { ev.preventDefault(); clearTimeout(wait); go(); const best = nodes.map((d, i) => i).filter(i => full[i])
            .sort((a, b) => nodes[b].t.toLowerCase().includes(query) - nodes[a].t.toLowerCase().includes(query) || (nodes[b].d || 0) - (nodes[a].d || 0))[0];
            if (query && best != null) goTo(best); } });
        if (inp.value) go(); } // 뒤로 가기로 돌아오면 브라우저가 입력값을 되살린다
      // 점검 칸: 이름을 누르면 그 점으로, 제안을 누르면 두 점을 점선으로 이어 보인다
      const panel = page.querySelector('.gcheck'), btn = page.querySelector('button.gchk'), at = new Map(nodes.map((d, i) => [d.h, i]));
      const openPanel = v => { panel.hidden = !v; btn.setAttribute('aria-pressed', String(v)); if (!v && pair) { pair = null; render(); focus(); } };
      if (panel && btn) {
        btn.addEventListener('click', () => { openPanel(panel.hidden); fit(); });
        panel.querySelector('.gcx').addEventListener('click', () => { openPanel(false); fit(); });
        panel.querySelectorAll('[data-h]').forEach(b => b.addEventListener('click', () => {
          const i = at.get(b.dataset.h), j = b.dataset.to ? at.get(b.dataset.to) : -1;
          if (i == null || j == null) { location.href = b.dataset.to && i != null ? b.dataset.to : b.dataset.h; return; } // 표시 설정으로 뺀 노트
          panel.querySelectorAll('.on').forEach(x => x.classList.remove('on')); b.classList.add('on');
          if (window.innerWidth <= 860) openPanel(false); // 휴대폰은 칸이 그래프를 가리므로 접는다
          goTo(i, j); })); }
    }
    // 그 점이 보이게(숨김·접힘·거르기를 풀고) 하고 가운데로 옮긴다. j가 있으면 두 점을 함께 담는다
    function goTo(i, j = -1) {
      const both = j >= 0 ? [i, j] : [i];
      if (both.some(k => !full[k])) { both.forEach(k => hidden.delete(cat(nodes[k])));
        try { localStorage.setItem(hideKey, JSON.stringify([...hidden])); } catch (e) { /* 무시 */ }
        applyHide(); if (both.some(k => !full[k])) { area = ''; query = ''; const q = page.querySelector('.gq'); if (q) q.value = ''; keepView(); applyHide(); } }
      if (G) both.forEach(k => fold.delete(G.gid[k]));
      pair = null; hov = -1; pick(i); if (j >= 0) pair = [i, j]; render(); focus();
      const P = both.map(k => [nodes[k].x, nodes[k].y]);
      if (j >= 0) { fit(P, Math.min(130, box.clientWidth / 5, box.clientHeight / 4)); return; }
      s = Math.max(s, 1.1); tx = box.clientWidth / 2 - P[0][0] * s; ty = box.clientHeight / 2 - P[0][1] * s; apply();
    }
    const lg = box.querySelector('.legend');
    if (lg) { let v = null; try { v = localStorage.getItem('ngraph:legend'); } catch (e) { v = null; }
      lg.open = v ? v === '1' : window.innerWidth > 860;
      lg.addEventListener('toggle', () => { try { localStorage.setItem('ngraph:legend', lg.open ? '1' : '0'); } catch (e) { /* 무시 */ } }); }
    // 정렬 메뉴
    const sortBox = mini ? null : page.querySelector('.gsort');
    function markSort() { if (!sortBox) return; sortBox.querySelectorAll('[data-lay]').forEach(b => b.classList.toggle('on', b.dataset.lay === mode));
      const n = sortBox.querySelector('summary .n'); const on = sortBox.querySelector('[data-lay].on'); if (n && on) n.textContent = on.textContent; }
    markSort();
    if (sortBox) sortBox.querySelectorAll('[data-lay]').forEach(b => b.addEventListener('click', () => {
      const kind = b.dataset.lay; mode = kind; sortBox.open = false;
      if (kind === 'force') {
        // 끌어 놓은 고정을 모두 풀고 처음부터 다시 펼친다
        relayout();
      } else {
        if (G) { groupBy = 'none'; G = null; fold.clear(); buildGroups(); markGroup(); }
        const to = place(), from = nodes.map(d => [d.x, d.y]);
        nodes.forEach((d, i) => { [d.x, d.y] = to[i]; }); fit(); nodes.forEach((d, i) => { [d.x, d.y] = from[i]; }); moveTo(to); }
      markSort(); if (sel >= 0) pick(sel);
    }));
    function relayout() { saved = null; mode = 'force'; place(); // 새로 펼치면 숨어 있는 점의 옛 자리도 잊는다
      const from = nodes.map(d => [d.x, d.y]); layout(nodes, edges, G); const to = nodes.map(d => [d.x, d.y]);
      nodes.forEach((d, i) => { d.x = from[i][0]; d.y = from[i][1]; d.fx = d.fy = null; if (d.c && !G && !loose) { d.fx = 0; d.fy = 0; } });
      moveTo(to); fit(to);
    }
    function markGroup() { const hn = box.querySelector('.hint'); if (hn && G) hn.hidden = true;
      if (!sortBox) return;
      sortBox.querySelectorAll('[data-grp]').forEach(b => b.classList.toggle('on', b.dataset.grp === groupBy));
      sortBox.querySelectorAll('[data-fold]').forEach(b => { b.disabled = !G; }); }
    markGroup();
    function toggleFold(g) { if (fold.has(g)) fold.delete(g); else fold.add(g); render(); save(); }
    if (sortBox) {
      sortBox.querySelectorAll('[data-grp]').forEach(b => b.addEventListener('click', () => {
        groupBy = b.dataset.grp; fold.clear(); G = groupBy !== 'none' ? groupNodes(groupBy, nodes, edges) : null;
        buildGroups(); sortBox.open = false; relayout(); markSort(); markGroup(); }));
      sortBox.querySelectorAll('[data-fold]').forEach(b => b.addEventListener('click', () => {
        if (!G) return; if (b.dataset.fold === 'all') G.list.forEach(g => fold.add(g)); else fold.clear();
        sortBox.open = false; render(); save(); fit(); }));
    }
    box.querySelectorAll('[data-z]').forEach(b => b.addEventListener('click', () => {
      const z = b.dataset.z; if (z === 'fit') fit(null, 40, true); else zoomAt(z === 'in' ? 1.3 : 1 / 1.3, box.clientWidth / 2, box.clientHeight / 2); }));
    svg.addEventListener('wheel', ev => { ev.preventDefault(); const r = svg.getBoundingClientRect();
      zoomAt(ev.deltaY < 0 ? 1.15 : 1 / 1.15, ev.clientX - r.left, ev.clientY - r.top); }, {passive: false});
    // 끌기: 점을 잡으면 그 점을 옮기고(놓은 자리에 고정), 빈 곳을 잡으면 화면을 옮긴다.
    const pts = new Map(); let last = null, moved = false, dragging = null, dragged = false;
    function toWorld(cx, cy) { const r = svg.getBoundingClientRect(); return [(cx - r.left - tx) / s, (cy - r.top - ty) / s]; }
    svg.addEventListener('pointerdown', ev => {
      pts.set(ev.pointerId, {x: ev.clientX, y: ev.clientY, x0: ev.clientX, y0: ev.clientY}); moved = false; dragged = false; last = null;
      const i = ev.target.dataset ? ev.target.dataset.i : undefined, g = ev.target.dataset ? ev.target.dataset.g : undefined;
      if (i !== undefined && pts.size === 1) { dragging = {d: nodes[+i], id: ev.pointerId, c: circles[+i], live: false}; }
      else if (g !== undefined && G && pts.size === 1) { const [wx, wy] = toWorld(ev.clientX, ev.clientY);
        dragging = {g, id: ev.pointerId, c: ev.target, live: false, wx, wy}; }
    });
    svg.addEventListener('pointermove', ev => {
      if (!pts.has(ev.pointerId)) return;
      const prev = pts.get(ev.pointerId); pts.set(ev.pointerId, Object.assign(prev, {px: prev.x, py: prev.y, x: ev.clientX, y: ev.clientY}));
      if (dragging && dragging.id === ev.pointerId && pts.size === 1) {
        if (!dragging.live) { if (Math.abs(ev.clientX - prev.x0) + Math.abs(ev.clientY - prev.y0) < 4) return;
          // 끌기가 시작된 뒤에만 포인터를 붙든다. 누르자마자 붙들면 마우스의 click이 점이 아니라 svg로 가서 점 누르기가 안 된다
          svg.setPointerCapture(ev.pointerId); dragging.live = true; dragged = moved = true; svg.classList.add('dragging'); dragging.c.classList.add('drag'); tween = null; }
        const [wx, wy] = toWorld(ev.clientX, ev.clientY), d = dragging.d;
        if (dragging.g !== undefined) { // 묶음 통째로 옮기기: 자리(anchor)도 같이
          const dx = wx - dragging.wx, dy = wy - dragging.wy; dragging.wx = wx; dragging.wy = wy;
          nodes.forEach((n, k) => { if (G.gid[k] !== dragging.g) return; n.x += dx; n.y += dy; if (n.fx != null) { n.fx += dx; n.fy += dy; }
            G.anc[k] = [G.anc[k][0] + dx, G.anc[k][1] + dy]; });
          render(); return; }
        if (mode !== 'force') { // 단계별·계층: 이웃이 거리에 따라 조금씩 끌려오고, 놓으면 제자리로 돌아간다
          if (!dragging.home) { const i = nodes.indexOf(d), pull = nodes.map(() => 0); near[i].forEach(j => { near[j].forEach(k => { pull[k] = 0.1; }); });
            near[i].forEach(j => { pull[j] = 0.35; }); pull[i] = 1; dragging.home = nodes.map(n => [n.x, n.y]); dragging.pull = pull; dragging.i = i; }
          const [hx, hy] = dragging.home[dragging.i];
          nodes.forEach((n, k) => { const f = dragging.pull[k]; if (!f) return; n.x = n.fx = dragging.home[k][0] + (wx - hx) * f; n.y = n.fy = dragging.home[k][1] + (wy - hy) * f; });
          render(); return; }
        d.fx = d.x = wx; d.fy = d.y = wy; heat(loose ? 0.6 : 0.25);
        return; }
      if (pts.size === 1) { const dx = ev.clientX - prev.px, dy = ev.clientY - prev.py;
        if (Math.abs(ev.clientX - prev.x0) + Math.abs(ev.clientY - prev.y0) > 3) moved = true; tx += dx; ty += dy; apply(); }
      else if (pts.size === 2) { dragging = null; const [a, b] = [...pts.values()]; const d = Math.hypot(a.x - b.x, a.y - b.y);
        const r = svg.getBoundingClientRect();
        if (last) zoomAt(d / last, (a.x + b.x) / 2 - r.left, (a.y + b.y) / 2 - r.top); last = d; moved = true; }
    });
    const up = ev => { pts.delete(ev.pointerId); if (pts.size < 2) last = null;
      if (dragging && dragging.id === ev.pointerId) { svg.classList.remove('dragging'); dragging.c.classList.remove('drag');
        if (dragging.g !== undefined) { if (dragging.live) save(); else toggleFold(dragging.g); dragging = null; return; }
        if (dragging.live) { if (mode === 'force') { if (loose) dragging.d.fx = dragging.d.fy = null; heat(loose ? 0.6 : 0.1); }
          else if (dragging.home) { const { home, i } = dragging; moveTo(home.map((h, k) => k === i ? [nodes[k].x, nodes[k].y] : h)); } render(); hov = -1; if (sel >= 0) pick(sel); else focus(); }
        dragging = null; } };
    svg.addEventListener('pointerup', up); svg.addEventListener('pointercancel', up);
    svg.addEventListener('click', ev => { if (moved) { ev.stopPropagation(); ev.preventDefault(); } }, true);
    // 두 번 누르면 고정 풀기(힘 배치일 때)
    svg.addEventListener('dblclick', ev => { const i = ev.target.dataset ? ev.target.dataset.i : undefined;
      if (i === undefined || mode !== 'force') return; const d = nodes[+i]; if (d.c) return; d.fx = d.fy = null; heat(0.3); ev.preventDefault(); });
  }
  if (window.innerWidth > 860) document.querySelectorAll('[data-open-wide]').forEach(d => { d.open = true; });
  // 노트 옆 작은 그래프: 1·2단계 바꾸기(브라우저에 기억). 숨은 칸은 크기가 없어 처음 보일 때 그린다
  const depthBtns = document.querySelectorAll('[data-md]');
  if (depthBtns.length) {
    const drawn = new Set(), show = v => {
      depthBtns.forEach(b => { b.classList.toggle('on', b.dataset.md === v); b.setAttribute('aria-pressed', String(b.dataset.md === v)); });
      document.querySelectorAll('.gbox.mini').forEach(b => { b.hidden = b.dataset.depth !== v; if (!b.hidden && !drawn.has(v)) { drawn.add(v); draw(b); } });
      const m = document.querySelector('.mbar .more'), u = new URL(m.href); u.searchParams.set('depth', v); m.href = u.pathname + u.search; };
    depthBtns.forEach(b => b.addEventListener('click', () => { show(b.dataset.md); window.dispatchEvent(new Event('resize'));
      try { localStorage.setItem('ngraph:minidepth', b.dataset.md); } catch (e) { /* 무시 */ } }));
    let v = null; try { v = localStorage.getItem('ngraph:minidepth'); } catch (e) { v = null; } show(v === '2' ? '2' : '1');
  }
  document.querySelectorAll('[data-graph="full"]').forEach(draw);
  // 그래프 위쪽 메뉴는 하나만 펼치고, 바깥을 누르면 닫는다
  const menus = document.querySelectorAll('.gbar .gfilt');
  if (menus.length) document.addEventListener('pointerdown', ev => menus.forEach(m => { if (m.open && !m.contains(ev.target)) m.open = false; }));
  // 일정 칸반: 카드를 다른 칸으로 끌면 상태를 바꾼다(폼 전송). 끌기 없이도 ⋯ 버튼으로 옮길 수 있다.
  function bindBoard() {
    const drop = document.getElementById('kdrop');
    if (!drop) return;
    let path = null;
    document.querySelectorAll('.kcard').forEach(c => {
      c.addEventListener('dragstart', ev => { path = c.dataset.path; c.classList.add('dragging');
        ev.dataTransfer.effectAllowed = 'move'; ev.dataTransfer.setData('text/plain', path); });
      c.addEventListener('dragend', () => { c.classList.remove('dragging');
        document.querySelectorAll('.lane.over').forEach(l => l.classList.remove('over')); });
    });
    document.querySelectorAll('.lane').forEach(l => {
      l.addEventListener('dragover', ev => { if (path) { ev.preventDefault(); l.classList.add('over'); } });
      l.addEventListener('dragleave', () => l.classList.remove('over'));
      l.addEventListener('drop', ev => { ev.preventDefault(); l.classList.remove('over');
        const from = document.querySelector('.kcard.dragging');
        if (!path || (from && from.closest('.lane') === l)) return;
        drop.elements.path.value = path; drop.elements.action.value = l.dataset.state; drop.submit(); });
    });
  }
  bindBoard();
  // 일정의 '기한 지남'·'날짜 없는 할 일' 상자와 하루 목록: 버튼을 눌러도 화면을 새로 열지 않고 일정 화면만 바꿔 그린다.
  // 상자는 펼친 채, 보던 자리도 그대로라 이어서 처리할 수 있다. 연달아 누르면 차례로 보내고 마지막에 한 번 그린다.
  let lateQ = Promise.resolve(), lateN = 0, lateErr = null, lateNext = null;
  const lateSel = '.daylist, .lateblk', lateKey = b => b.classList.contains('nodate') ? 'nodate' : 'late';
  function lateFail(card) {  // 이미 처리됐을 수도 있어 다시 보내지 않는다(두 번 미뤄지지 않게)
    card.classList.remove('sending');
    const m = document.createElement('p'); m.className = 'flash err'; m.setAttribute('role', 'alert');
    m.textContent = '처리됐는지 확인하지 못했어요. 새로고침해 확인해 주세요.'; card.appendChild(m);
    return m;
  }
  function lateSwap(next) {
    const cur = document.querySelector('.sched'), open = {}, was = cur.querySelector(lateSel);
    cur.querySelectorAll('.lateblk').forEach(b => { open[lateKey(b)] = b.open; });
    const top = was && was.getBoundingClientRect().top;
    if (lateErr && !next.querySelector('.flash.err')) {
      const old = next.querySelector('.flash'); if (old) old.replaceWith(lateErr); else next.querySelector('.shead').after(lateErr); }
    next.querySelectorAll('.lateblk').forEach(b => { if (lateKey(b) in open) b.open = open[lateKey(b)]; });
    cur.replaceWith(next); bindBoard();
    const now = next.querySelector(lateSel), err = next.querySelector('.flash.err');
    if (err) err.scrollIntoView({block: 'center'});
    else if (now && was) window.scrollBy(0, now.getBoundingClientRect().top - top);
  }
  document.addEventListener('submit', ev => {
    const form = ev.target, btn = ev.submitter;
    if (!btn || !form.matches('.lateblk form.acts, .daylist form.acts')) return;
    ev.preventDefault();
    const card = form.closest('.card, .it'), data = new URLSearchParams(new FormData(form));
    data.set(btn.name, btn.value);
    card.classList.add('sending'); card.querySelectorAll('button').forEach(b => { b.disabled = true; });
    lateN++;
    lateQ = lateQ.then(async () => {
      let next = null;
      try {
        const r = await fetch('/schedule', {method: 'POST', body: data, credentials: 'same-origin'});
        const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
        next = r.ok ? doc.querySelector('.sched') : null;
        if (r.ok && !next) { location.reload(); return; }  // 로그인이 풀렸으면 로그인 화면으로
      } catch (e) { next = null; }
      lateN--;
      if (next) { lateNext = next; lateErr = next.querySelector('.flash.err') || lateErr; }
      else { const m = lateFail(card); lateErr = m.cloneNode(true); }
      if (lateN) return;
      if (lateNext) lateSwap(lateNext);
      lateNext = lateErr = null;
    });
  });
  document.addEventListener('click', ev => {  // 열린 ⋯ 메뉴는 바깥을 누르면 닫는다
    document.querySelectorAll('details.mv[open],details.dfilt[open],details.expx[open]').forEach(d => { if (!d.contains(ev.target)) d.open = false; }); });

})();
"""


# 알림함의 '이 기기에서 알림 받기'. 아이폰은 홈 화면에 추가한 웹앱에서만 된다.
PUSH_JS = r"""'use strict';
// 알림 목록의 구분 필터. 목록은 하나이고, 고른 구분만 남긴다(주소의 ?f=에 남겨 버튼을 눌러 돌아와도 그대로)
(function () {
  const feed = document.getElementById('feed'), no = document.getElementById('feedno');
  if (!feed) return;
  const chips = [...document.querySelectorAll('#afilt a')];
  const HASH = {'#check': 'check', '#put': 'put', '#masked': 'secret', '#logins': 'account'};
  function empty() {
    const any = [...feed.querySelectorAll('[data-at]')].some(x => x.offsetParent);
    const wait = [...feed.querySelectorAll('[data-wait]')].some(x => ['all', x.parentNode.dataset.c].includes(feed.dataset.f));
    no.textContent = wait ? '불러오는 중…' : '알림이 없어요.';
    no.hidden = any;
  }
  function pick(f) {
    feed.dataset.f = f;
    const url = '/alerts' + (f === 'all' ? '' : '?f=' + f);
    chips.forEach(a => { const on = a.dataset.f === f; a.classList.toggle('on', on);
      if (on) a.setAttribute('aria-current', 'true'); else a.removeAttribute('aria-current'); });
    document.querySelectorAll('.alerts form[method=post]').forEach(x => {
      if (x.getAttribute('action').startsWith('/alerts')) x.setAttribute('action', url); });
    history.replaceState(null, '', url);
    empty();
  }
  chips.forEach(a => a.addEventListener('click', ev => {
    if (ev.ctrlKey || ev.metaKey || ev.shiftKey) return;
    ev.preventDefault(); pick(a.dataset.f);
  }));
  const byHash = () => { const f = HASH[location.hash]; if (f) pick(f); return f; };
  window.addEventListener('hashchange', byHash);
  new MutationObserver(empty).observe(feed, {childList: true, subtree: true});
  if (!byHash()) pick(feed.dataset.f);
})();
(function () {
  // 로딩 가림막: 알림 켜기·끄기·시험 알림·기기 해제 등 서버를 기다리는 동안 덮어 두 번 누르지 않게 한다
  const busy = document.getElementById('pushbusy');
  function mask(t, m) {
    if (!busy) return;
    busy.querySelector('.bt').textContent = t || '처리 중이에요';
    busy.querySelector('.bm').textContent = m || '잠시만 기다려 주세요.';
    busy.hidden = false;
  }
  function unmask() { if (busy) busy.hidden = true; }
  window.addEventListener('pageshow', unmask);  // 뒤로 가기로 돌아왔을 때 남아 있지 않게
  document.querySelectorAll('.alerts form').forEach(f => f.addEventListener('submit', e => {
    const b = e.submitter;
    mask(b && b.dataset.busy, b && b.value === 'test' ? '등록한 기기마다 푸시 서버로 보내고 있어요.' : '');
  }));
  const box = document.getElementById('pushbox');
  if (!box) return;
  const st = document.getElementById('pushstate'), hint = document.getElementById('pushhint');
  const on = document.getElementById('pushon'), off = document.getElementById('pushoff');
  const csrf = box.dataset.csrf, key = box.dataset.key;
  function say(t, h) { st.textContent = t; if (h) { hint.textContent = h; hint.hidden = false; } else hint.hidden = true; }
  function keyBytes(k) { const p = '='.repeat((4 - k.length % 4) % 4);
    const b = atob((k + p).replace(/-/g, '+').replace(/_/g, '/'));
    return Uint8Array.from(b, c => c.charCodeAt(0)); }
  const ios = /iPhone|iPad|iPod/.test(navigator.userAgent);
  const standalone = window.matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
  if (!('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) {
    say('이 브라우저는 알림을 받을 수 없어요', ios && !standalone
      ? '아이폰은 Safari 공유 버튼 → "홈 화면에 추가"로 설치한 뒤, 홈 화면의 아이콘으로 열어 여기서 켜 주세요.'
      : '크롬·엣지·사파리(설치한 웹앱) 최신 버전에서 열어 주세요.');
    return;
  }
  async function reg() {
    const r = await navigator.serviceWorker.register('/notes/sw.js', {scope: '/'});
    if (r.active) return r;
    return navigator.serviceWorker.ready;
  }
  async function post(path, body) {
    const r = await fetch(path, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-CSRF': csrf}, body: JSON.stringify(body)});
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.status);
    return r.json();
  }
  async function refresh() {
    const r = await reg();
    const sub = await r.pushManager.getSubscription();
    const listed = sub && [...document.querySelectorAll('.dev')].some(d => d.dataset.endpoint === sub.endpoint);
    if (Notification.permission === 'denied') {
      say('알림이 차단돼 있어요', '브라우저(또는 휴대폰) 설정에서 이 사이트의 알림을 허용한 뒤 다시 열어 주세요.');
      on.hidden = true; off.hidden = true; return;
    }
    if (sub && listed) { say('알림 켜짐'); on.hidden = true; off.hidden = false; }
    else { say('알림 꺼짐'); on.hidden = false; off.hidden = true; }
  }
  on.addEventListener('click', async () => {
    on.disabled = true;
    let ok = false;
    try {
      const perm = await Notification.requestPermission();
      if (perm !== 'granted') { await refresh(); return; }
      mask('알림 켜는 중이에요', '이 기기를 푸시 서버에 등록하고 있어요. 휴대폰은 몇 초 걸릴 수 있어요.');
      const r = await reg();
      let sub = await r.pushManager.getSubscription();
      if (!sub) sub = await r.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: keyBytes(key)});
      await post('/push/subscribe', {subscription: sub.toJSON()});
      ok = true;
      location.reload();
    } catch (e) { say('켜지 못했어요', String(e && e.message || e)); }
    finally { on.disabled = false; if (!ok) unmask(); }
  });
  off.addEventListener('click', async () => {
    off.disabled = true;
    let ok = false;
    mask('알림 끄는 중이에요');
    try {
      const r = await reg();
      const sub = await r.pushManager.getSubscription();
      if (sub) { await post('/push/unsubscribe', {endpoint: sub.endpoint}); await sub.unsubscribe(); }
      ok = true;
      location.reload();
    } catch (e) { say('끄지 못했어요', String(e && e.message || e)); }
    finally { off.disabled = false; if (!ok) unmask(); }
  });
  refresh().catch(e => say('확인하지 못했어요', String(e && e.message || e)));
})();
"""
