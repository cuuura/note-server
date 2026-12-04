"""설정. 값은 환경 변수와 에이전트 파일(agents.yaml)에서 읽는다. 저장소에는 예시만 둔다."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class AgentRule:
    name: str
    grade: str
    match: dict[str, str]  # 토큰 클레임 -> 값. 모두 맞아야 이 에이전트로 본다.


@dataclass(frozen=True)
class Settings:
    vault: Path
    index_path: Path
    git: bool = True
    tz: str = "Asia/Seoul"
    mask_allow: frozenset[str] = frozenset()
    host: str = "0.0.0.0"
    port: int = 8080
    # 인증. auth_mode=none 은 stdio·로컬 개발 전용
    auth_mode: str = "oauth"
    public_url: str = ""  # 예: https://notes.example.com  (리소스 주소는 public_url + /mcp)
    issuer: str = ""  # authentik 공급자의 issuer
    jwks_url: str = ""
    audience: str = ""  # 비우면 리소스 주소
    local_agent: str = "local"
    local_grade: str = "read"
    agents: tuple[AgentRule, ...] = field(default_factory=tuple)

    @property
    def resource_url(self) -> str:
        return self.public_url.rstrip("/") + "/mcp"


def _bool(v: str | None, default: bool) -> bool:
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def load_agents(path: Path | None, inline: str | None = None) -> tuple[AgentRule, ...]:
    """inline(NOTE_AGENTS, YAML 문자열)이 있으면 그것을, 없으면 파일을 읽는다."""
    if inline and inline.strip():
        data: dict[str, Any] = yaml.safe_load(inline) or {}
    elif path and path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    else:
        return ()
    if "agents" not in data:
        data = {"agents": data}
    rules = []
    for name, spec in (data.get("agents") or {}).items():
        rules.append(AgentRule(name=name, grade=spec.get("grade", "read"), match=dict(spec.get("match") or {})))
    return tuple(rules)


def from_env(env: dict[str, str] | None = None) -> Settings:
    e = env if env is not None else os.environ
    vault = Path(e.get("NOTE_VAULT", "./vault"))
    allow = frozenset(x.strip() for x in e.get("NOTE_MASK_ALLOW", "").split(",") if x.strip())
    agents_file = e.get("NOTE_AGENTS_FILE")
    return Settings(
        vault=vault,
        index_path=Path(e.get("NOTE_INDEX", "./data/index.sqlite3")),
        git=_bool(e.get("NOTE_GIT"), True),
        tz=e.get("NOTE_TZ", "Asia/Seoul"),
        mask_allow=allow,
        host=e.get("NOTE_HOST", "0.0.0.0"),
        port=int(e.get("NOTE_PORT", "8080")),
        auth_mode=e.get("NOTE_AUTH", "oauth"),
        public_url=e.get("NOTE_PUBLIC_URL", ""),
        issuer=e.get("NOTE_OAUTH_ISSUER", ""),
        jwks_url=e.get("NOTE_OAUTH_JWKS_URL", ""),
        audience=e.get("NOTE_OAUTH_AUDIENCE", ""),
        local_agent=e.get("NOTE_LOCAL_AGENT", "local"),
        local_grade=e.get("NOTE_LOCAL_GRADE", "read"),
        agents=load_agents(Path(agents_file) if agents_file else None, e.get("NOTE_AGENTS")),
    )
