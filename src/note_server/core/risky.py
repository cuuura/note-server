"""초안 속 위험해 보이는 명령을 찾아 승인 화면에 알린다.

서버는 노트의 명령을 실행하지 않는다. 사람이 승인한 노트를 믿고 그대로 따라 치는 일을 막으려는 표시일 뿐이라
저장을 거부하지 않고, 놓치는 것도 잘못 잡는 것도 있을 수 있다.
"""

from __future__ import annotations

import re

MAX_SCAN = 200_000
MAX_LINE = 2_000
MAX_HITS = 20

_I = re.IGNORECASE
# (설명, 패턴). 패턴은 한 줄 안에서만 보고, 길이 상한을 둬 긴 줄에서도 느려지지 않게 한다.
_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("파일을 통째로 지움", re.compile(r"\brm\s+(?:-[a-z-]+\s+){0,5}-[a-z]*(?:r[a-z]*f|f[a-z]*r)\b"
                             r"|\brm\s+(?:-[a-z-]+\s+){0,4}(?:-[a-z]*r[a-z]*\s+(?:-[a-z-]+\s+){0,3}-[a-z]*f|-[a-z]*f[a-z]*\s+(?:-[a-z-]+\s+){0,3}-[a-z]*r)"
                             r"|\brm\s+.{0,40}--no-preserve-root", _I)),
    ("파일을 통째로 지움", re.compile(r"\b(?:del|erase)\s+(?:/[a-z]\s+){0,4}/[sq]\b|\b(?:rd|rmdir)\s+(?:/[a-z]\s+){0,2}/s\b"
                             r"|\bRemove-Item\b.{0,200}-Recurse", _I)),
    ("디스크를 지우거나 덮어씀", re.compile(r"\bmkfs(?:\.\w+)?\s|\bdd\s+.{0,200}\bof=/dev/|\bformat\s+[a-z]:|\bwipefs\b"
                                 r"|\bdiskpart\b|\bshred\s|>\s*/dev/(?:sd|nvme|hd|vd)", _I)),
    ("내려받아 바로 실행", re.compile(r"\b(?:curl|wget|fetch)\b.{0,300}\|\s*(?:sudo\s+)?(?:ba|z|da|k)?sh\b"
                               r"|\b(?:iex|Invoke-Expression)\b.{0,300}(?:DownloadString|Invoke-WebRequest|\biwr\b|\birm\b|Invoke-RestMethod)"
                               r"|\b(?:iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b.{0,300}\|\s*(?:iex|Invoke-Expression)\b"
                               r"|\b(?:ba)?sh\s+-c\s+[\"']?\$\((?:curl|wget)\b|\b(?:ba)?sh\s+<\(\s*(?:curl|wget)\b", _I)),
    ("숨긴(인코딩된) 명령 실행", re.compile(r"\bbase64\s+(?:-d|--decode)\b.{0,200}\|\s*(?:sudo\s+)?(?:ba|z)?sh\b"
                                  r"|\bpowershell(?:\.exe)?\b.{0,200}\s-e(?:nc(?:odedcommand)?)?\s+[A-Za-z0-9+/=]{20,}"
                                  r"|\bcertutil\b.{0,200}-(?:urlcache|decode)\b|\bmshta\s+(?:https?:|javascript:|vbscript:)"
                                  r"|\bregsvr32\b.{0,200}/i:https?:", _I)),
    ("DB를 지우거나 비움", re.compile(r"\bdrop\s+(?:database|schema|table|user|tablespace)\b|\btruncate\s+table\b", _I)),
    ("조건 없이 전체 삭제·수정", re.compile(r"\bdelete\s+from\s+[\w.\"`\[\]]{1,200}\s*(?:;|$)"
                                   r"|\bupdate\s+[\w.\"`\[\]]{1,200}\s+set\s+(?:(?!\bwhere\b).){1,800}(?:;|$)", _I)),
    ("권한을 모두에게 엶", re.compile(r"\bchmod\s+(?:-[a-z]+\s+)?[0-7]?777\b|\bchown\s+-R\s+.{0,80}\s/(?:\s|$)"
                               r"|\bgrant\s+all\b.{0,200}\bto\b.{0,200}(?:public|'%')|\bicacls\b.{0,200}Everyone:\(?F", _I)),
    ("보안 기능을 끔", re.compile(r"\bsetenforce\s+0\b|\bufw\s+disable\b|\bsystemctl\s+(?:stop|disable)\s+(?:firewalld|ufw|apparmor)"
                             r"|\biptables\s+-F\b|\bnetsh\s+advfirewall\b.{0,100}\bstate\s+off\b"
                             r"|\bSet-MpPreference\b.{0,200}-Disable\w+\s+\$?true|\bSet-ExecutionPolicy\s+(?:Unrestricted|Bypass)", _I)),
    ("기록을 강제로 덮어씀", re.compile(r"\bgit\s+push\b.{0,200}(?:--force(?!-with-lease)|\s-f\b)|\bgit\s+reset\s+--hard\b"
                                r"|\bgit\s+clean\s+-[a-z]*f[a-z]*d|\bhistory\s+-c\b", _I)),
    ("시스템을 멈추거나 재시작", re.compile(r"\bshutdown\s+(?:-[hrP]|/[srp])\b|\b(?:reboot|poweroff|halt)\b\s*(?:;|$|-f)"
                                 r"|\binit\s+[06]\b|\bkill\s+-9\s+-?1\b|:\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", _I)),
    ("계정·키·예약 작업을 건드림", re.compile(r">>?\s*~?/?(?:[\w./-]{0,100}/)?\.ssh/authorized_keys|\bcrontab\s+-r\b"
                                   r"|>>?\s*/etc/(?:passwd|shadow|sudoers|cron\S*)|\breg\s+delete\b|\bnet\s+user\s+\S+\s+\S+\s+/add\b"
                                   r"|\bNOPASSWD\s*:\s*ALL", _I)),
]


def risky_commands(text: str) -> list[dict]:
    """[{line, why, text}] — 위험해 보이는 명령이 있는 줄. 한 줄에 여러 이유면 이유를 모은다."""
    hits: list[dict] = []
    for no, line in enumerate((text or "")[:MAX_SCAN].splitlines(), 1):
        if len(line) < 5:
            continue
        seg = line[:MAX_LINE]
        why: list[str] = []
        for label, pat in _RULES:
            if label not in why and pat.search(seg):
                why.append(label)
        if why:
            hits.append({"line": no, "why": why, "text": seg.strip()[:200]})
            if len(hits) >= MAX_HITS:
                break
    return hits
