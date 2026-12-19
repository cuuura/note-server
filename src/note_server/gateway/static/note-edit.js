'use strict';
// 노트 본문 편집(WYSIWYG). 옵시디언 문법([[링크]], ![[끼워 넣기]], ==강조==, %%주석%%, <IP-1> 같은 가린 자리)은
// 편집기 안에서 통째로 한 덩어리(칩)로 두어 깨지지 않게 하고, 저장할 때 원래 글자로 되돌린다.
// 서버는 '불러온 직후 편집기가 낸 글'과 '저장할 글'의 차이만 원래 노트에 얹으므로 손대지 않은 줄은 그대로 남는다.
(function () {
  const PH = /<([A-Z][A-Z0-9_]*-\d+)>/g;
  const WIDGET = /!?\[\[[^\]\n]+\]\]|\u27e6[A-Z][A-Z0-9_]*-\d+\u27e7|==[^=\n]+==|%%[^%\n]+%%/;
  function pre(md) { return md.replace(PH, '\u27e6$1\u27e7'); }
  function unescapeLink(s) { return s.replace(/\\([\\\[\]|#.,_*!()-])/g, '$1'); }
  function post(md) {
    let out = md.replace(/\$\$widget\d+ ([\s\S]+?)\$\$/g, '$1');
    out = out.replace(/\u27e6([A-Z][A-Z0-9_]*-\d+)\u27e7/g, '<$1>');
    const fence = /^\s*(```|~~~)/;
    let inCode = false;
    const lines = out.split('\n').map(line => {
      if (fence.test(line)) { inCode = !inCode; return line; }
      if (inCode) return line;
      // 새로 친 [[링크]]·![[끼워 넣기]]·==강조==는 편집기가 \[\[ 처럼 막아 둔다: 풀어 준다
      line = line.replace(/(\\?!)?\\\[\\\[((?:(?!\\\]\\\]).)+)\\\]\\\]/g, (m, bang, inner) => (bang ? '!' : '') + '[[' + unescapeLink(inner) + ']]');
      line = line.replace(/\\=\\=/g, '==');
      // 굳이 막을 필요 없는 문장부호 앞 \ 를 지운다(줄 앞 '1.' '#' 처럼 뜻이 바뀌는 자리는 남김)
      line = line.replace(/\\([,!?:;'"~%])/g, '$1');
      line = line.replace(/(?<=\S)\\([.#|])/g, (m, c) => c);
      line = line.replace(/(?<=[\p{L}\p{N}])\\_(?=[\p{L}\p{N}])/gu, '_');
      // C:\\temp 처럼 글자 앞 \\ 는 원래 \ 하나(줄 끝 \\ 는 줄바꿈이라 남김)
      line = line.replace(/\\\\(?=[\p{L}\p{N}])/gu, '\\');
      // 글머리 기호는 옵시디언처럼 '-'
      line = line.replace(/^(\s*)\* (?=\S|$)/, '$1- ');
      return line;
    });
    return lines.join('\n').replace(/\s+$/, '');
  }
  window.NoteEdit = {pre, post, WIDGET};
  const root = document.getElementById('nedit');
  if (!root || !window.ToastEditor) return;
  const src = document.getElementById('nedit-src').value;
  const form = document.getElementById('nedit-form');
  const msg = document.getElementById('nedit-msg');
  const mobile = window.matchMedia('(max-width: 760px)').matches;
  const chip = text => { const s = document.createElement('span'); s.className = 'ne-chip';
    if (text.startsWith('\u27e6')) text = '<' + text.slice(1, -1) + '>';
    s.textContent = text; return s; };
  const ed = new window.ToastEditor({
    el: root, initialEditType: 'wysiwyg', previewStyle: 'tab', height: 'auto', minHeight: mobile ? '55vh' : '480px',
    initialValue: pre(src), language: 'ko-KR', usageStatistics: false, hideModeSwitch: false, autofocus: false,
    theme: window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light',
    widgetRules: [{rule: WIDGET, toDOM: chip}],
    toolbarItems: mobile
      ? [['heading', 'bold', 'strike'], ['ul', 'ol', 'task'], ['link', 'code', 'codeblock']]
      : [['heading', 'bold', 'italic', 'strike'], ['hr', 'quote'], ['ul', 'ol', 'task', 'indent', 'outdent'],
         ['table', 'link'], ['code', 'codeblock']],
  });
  const base = post(ed.getMarkdown());
  let dirty = false, busy = false;
  ed.on('change', () => { dirty = post(ed.getMarkdown()) !== base; form.classList.toggle('dirty', dirty); });
  window.addEventListener('beforeunload', e => { if (dirty && !busy) { e.preventDefault(); e.returnValue = ''; } });
  function say(text, err) { msg.textContent = text; msg.className = 'flash' + (err ? ' err' : ''); msg.hidden = !text; }
  // 저장 규칙에 걸리면: 걸린 규칙과 고치는 법을 보이고 '무시하고 저장' 버튼을 준다.
  function sayProblems(d) {
    say('저장 규칙에 맞지 않아 저장하지 않았어요.', true);
    const ul = document.createElement('ul'); ul.className = 'nprob';
    for (const p of d.problems) {
      const li = document.createElement('li');
      const tag = document.createElement('b'); tag.textContent = p.rule; li.append(tag, ' ' + p.message);
      if (p.fix) { const f = document.createElement('small'); f.textContent = '고치는 법: ' + p.fix; li.append(f); }
      ul.append(li);
    }
    const act = document.createElement('div'); act.className = 'nprob-act';
    const b = document.createElement('button'); b.type = 'button'; b.className = 'gh'; b.textContent = '무시하고 저장';
    b.addEventListener('click', () => save(true));
    const tip = document.createElement('small');
    tip.textContent = '늘 무시하려면 볼트 점검 화면의 ‘저장 규칙 설정’에서 규칙을 끄세요.';
    act.append(b, tip);
    msg.append(ul, act);
  }
  async function save(force) {
    if (busy) return;
    const body = post(ed.getMarkdown());
    if (body === base) { say('바뀐 내용이 없어요.'); return; }
    busy = true; form.classList.add('busy'); say('');
    try {
      const r = await fetch('/notes/edit', {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', 'X-CSRF': form.dataset.csrf},
        body: JSON.stringify({path: form.dataset.path, version: form.dataset.version, base: base, body: body,
                              force: force === true})});
      const d = await r.json().catch(() => ({}));
      if (r.ok && d.ok) { dirty = false; location.href = d.url; return; }
      if (r.status === 422 && d.can_force && d.problems) sayProblems(d);
      else say(d.error || ('저장하지 못했어요 (' + r.status + ')'), true);
    } catch (e) { say('서버에 닿지 못했어요. 연결을 확인하고 다시 눌러 주세요.', true); }
    busy = false; form.classList.remove('busy');
  }
  form.addEventListener('submit', e => { e.preventDefault(); save(); });
  document.addEventListener('keydown', e => {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === 's') { e.preventDefault(); save(); }
  });
})();
