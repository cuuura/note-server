"""회원 설정 화면의 틀: 칸(section)을 카테고리로 나누고, 설정을 찾는다.

칸은 모두 한 번에 보내고 화면에서 카테고리 하나만 보인다. 그래서 예전 주소(/notes/settings#areas 등)가 그대로 통하고,
찾기는 서버에 묻지 않는다. 찾는 대상은 화면에 있는 제목(h2·h3)과 글이라, 칸이 늘어도 여기를 고칠 일이 없다.
JS가 꺼져 있으면 모든 칸이 이어서 보인다.
- PC: 왼쪽에 카테고리, 오른쪽에 그 칸들. 휴대폰: 카테고리 목록에서 골라 들어가고 '‹ 설정'으로 돌아온다.
- 틀(frame)은 회원 관리 화면(admin_page.py)도 같이 쓴다.
"""

from __future__ import annotations

import html
import json
from typing import NamedTuple

# (키, 이름, 설명, 들어가는 칸의 id 순서)
GROUPS = (
    ("account", "내 계정", "프로필, 저장 공간, 회원 나가기", ("profile", "space", "leave")),
    ("login", "로그인·보안", "비밀번호, 인증 앱, 패스키, 연결된 기기", ("security", "connections")),
    ("areas", "영역·소속", "개인/업무, 소속과 주제, 고객사 소속", ("areas",)),
    ("sched", "일정·알림", "공휴일, 업무 구분, 프로젝트 고르기, 알림", ("sched", "alerts")),
    ("notes", "노트 관리", "자동 정리, 볼트 점검, 공개 링크, 휴지통", ("claude", "lint", "shares", "trash")),
    ("keys", "단축키", "단축키 힌트와 목록", ("keys",)),
)
GROUP_OF = {box: key for key, _, _, boxes in GROUPS for box in boxes}

# 화면 글에는 없지만 사람들이 찾을 법한 말. 제목(칸 id 또는 h3 글)에 붙인다
WORDS = {
    "profile": "프로필 사진 아바타 이름 별명 아이디", "space": "용량 한도 사용량 디스크",
    "leave": "탈퇴 계정 삭제 내보내기 백업 다운로드 zip", "security": "보안 암호",
    "connections": "로그아웃 세션 mcp 연결 끊기 챗gpt chatgpt claude 클로드 gemini 제미나이",
    "areas": "회사 단체 분류 카테고리", "sched": "캘린더 달력", "alerts": "푸시 조용한 시간 방해 금지 기기 등록 시험 알림",
    "claude": "클로드 ai 토큰 예약 작업", "lint": "저장 규칙 깨진 링크 오류", "shares": "공유 share 외부 공개",
    "trash": "삭제 복구 되돌리기 지운 노트", "keys": "키보드 핫키 shortcut",
    "비밀번호": "암호 패스워드 password", "인증 앱(TOTP)": "otp 2단계 2fa 이중 인증 복구 코드",
    "패스키": "지문 얼굴 생체 pin passkey", "비밀 노트 열 때 인증": "잠금 잠그기",
    "거주 국가 (공휴일)": "휴일 나라 대체공휴일", "업무 구분": "카테고리 색 색상",
}

CSS = """<style>
.setw{display:grid;grid-template-columns:200px minmax(0,1fr);gap:0 28px;align-items:start}
.setq{grid-column:1/-1;position:relative;margin:8px 0 18px}.setq svg{position:absolute;left:12px;top:12px;width:18px;height:18px;color:var(--mut);pointer-events:none}
.setq input{width:100%;height:42px;border:1px solid var(--line);border-radius:10px;padding:0 14px 0 38px;font:inherit;font-size:15px;background:var(--card);color:inherit}
.setq input:focus{outline:2px solid var(--acc);border-color:transparent}
.setn{position:sticky;top:76px;display:grid;gap:2px}.setn a{display:flex;gap:10px;align-items:center;padding:10px 12px;border-radius:8px;color:var(--fg)}
.setn a:hover{background:var(--soft);text-decoration:none}.setn svg{width:18px;height:18px;flex:none;color:var(--mut)}
.setn small,.setn .go{display:none}.setn b{font-weight:500;font-size:15px}
.setn em{font-style:normal;font-size:12px;font-weight:600;border-radius:99px;padding:1px 8px;margin-left:6px;background:var(--acc);color:#fff}
.setw:not(.finding) .setn a[aria-current]{background:var(--soft)}.setw:not(.finding) .setn a[aria-current] b{font-weight:700}
.setw:not(.finding) .setn a[aria-current] svg{color:var(--acc)}
.setb{min-width:0}.setp>.setbox:first-of-type{margin-top:0}.setp [id]{scroll-margin-top:76px}.setp+.setp{margin-top:16px}
.setph{display:none}.setw .setr{display:none}.setw.finding .setr{display:block}.setw.finding .setp{display:none}
.setr a{display:block;padding:12px 16px;color:var(--fg);border-top:1px solid var(--line)}.setr a:first-child{border-top:0}
.setr a:hover,.setr a.on{background:var(--soft);text-decoration:none}.setr a.on{box-shadow:inset 3px 0 0 var(--acc)}
.setr .box{margin:0}.setr b{display:block;font-weight:600;font-size:15px}.setr small{display:block;color:var(--mut);font-size:13px;overflow-wrap:anywhere}
.setr mark{background:none;color:var(--acc);font-weight:700}.setr p{padding:18px 16px;margin:0;color:var(--mut)}
.sethit{animation:sethit 2.4s ease-out;border-radius:8px}@keyframes sethit{0%,55%{background:var(--draft-bg);box-shadow:0 0 0 6px var(--draft-bg)}}
@media (scripting:enabled){.setp:not(.on){display:none}.setp+.setp{margin-top:0}}
@media (scripting:none){.setq{display:none}}
@media (max-width:860px){.setw{display:block}.setq{margin:8px 0 14px}.setq input{height:46px;font-size:16px}.setq svg{top:14px}
.setn{position:static;gap:0;background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.setn a{padding:13px 14px;border-radius:0;border-top:1px solid var(--line)}.setn a:first-child{border-top:0}.setn a[aria-current]{background:none!important}
.setn a[aria-current] b{font-weight:500!important}.setn a[aria-current] svg{color:var(--mut)!important}
.setn span{flex:1;min-width:0}.setn small{display:block;font-size:13px;line-height:1.4;color:var(--mut)}.setn .go{display:block;flex:none;color:var(--mut);transform:rotate(180deg)}
.setph{display:flex;align-items:center;gap:4px;margin:0 0 12px}.setph a{display:flex;align-items:center;min-height:44px;margin-left:-8px;padding:0 10px 0 2px;color:var(--acc)}
.setph h2{font-size:20px;margin:0}
.setw.finding .setn{display:none}.setr a{padding:13px 14px}
@media (scripting:enabled){.setw.home .setp{display:none}.setw:not(.home) .setn,.setw:not(.home) .setq,.inner:has(>.setw:not(.home))>:is(.phead,.crumb){display:none}}}
@media (prefers-reduced-motion:reduce){.sethit{animation:none;outline:2px solid var(--acc);outline-offset:4px}}
</style>"""


class Cat(NamedTuple):
    """카테고리 하나. body가 비고 href가 있으면 다른 주소의 화면으로 간다."""
    key: str
    name: str
    about: str
    icon: str
    body: str = ""
    href: str = ""
    count: int = 0  # 이름 옆에 붙는, 처리할 일의 수


def frame(cats: list[Cat], *, on: str, home: bool = False, back: str = "설정", back_href: str = "#all", search: str = "",
          find: str = "") -> str:
    """카테고리 틀. on: 보일 카테고리. home: 휴대폰에서 목록부터 보인다. back: 휴대폰에서 목록으로 돌아가는 글.
    back_href가 #all이 아니면 카테고리가 주소마다 따로인 화면이라 JS가 바꾸지 않는다."""
    from .viewer import I_BACK

    e = html.escape
    nav, panels = [], []
    for c in cats:
        nav.append(f'<a href="{e(c.href or "#g-" + c.key)}"{" aria-current=true" if c.key == on else ""}>{c.icon}'
                   f'<span><b>{e(c.name)}</b>{f"<em>{c.count}</em>" if c.count else ""}<small>{e(c.about)}</small></span>'
                   f'<i class="go">{I_BACK}</i></a>')
        if c.body:
            panels.append(f'<div class="setp{" on" if c.key == on else ""}" id="g-{c.key}" data-name="{e(c.name)}">'
                          f'<div class="setph"><a href="{e(back_href)}" aria-label="{e(back)} 목록으로">{I_BACK}{e(back)}</a>'
                          f'<h2>{e(c.name)}</h2></div>{c.body}</div>')
    return (f'{CSS}<div class="setw{" home" if home else ""}"{f""" data-find="{e(find)}\"""" if find else ""}>{search}'
            f'<nav class="setn" aria-label="{e(back)} 카테고리">{"".join(nav)}</nav>'
            f'<div class="setb"><div class="setr" aria-live="polite"></div>{"".join(panels)}</div></div>')


def render(boxes: dict[str, str], *, at: str = "", links: tuple[tuple[str, str, str, str], ...] = ()) -> str:
    """boxes: 칸 id → HTML(없는 칸은 빈 글). at: 처음 보일 칸. links: 다른 화면에 있는 설정(제목, 자리, 찾는 말, 주소)."""
    from .viewer import I_CAL, I_CHECK, I_FOLDER, I_LOCK_L, I_SEARCH, I_USERS, _svg

    icons = {"account": I_USERS, "login": I_LOCK_L, "areas": I_FOLDER, "sched": I_CAL, "notes": I_CHECK,
             "keys": _svg('<rect x="3" y="6" width="18" height="12" rx="2"/><path d="M7 10h.01M11 10h.01M15 10h.01M8 14h8"/>')}
    first = GROUP_OF.get(at, "")
    cats = [Cat(key, name, about, icons[key], body) for key, name, about, ids in GROUPS
            if (body := "".join(boxes.get(i, "") for i in ids))]
    search = (f'<div class="setq" role="search">{I_SEARCH}<input type="search" id="setq" placeholder="설정 검색" aria-label="설정 검색" '
              'autocomplete="off" enterkeyhint="go"></div>')
    return frame(cats, on=first or GROUPS[0][0], home=not first, search=search,
                 find=json.dumps({"words": WORDS, "links": links}, ensure_ascii=False))


JS = r"""
// 설정·회원 관리: 카테고리 바꾸기와 설정 찾기(settings_page.py)
(() => {
  const w = document.querySelector('.setw'); if (!w || !w.querySelector('.setph a[href="#all"]')) return;
  const q = w.querySelector('#setq'), out = w.querySelector('.setr'), panels = [...w.querySelectorAll('.setp')];
  const {words, links} = JSON.parse(w.dataset.find || '{}');
  const begin = w.querySelector('.setp.on');
  const norm = s => s.normalize('NFC').toLowerCase().replace(/\s+/g, '');
  const show = p => {
    w.classList.remove('home');
    panels.forEach(x => x.classList.toggle('on', x === p));
    w.querySelectorAll('.setn a').forEach(a => a.hash === '#' + p.id ? a.setAttribute('aria-current', 'true') : a.removeAttribute('aria-current'));
  };
  // 주소의 # 뒤: 카테고리(g-…), 칸 id(예전 주소·저장한 뒤), 없으면 목록
  const route = () => {
    const el = location.hash.length > 1 && document.getElementById(decodeURIComponent(location.hash.slice(1)));
    const p = el && el.closest('.setp');
    if (!p) { if (location.hash === '#all' || !location.hash) { show(begin); clear(); w.classList.add('home'); window.scrollTo(0, 0); } return; }
    show(p); clear();
    // 카테고리의 첫 칸이면 맨 위부터 보인다(제목과 결과 알림이 가려지지 않게)
    if (el === p || el === p.querySelector('.setph + *')) window.scrollTo(0, 0); else el.scrollIntoView();
  };

  const SKIP = 'script,style,select,textarea,.aed,.setph';
  const texts = el => {
    if (el.nodeType === 3) return [el.data];
    if (el.nodeType !== 1 || el.matches(SKIP)) return [];
    return [...el.childNodes].flatMap(texts);
  };
  // '지금 비밀번호'는 확인 칸 이름일 뿐이라 찾는 글에서 뺀다
  const plain = els => els.flatMap(texts).join(' ').replace(/지금 비밀번호/g, '').replace(/\s+/g, ' ').trim();
  const own = h => [...h.childNodes].filter(n => n.nodeType === 3).map(n => n.data).join('').trim();
  let items = null;
  const build = () => {
    items = [];
    panels.forEach(p => p.querySelectorAll('.setbox').forEach(box => {
      const h2 = box.querySelector('h2'); if (!h2) return;
      [h2, ...box.querySelectorAll('h3')].forEach(h => {
        const els = [h];  // 이 제목에 딸린 것: 다음 제목이 나오기 전까지
        for (let n = h.nextElementSibling; n && !n.matches('h3') && !n.querySelector('h3'); n = n.nextElementSibling) els.push(n);
        const title = own(h), top = h === h2;
        items.push({title, where: p.dataset.name + (top ? '' : ' › ' + own(h2)), words: words[top ? box.id : title] || '',
          text: plain(els.slice(1)), els, box});
      });
    }));
    links.forEach(([title, where, ws, href]) => items.push({title, where, words: ws, text: '', href}));
    items.forEach(i => { i.nt = norm(i.title); i.nw = norm(i.words + ' ' + i.where); i.nx = norm(i.text); });
  };
  const score = (i, toks) => {
    let s = 0;
    for (const t of toks) {
      if (i.nt.startsWith(t)) s += 5; else if (i.nt.includes(t)) s += 4; else if (i.nw.includes(t)) s += 2;
      else if (t.length > 1 && i.nx.includes(t)) s += 1; else return 0;
    }
    return s;
  };
  // 찾은 말을 굵게. 띄어쓰기까지 같은 자리만 표시한다
  const marked = (el, s, raw) => {
    const low = s.toLowerCase(); let at = 0;
    while (at < s.length) {
      let i = -1, n = 0;
      raw.forEach(t => { const k = low.indexOf(t, at); if (k >= 0 && (i < 0 || k < i)) { i = k; n = t.length; } });
      if (i < 0) break;
      el.append(s.slice(at, i)); const m = document.createElement('mark'); m.textContent = s.slice(i, i + n); el.append(m); at = i + n;
    }
    el.append(s.slice(at)); return el;
  };
  let cur = -1;
  const rows = () => [...out.querySelectorAll('a')];
  const pick = n => { const r = rows(); if (!r.length) return; cur = (n + r.length) % r.length;
    r.forEach((a, i) => a.classList.toggle('on', i === cur)); r[cur].scrollIntoView({block: 'nearest'}); };
  const clear = () => { if (q) q.value = ''; cur = -1; w.classList.remove('finding'); out.textContent = ''; };
  const jump = (i, toks) => {
    if (location.hash !== '#' + i.box.id) history.pushState(null, '', '#' + i.box.id);
    show(i.box.closest('.setp')); clear(); q.blur();
    let hit = i.els[0];
    if (!toks.some(t => i.nt.includes(t))) {  // 제목이 아니라 글에서 찾았으면 그 줄로
      const has = el => { const x = norm(plain([el])); return toks.every(t => x.includes(t)); };
      let el = i.els.slice(1).find(has);
      while (el) { hit = el; el = [...el.children].find(c => !c.matches(SKIP) && has(c)); }
      hit = hit.closest('summary,li,tr,label,.row,p,h3') || hit;
    }
    for (let d = hit.closest('details'); d; d = d.parentElement.closest('details')) d.open = true;
    hit.scrollIntoView({block: 'center'});
    hit.classList.remove('sethit'); void hit.offsetWidth; hit.classList.add('sethit');
    setTimeout(() => hit.classList.remove('sethit'), 2500);
  };
  const find = () => {
    const raw = q.value.normalize('NFC').toLowerCase().split(/\s+/).filter(Boolean);
    if (!raw.length) { clear(); return; }
    if (!items) build();
    // 띄어 쓴 대로 먼저, 없으면 붙여서("비밀 번호" → 비밀번호)
    let toks = raw, got = [];
    for (const t of [raw, [raw.join('')]]) {
      toks = t; got = items.map(i => [score(i, t), i]).filter(x => x[0]).sort((a, b) => b[0] - a[0]);
      if (got.length) break;
    }
    out.textContent = ''; cur = -1; w.classList.add('finding');
    const box = document.createElement('div'); box.className = 'box'; out.append(box);
    if (!got.length) { const p = document.createElement('p'); p.textContent = '맞는 설정이 없어요.'; box.append(p); return; }
    got.forEach(([, i]) => {
      const a = document.createElement('a'); a.href = i.href || '#' + i.box.id;
      a.append(marked(document.createElement('b'), i.title, raw));
      const s = document.createElement('small'); s.textContent = i.where; a.append(s);
      if (!toks.some(t => i.nt.includes(t))) {
        const k = i.text.toLowerCase().indexOf(raw[0]);
        if (k >= 0) { const from = Math.max(0, k - 20);
          a.append(marked(document.createElement('small'), (from ? '…' : '') + i.text.slice(from, k + 50) + (k + 50 < i.text.length ? '…' : ''), raw)); }
      }
      if (!i.href) a.addEventListener('click', ev => { if (ev.ctrlKey || ev.metaKey || ev.shiftKey) return; ev.preventDefault(); jump(i, toks); });
      box.append(a);
    });
  };
  if (q) q.addEventListener('input', find);
  if (q) q.addEventListener('keydown', ev => {
    if (ev.isComposing) return;
    if (ev.key === 'ArrowDown') { ev.preventDefault(); pick(cur + 1); }
    else if (ev.key === 'ArrowUp') { ev.preventDefault(); pick(cur < 0 ? -1 : cur - 1); }
    else if (ev.key === 'Enter') { ev.preventDefault(); const r = rows(); if (r.length) r[Math.max(cur, 0)].click(); }
    else if (ev.key === 'Escape') clear();
  });
  // 결과를 보다가 카테고리를 누르면 결과를 접는다(지금 카테고리를 다시 눌러 주소가 안 바뀌는 때도)
  w.querySelectorAll('.setn a[href^="#"]').forEach(a => a.addEventListener('click', () => { clear(); if (a.hash === location.hash) route(); }));
  window.addEventListener('hashchange', route);
  window.addEventListener('popstate', route);
  if (location.hash) route();
})();
"""
