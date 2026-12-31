"""노트 화면의 '녹음 듣기': 수집함 노트와 그 통화로 만든 노트·일정에 보이는 재생 칸.

소리와 시간대별 글은 수집 컨테이너(/collect/audio, intake/listen.py)가 준다. 여기서는 녹음이 있는 수집함 노트를 찾아 버튼만 놓는다.
"""

from __future__ import annotations

import html
import re

from ..core.errors import NoteError
from ..core.note import link_targets
from ..core.schema import INBOX
from ..core.textfile import AUDIO_EXT

_EXT = "|".join(sorted(e[1:] for e in AUDIO_EXT))
_HAS = re.compile(rf"^## 녹음 받아쓰기: |^- .+\.(?:{_EXT}) \(원본은 서버에만 있음", re.M | re.I)

CSS = """
.rec{border:1px solid var(--line);border-radius:12px;background:var(--card);margin:14px 0 18px}
.rec>button.open{display:flex;align-items:center;gap:10px;width:100%;min-height:48px;padding:8px 16px;border:0;background:none;color:inherit;text-align:left;font-weight:600}
.rec>button.open i{flex:none;width:30px;height:30px;border-radius:99px;background:var(--acc);color:var(--acc-fg);display:grid;place-items:center}
.rec>button.open small{margin-left:auto;font-weight:400;font-size:13px;color:var(--mut);overflow-wrap:anywhere}.rec svg{display:block}.rec>button.open[aria-expanded=true] i{transform:rotate(90deg)}
.rec .rmsg{margin:0;padding:0 16px 14px;font-size:14px;color:var(--mut)}.rec .rbox{border-top:1px solid var(--line)}
.rec .rtabs{display:flex;gap:6px;flex-wrap:wrap;padding:10px 16px 6px}.rec .rtabs:empty{display:none}
.rec .rtabs button{border:1px solid var(--line);background:none;color:inherit;border-radius:99px;font-size:13px;min-height:34px;padding:0 13px;max-width:100%;overflow:hidden;text-overflow:ellipsis}
.rec .rtabs button[aria-pressed=true]{background:var(--acc);border-color:var(--acc);color:var(--acc-fg)}
.rec .rlines{max-height:min(56vh,560px);overflow:auto;overscroll-behavior:contain;position:relative}
.rec .ln{display:grid;grid-template-columns:52px minmax(0,1fr);gap:8px;padding:8px 16px;cursor:pointer}.rec .ln:hover{background:var(--soft)}
.rec .ln .tm{align-self:start;border:0;background:none;padding:2px 0;text-align:left;color:var(--acc);font-size:13px;font-variant-numeric:tabular-nums}
.rec .ln b{display:block;font-size:13px;color:var(--mut)}.rec .ln b.me{color:var(--acc)}.rec .ln p{margin:0;line-height:1.6;overflow-wrap:anywhere}
.rec .ln.on{background:var(--quote);box-shadow:inset 4px 0 0 var(--acc)}.rec .ln.on p{font-weight:600}
.rec .df{background:var(--draft-bg);color:var(--draft-fg);border-radius:4px;padding:1px 4px}.rec .df small{font-size:12px;font-weight:400;margin-left:4px}
.rec .mk{background:var(--sec-bg);color:var(--sec-fg);border-radius:4px;padding:1px 6px;font-size:.88em}
.rec .rlines.only .ln:not(.has){display:none}
.rec .rfoot{position:sticky;bottom:0;z-index:3;background:var(--card);border-radius:0 0 12px 12px;border-top:1px solid var(--line);padding:10px 16px 12px}.rec input[type=range]{width:100%;accent-color:var(--acc);margin:0;height:24px}
.rec .rback{position:absolute;right:16px;top:-46px;min-height:36px;padding:0 14px;border:0;border-radius:99px;background:var(--acc);color:var(--acc-fg);font-size:13px;box-shadow:0 4px 14px rgba(0,0,0,.2)}
.rec .rct{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:6px}.rec .rt{font-size:13px;white-space:nowrap;font-variant-numeric:tabular-nums}
.rec .rg{display:flex;align-items:center;gap:8px}.rec .rct button{border:0;border-radius:99px;background:var(--soft);color:inherit;min-height:42px;padding:0 12px;font-size:13px;white-space:nowrap}
.rec .rct .pp{width:50px;height:50px;padding:0;background:var(--acc);color:var(--acc-fg);display:grid;place-items:center}.rec .rct .rsp{justify-self:end}
.rec [hidden]{display:none!important}
@media(max-width:860px){.rec .rfoot{bottom:calc(66px + env(safe-area-inset-bottom))}.rec .rlines{max-height:46vh}.rec .rg{gap:5px}.rec .rct button:not(.pp){padding:0 9px}.rec .rt{font-size:12px}}
"""

# 줄을 누르면 그 시각으로 옮겨 재생하고, 재생하는 동안 지금 줄을 따라간다. 사람이 글을 직접 움직이면 따라가기를 멈춘다.
JS = r"""
document.querySelectorAll('.rec[data-n]').forEach(box => {
  const PLAY = '<svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg>';
  const STOP = '<svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7 5h3.5v14H7zM13.5 5H17v14h-3.5z"/></svg>';
  const open = box.querySelector('.open'), msg = box.querySelector('.rmsg'), SPEED = [1, 1.2, 1.5, 2], n = encodeURIComponent(box.dataset.n);
  const say = t => { msg.textContent = t; msg.hidden = !t; };
  const at = s => { s = Math.max(0, Math.floor(s)); const m = Math.floor(s / 60) % 60, h = Math.floor(s / 3600);
    return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(s % 60).padStart(2, '0'); };
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; };
  // 가린 값은 자리표시자(<PASSWORD-1>)로 온다
  const KIND = {IP: 'IP', ACCOUNT: '계정', PASSWORD: '비밀번호', ID: '식별 정보', KEY: '키', CONN: '접속 정보', OTHER: '값', LOGIC: '핵심 로직'};
  const words = (to, text) => text.split(/(<[A-Z]+-\d+>)/).forEach(t => {
    const m = /^<([A-Z]+)-\d+>$/.exec(t);
    if (m && KIND[m[1]]) to.append(el('span', 'mk', '가린 ' + KIND[m[1]])); else if (t) to.append(t); });
  async function load() {
    const r = await fetch('/collect/audio?n=' + n, {headers: {'X-Part': '1'}});
    if (r.status === 423) { location.href = '/review/unlock?next=' + encodeURIComponent(location.pathname + location.search); return null; }
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || '녹음을 불러오지 못했어요.');
    return d.items;
  }
  let body = null, audio = null;
  open.addEventListener('click', async () => {
    if (body) { body.hidden = !body.hidden; open.setAttribute('aria-expanded', String(!body.hidden)); if (body.hidden) audio.pause(); return; }
    open.disabled = true; say('녹음을 불러오는 중이에요.');
    try { const items = await load(); if (items) { build(items); say(''); open.setAttribute('aria-expanded', 'true'); } }
    catch (e) { say(e instanceof TypeError || e instanceof SyntaxError ? '녹음을 불러오지 못했어요.' : e.message); }
    open.disabled = false;
  });
  function build(items) {
    body = el('div', 'rbox');
    const files = el('div', 'rtabs'), kinds = el('div', 'rtabs'), lines = el('div', 'rlines'), foot = el('div', 'rfoot');
    lines.tabIndex = 0; lines.setAttribute('aria-label', '시간대별 스크립트');
    foot.innerHTML = '<button type="button" class="rback" hidden>지금 나오는 곳으로</button><input type="range" min="0" step="0.1" value="0" aria-label="재생 위치">' +
      '<div class="rct"><span class="rt"></span><span class="rg"><button type="button" class="b5">5초 뒤로</button>' +
      '<button type="button" class="pp"></button><button type="button" class="f5">5초 앞으로</button></span><button type="button" class="rsp"></button></div>';
    audio = new Audio(); audio.preload = 'metadata';
    const bar = foot.querySelector('input'), time = foot.querySelector('.rt'), pp = foot.querySelector('.pp'), sp = foot.querySelector('.rsp'), back = foot.querySelector('.rback');
    let rows = [], cur = -1, follow = true, dragging = false, item = null, speed = 1, want = null;
    try { speed = SPEED.includes(+localStorage.recSpeed) ? +localStorage.recSpeed : 1; } catch (e) { /* 저장소를 못 쓰면 1배 */ }
    const total = () => item.length || audio.duration || 0;
    const icon = () => { pp.innerHTML = audio.paused ? PLAY : STOP; pp.setAttribute('aria-label', audio.paused ? '재생' : '멈춤'); };
    const rate = () => { audio.defaultPlaybackRate = audio.playbackRate = speed; sp.textContent = speed + '배'; sp.setAttribute('aria-label', '재생 속도 ' + speed + '배'); };
    const play = () => audio.play().catch(e => { if (e.name !== 'AbortError' && !audio.error) icon(); });
    const center = () => { const r = rows[cur]; if (r && r.offsetParent) lines.scrollTo({top: r.offsetTop - (lines.clientHeight - r.offsetHeight) / 2, behavior: 'smooth'}); };
    function show(t) {
      if (!dragging) bar.value = t;
      time.textContent = at(t) + ' / ' + at(total());
      let i = -1;
      while (i + 1 < item.lines.length && item.lines[i + 1].t <= t + 0.05) i++;
      if (i === cur) return;
      if (rows[cur]) { rows[cur].classList.remove('on'); rows[cur].removeAttribute('aria-current'); }
      cur = i;
      if (rows[cur]) { rows[cur].classList.add('on'); rows[cur].setAttribute('aria-current', 'true'); }
      if (follow) center();
    }
    function free(on) { follow = on; back.hidden = on || !rows.length; if (on) center(); }
    function seek(t) {
      t = Math.min(Math.max(0, t), Math.max(0, total() - 0.1));
      if (audio.readyState) audio.currentTime = t; else want = t;  // 아직 못 읽었으면 읽은 뒤에 옮긴다
      show(t);
    }
    function pick(it) {
      item = it; cur = -1; rows = []; want = null; follow = true; back.hidden = true;
      lines.textContent = ''; lines.classList.remove('only'); lines.scrollTop = 0; kinds.textContent = '';
      [...files.children].forEach((b, i) => b.setAttribute('aria-pressed', String(items[i] === it)));
      audio.pause(); foot.hidden = !!it.error; item.lines = it.lines || [];
      if (it.error) { lines.append(el('p', 'rmsg', it.error)); return; }
      let diffs = 0;
      item.lines.forEach(x => {
        const r = el('div', 'ln'), t = el('button', 'tm', at(x.t)), d = el('div'), p = el('p');
        t.type = 'button'; t.setAttribute('aria-label', at(x.t) + '부터 듣기');
        if (x.who) d.append(el('b', x.who === '나' ? 'me' : '', x.who));
        x.parts.forEach(q => {
          if (typeof q === 'string') { words(p, q); return; }
          const s = el('span', 'df'), w = el('small'); words(s, q.a); words(w, '받아쓰기 “' + (q.b || '없음') + '”'); s.append(w); p.append(s);
          diffs++; r.classList.add('has');
        });
        d.append(p); r.append(t, d); lines.append(r); rows.push(r);
        r.addEventListener('click', () => { if (String(getSelection())) return; free(true); seek(x.t); play(); });
      });
      if (!rows.length) lines.append(el('p', 'rmsg', '시각이 적힌 글이 없어 소리만 들을 수 있어요.'));
      if (it.guess) kinds.append(el('span', 'tiny', '시각은 어림한 것이라 몇 초 다를 수 있어요.'));
      if (diffs) ['전체', '다르게 적힌 곳 ' + diffs].forEach((label, k) => {
        const b = el('button', '', label); b.type = 'button'; b.setAttribute('aria-pressed', String(!k));
        b.addEventListener('click', () => { lines.classList.toggle('only', !!k); [...kinds.querySelectorAll('button')].forEach(o => o.setAttribute('aria-pressed', String(o === b))); center(); });
        kinds.append(b);
      });
      bar.max = it.length || 0; audio.src = '/collect/audio/file?n=' + n + '&i=' + it.i; rate(); icon(); show(0);
    }
    if (items.length > 1) items.forEach((it, i) => { const b = el('button', '', it.name || '녹음 ' + (i + 1)); b.type = 'button';
      b.addEventListener('click', () => { if (it !== item) { pick(it); if (!it.error) play(); } }); files.append(b); });
    audio.addEventListener('loadedmetadata', () => { if (want !== null) { audio.currentTime = want; want = null; } rate(); if (!item.length) bar.max = audio.duration; });
    audio.addEventListener('timeupdate', () => { if (want === null && !dragging) show(audio.currentTime); });
    ['play', 'pause', 'ended'].forEach(k => audio.addEventListener(k, icon));
    audio.addEventListener('playing', () => say(''));
    audio.addEventListener('error', async () => {  // 듣는 사이 로그인이나 인증이 풀렸는지 본다
      if (!audio.getAttribute('src')) return;
      icon();
      try { if (await load()) say('이 브라우저에서 재생하지 못했어요.'); } catch (e) { say(e.message); }
    });
    // 글을 손으로 움직이면 따라가지 않는다(자동으로 움직인 것과 섞이지 않게 사람의 동작만 본다)
    ['wheel', 'touchmove'].forEach(k => lines.addEventListener(k, () => { if (cur >= 0) free(false); }, {passive: true}));
    lines.addEventListener('keydown', e => { if (/^(Arrow|Page|Home|End)/.test(e.key) && cur >= 0) free(false); });
    back.addEventListener('click', () => free(true));
    bar.addEventListener('input', () => { dragging = true; show(+bar.value); });
    bar.addEventListener('change', () => { dragging = false; free(true); seek(+bar.value); });
    pp.addEventListener('click', () => { if (audio.paused) play(); else audio.pause(); });
    foot.querySelector('.b5').addEventListener('click', () => seek((want === null ? audio.currentTime : want) - 5));
    foot.querySelector('.f5').addEventListener('click', () => seek((want === null ? audio.currentTime : want) + 5));
    sp.addEventListener('click', () => { speed = SPEED[(SPEED.indexOf(speed) + 1) % SPEED.length]; try { localStorage.recSpeed = speed; } catch (e) { /* 이번만 */ } rate(); });
    body.append(files, kinds, lines, foot); box.append(body);
    pick(items.find(x => !x.error) || items[0]);
    if (!item.error) play();
  }
});
"""

_PLAY = ('<i aria-hidden="true"><svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg></i>')


def cards(vault, data: dict) -> str:
    """이 노트와, 이 노트가 나온 수집함 노트들의 녹음 듣기 칸. 없으면 빈 글."""
    path, props = data["path"], data["properties"]
    title = path.rsplit("/", 1)[-1].removesuffix(".md").lower()
    if path.startswith(INBOX + "/"):
        found = [data]
    else:
        near = [vault.index.path_of(t) for t in link_targets(props.get("source"))] + list(data.get("backlinks") or [])
        found = []
        for p in dict.fromkeys(x for x in near if x and x.startswith(INBOX + "/")):
            try:
                d = vault.read(p)
            except NoteError:
                continue
            made = {t.lower() for t in link_targets(d["properties"].get("notes"))}
            if title in made or any(vault.index.path_of(t) == path for t in made) or p in near[:len(link_targets(props.get("source")))]:
                found.append(d)
    out = []
    for d in found:
        if not (d["properties"].get("raw") and _HAS.search(d["body"])):
            continue
        label = "" if d is data else d["title"]
        out.append(f'<section class="rec" data-n="{html.escape(str(vault.ref_of(d["path"])))}" aria-label="통화 녹음">'
                   f'<button type="button" class="open" aria-expanded="false">{_PLAY}녹음 듣기'
                   + (f"<small>{html.escape(label)}</small>" if label else "")
                   + '</button><p class="rmsg" role="status" hidden></p></section>')
    return "".join(out)
