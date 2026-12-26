"""설정. 값은 환경 변수와 에이전트 파일(agents.yaml)에서 읽는다. 저장소에는 예시만 둔다."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


# 받아쓰기 기본 모델(Apache 2.0, 약 2.2GB). PC의 Ollama에 없으면 서버가 받게 한다. NOTE_STT_MODEL=off면 끈다
STT_MODEL = "hf.co/ggml-org/Qwen3-ASR-1.7B-GGUF:Q8_0"


@dataclass(frozen=True)
class AgentRule:
    name: str
    grade: str
    match: dict[str, str]  # 토큰 클레임 -> 값. 모두 맞아야 이 에이전트로 본다.
    space: str = ""  # 이 에이전트가 쓰는 회원 공간. 비우면 기본 공간


@dataclass(frozen=True)
class Settings:
    vault: Path
    index_path: Path
    git: bool = True
    tz: str = "Asia/Seoul"
    mask_allow: frozenset[str] = frozenset()
    reject_sensitive: bool = False  # 창구가 에이전트 글의 민감 정보를 거부할지(기본: 받는다)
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
    # auth_mode=token 일 때: 고정 토큰 -> (에이전트 이름, 등급)
    tokens: dict[str, tuple[str, str]] = field(default_factory=dict)
    # auth_mode=local 일 때: 계정·토큰 저장 파일
    auth_db: Path = Path("./data/auth.sqlite3")
    # 입력 처리기(수집)
    secret_hashes: Path | None = None  # 비밀 값 해시 목록 (입력 처리기가 쓰고 창구가 읽는다)
    private_dir: Path | None = None  # 80-private. 입력 처리기(쓰기), 창구 웹 보기·WebDAV(읽기 전용). MCP 도구는 안 씀
    raw_dir: Path | None = None  # 수집 원본. 입력 처리기에만 마운트
    # 로컬 AI 보강 검사(Ollama 호환 API). 비우면 규칙 마스킹만 한다. 기존 노트 이관은 이것이 있어야 한다.
    llm_url: str = ""
    llm_model: str = ""
    llm_timeout: float = 180.0
    stt_model: str = ""  # 녹음 받아쓰기 모델(같은 Ollama). 비우면 받아쓰지 않는다
    # 회원별 공간. 기본 공간은 위 경로(vault·private_dir·raw_dir) 그대로, 다른 공간은 아래 루트의 <이름> 폴더
    default_space: str = "main"
    spaces_dir: Path | None = None  # 볼트 루트 (창구·수집·린터·알림·WebDAV)
    spaces_private_dir: Path | None = None  # 비밀 노트 루트 (수집, 창구 웹 보기·WebDAV는 읽기 전용)
    spaces_raw_dir: Path | None = None  # 수집 원본 루트 (수집만)
    # 웹 푸시 구독·알림함. 비우면 색인 파일 옆 push.sqlite3. 알림 서비스와 같은 파일을 써야 한다.
    push_db: Path | None = None
    embed_dir: Path | None = None  # 뜻으로 찾기 모델 폴더(서버 이미지가 정한다). 비우면 글자로만 찾는다

    @property
    def push_path(self) -> Path:
        return self.push_db or self.index_path.parent / "push.sqlite3"

    @property
    def resource_url(self) -> str:
        return self.public_url.rstrip("/") + "/mcp"


def _bool(v: str | None, default: bool) -> bool:
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _path(v: str | None) -> Path | None:
    return Path(v) if v and v.strip() else None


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
        rules.append(AgentRule(name=name, grade=spec.get("grade", "read"), match=dict(spec.get("match") or {}),
                               space=str(spec.get("space") or "")))
    return tuple(rules)


def parse_tokens(raw: str) -> dict[str, tuple[str, str]]:
    """NOTE_TOKENS="이름:등급:토큰,이름@공간:등급:토큰". 공간을 빼면 기본 공간."""
    out = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        name, grade, token = item.split(":", 2)
        if len(token) < 24:
            raise ValueError(f"{name}의 토큰이 너무 짧습니다. 24자 이상 무작위 값을 쓰세요.")
        out[token] = (name, grade)
    return out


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
        reject_sensitive=_bool(e.get("NOTE_REJECT_SENSITIVE"), False),
        host=e.get("NOTE_HOST", "0.0.0.0"),
        port=int(e.get("NOTE_PORT", "8080")),
        auth_mode=e.get("NOTE_AUTH", "oauth"),
        public_url=e.get("NOTE_PUBLIC_URL", ""),
        issuer=e.get("NOTE_OAUTH_ISSUER", ""),
        jwks_url=e.get("NOTE_OAUTH_JWKS_URL", ""),
        audience=e.get("NOTE_OAUTH_AUDIENCE", ""),
        local_agent=e.get("NOTE_LOCAL_AGENT", "local"),
        local_grade=e.get("NOTE_LOCAL_GRADE", "read"),
        auth_db=Path(e.get("NOTE_AUTH_DB") or Path(e.get("NOTE_INDEX", "./data/index.sqlite3")).parent / "auth.sqlite3"),
        secret_hashes=Path(e["NOTE_SECRET_HASHES"]) if e.get("NOTE_SECRET_HASHES") else None,
        private_dir=Path(e["NOTE_PRIVATE_DIR"]) if e.get("NOTE_PRIVATE_DIR") else None,
        raw_dir=Path(e["NOTE_RAW_DIR"]) if e.get("NOTE_RAW_DIR") else None,
        llm_url=e.get("NOTE_LLM_URL", ""),
        llm_model=e.get("NOTE_LLM_MODEL", ""),
        llm_timeout=float(e.get("NOTE_LLM_TIMEOUT", "180")),
        stt_model="" if (stt := e.get("NOTE_STT_MODEL", "").strip() or STT_MODEL).lower() == "off" else stt,
        default_space=e.get("NOTE_DEFAULT_SPACE", "main").strip() or "main",
        spaces_dir=_path(e.get("NOTE_SPACES_DIR")),
        spaces_private_dir=_path(e.get("NOTE_SPACES_PRIVATE_DIR")),
        spaces_raw_dir=_path(e.get("NOTE_SPACES_RAW_DIR")),
        push_db=_path(e.get("NOTE_PUSH_DB")),
        embed_dir=_path(e.get("NOTE_EMBED_DIR")),
        tokens=parse_tokens(e.get("NOTE_TOKENS", "")),
        agents=load_agents(Path(agents_file) if agents_file else None, e.get("NOTE_AGENTS")),
    )
