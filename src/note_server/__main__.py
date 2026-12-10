"""실행: `note-server serve` (HTTP), `note-server stdio` (로컬 에이전트), `note-server reindex`,
`note-server lint`, `note-server user ...` (NOTE_AUTH=local 계정 관리),
`note-server remind [test|chats|once]` (텔레그램 일정 알림)."""

from __future__ import annotations

import argparse
import sys

from .config import from_env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="note-server")
    parser.add_argument("command", choices=["serve", "stdio", "reindex", "lint", "user", "intake", "remind"])
    parser.add_argument("rest", nargs="*", help="user: add|passwd|grade|del|list 이름 [등급]")
    parser.add_argument("--every", type=float, default=0, help="lint·remind: 초 단위 반복 간격 (0이면 한 번)")
    parser.add_argument("--agent", default=None, help="user add: 커밋에 남을 에이전트 이름 (기본: 계정 이름)")
    parser.add_argument("--reviewer", action="store_true", help="user add: 승인 화면(/review)에 들어갈 사람 계정")
    args = parser.parse_args(argv)
    settings = from_env()

    if args.command == "user":
        return _user(settings, args)

    if args.command == "reindex":
        from .core.index import Index

        n = Index(settings.vault.resolve(), settings.index_path).sync()
        print(f"색인 갱신: {n}개 파일")
        return 0

    if args.command == "lint":
        import json
        import os
        import time

        from .core.vault import Vault
        from .linter import LintOptions, run

        e = os.environ
        opts = LintOptions(
            quiet_minutes=float(e.get("NOTE_LINT_QUIET_MINUTES", "10")),
            autolink=e.get("NOTE_LINT_AUTOLINK", "report"),
            hub_max=int(e.get("NOTE_LINT_HUB_MAX", "40")),
            common_min=int(e.get("NOTE_LINT_COMMON_MIN", "30")),
        )
        vault = Vault(settings.vault, settings.index_path, git=settings.git, tz=settings.tz,
                      mask_allow=settings.mask_allow, secret_hashes=settings.secret_hashes)
        while True:
            r = run(vault, opts)
            print(json.dumps({"normalized": len(r.normalized), "autolink_candidates": len(r.linked),
                              "report_written": r.report_written}, ensure_ascii=False), flush=True)
            if args.every <= 0:
                return 0
            time.sleep(args.every)

    if args.command == "remind":
        return _remind(settings, args)

    if args.command == "intake":
        import os

        import uvicorn

        from .intake.app import IntakeApp

        port = int(os.environ.get("NOTE_INTAKE_PORT", "12097"))
        intake = IntakeApp(settings)
        intake.start_worker()
        intake.start_maintenance(float(os.environ.get("NOTE_RECHECK_MINUTES", "30")) * 60)
        uvicorn.run(intake.app(), host=settings.host, port=port, proxy_headers=True,
                    forwarded_allow_ips="*")
        return 0

    from .gateway.mcp_app import build

    if args.command == "stdio":
        if settings.auth_mode != "none":
            print("stdio는 NOTE_AUTH=none 일 때만 씁니다.", file=sys.stderr)
            return 2
        build(settings).run("stdio")
        return 0

    import uvicorn

    app = build(settings).streamable_http_app(host=settings.host)
    if settings.auth_mode == "token":
        from .gateway.auth import QueryKeyMiddleware

        app = QueryKeyMiddleware(app)
    elif settings.auth_mode == "none":
        print("경고: NOTE_AUTH=none 으로 HTTP를 엽니다. 외부에 노출하지 마세요.", file=sys.stderr)
    uvicorn.run(app, host=settings.host, port=settings.port, proxy_headers=True, forwarded_allow_ips="*",
                access_log=settings.auth_mode != "token")  # ?key= 토큰이 로그에 남지 않게
    return 0


def _password() -> str:
    import getpass
    import os

    pw = os.environ.get("NOTE_NEW_PASSWORD")
    if pw:
        return pw
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\n")
    a = getpass.getpass("비밀번호 (12자 이상): ")
    if a != getpass.getpass("한 번 더: "):
        raise ValueError("두 비밀번호가 다릅니다.")
    return a


def _user(settings, args) -> int:
    from .gateway.accounts import Accounts

    acc = Accounts(settings.auth_db)
    sub, *rest = args.rest or ["list"]
    try:
        if sub == "list":
            for u in acc.list_users():
                print(f"{u.username}\t{u.grade}\t에이전트={u.agent}" + ("\t검토자" if u.reviewer else "")
                      + ("\t꺼짐" if u.disabled else ""))
        elif sub == "add" and len(rest) == 2:
            acc.add_user(rest[0], _password(), rest[1], args.agent, reviewer=args.reviewer)
            print(f"추가함: {rest[0]} ({rest[1]})")
        elif sub == "passwd" and len(rest) == 1:
            acc.set_password(rest[0], _password())
            print(f"비밀번호를 바꾸고 발급된 토큰을 모두 끊었습니다: {rest[0]}")
        elif sub == "grade" and len(rest) == 2:
            acc.set_grade(rest[0], rest[1])
            print(f"등급 변경: {rest[0]} -> {rest[1]}")
        elif sub == "reviewer" and len(rest) == 2 and rest[1] in ("on", "off"):
            acc.set_reviewer(rest[0], rest[1] == "on")
            print(f"검토 권한 {'부여' if rest[1] == 'on' else '해제'}: {rest[0]}")
        elif sub == "del" and len(rest) == 1:
            acc.delete_user(rest[0])
            print(f"삭제함: {rest[0]}")
        else:
            print("사용법: note-server user list | add 이름 등급 [--reviewer] | passwd 이름 | grade 이름 등급 "
                  "| reviewer 이름 on|off | del 이름",
                  file=sys.stderr)
            return 2
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


def _remind(settings, args) -> int:
    from .core.vault import Vault
    from .reminder import TelegramError, chats, config_from_env, loop, run_once, telegram_sender

    cfg = config_from_env()
    sub = args.rest[0] if args.rest else ""
    if sub == "chats":
        if not cfg.token:
            print("NOTE_TELEGRAM_TOKEN이 없습니다.", file=sys.stderr)
            return 2
        try:
            found = chats(cfg.token)
        except TelegramError as e:
            print(e, file=sys.stderr)
            return 1
        if not found:
            print("봇에게 온 메시지가 없습니다. 텔레그램에서 봇에게 아무 말이나 보낸 뒤 다시 실행하세요.")
        for c in found:
            print(f"{c['chat_id']}\t{c['type']}\t{c['name']}")
        return 0
    if not cfg.ready:
        print("NOTE_TELEGRAM_TOKEN과 NOTE_TELEGRAM_CHAT_ID가 필요합니다.", file=sys.stderr)
        if args.every <= 0:
            return 2
    if sub == "test":
        try:
            telegram_sender(cfg)("✅ 노트 서버 일정 알림 연결 시험입니다." + (f"\n\n일정 페이지: {cfg.link}" if cfg.link else ""))
        except TelegramError as e:
            print(e, file=sys.stderr)
            return 1
        print("보냈습니다.")
        return 0
    vault = Vault(settings.vault, settings.index_path, git=False, tz=settings.tz)
    if sub == "once" or args.every <= 0:
        print(run_once(vault, cfg, telegram_sender(cfg)))
        return 0
    loop(vault, cfg, args.every)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
