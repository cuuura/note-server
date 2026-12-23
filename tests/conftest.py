import subprocess
from pathlib import Path

import pytest

from note_server.core.vault import Agent, Vault

HUB = """---
type: hub
status: verified
---

데이터베이스 허브
"""

CUSTOMER = """---
type: customer
status: verified
---

## 개요

A사

## 요청·접근 절차

담당 부서를 거친다.
"""

PROJECT = """---
type: project
customer: "[[A사]]"
state: active
period: 2026-11 ~ 2027-02
status: verified
---

## 범위

차세대 시스템 구축

## 대상 서버

A사 운영 WAS 1
"""


@pytest.fixture
def vault_dir(tmp_path: Path) -> Path:
    v = tmp_path / "vault"
    for folder, name, text in (
        ("30-hubs", "데이터베이스", HUB),
        ("30-hubs", "서버·OS", HUB),
        ("25-customers", "A사", CUSTOMER),
        ("20-projects", "A사 차세대 시스템 구축", PROJECT),
        ("80-private", "A사 운영 WAS 1 접속", "---\ntype: secret\n---\n10.1.2.3\n"),
    ):
        (v / folder).mkdir(parents=True, exist_ok=True)
        (v / folder / f"{name}.md").write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(v)], check=True)
    subprocess.run(["git", "-C", str(v), "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(v), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed"], check=True)
    return v


@pytest.fixture
def vault(vault_dir: Path, tmp_path: Path) -> Vault:
    return Vault(vault_dir, tmp_path / "index.sqlite3", sync_interval=0, reject_sensitive=True)


@pytest.fixture
def full() -> Agent:
    return Agent("claude-app", "full")


@pytest.fixture
def drafter() -> Agent:
    return Agent("server-agent", "draft")


HOWTO_SECTIONS = {
    "사전 조건": "대상 DB 백업 완료",
    "절차": "1. 덤프\n2. 문자셋 확인\n3. 적재",
    "확인 방법": "건수 비교",
    "되돌리기": "백업에서 복원",
}

HOWTO_PROPS = {"summary": "DB를 옮기는 순서", "hubs": ["[[데이터베이스]]"], "applies_to": ["[[Oracle 19c]]"]}
