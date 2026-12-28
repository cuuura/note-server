"""실행: `note-server serve` (HTTP), `note-server stdio` (로컬 에이전트), `note-server reindex`,
`note-server lint`, `note-server user ...` (NOTE_AUTH=local 계정 관리),
`note-server remind [test|once]` (일정 알림, 웹 푸시), `note-server space list|add 이름` (회원 공간), `note-server webdav` (읽기 전용 WebDAV)."""

from __future__ import annotations

import argparse
import sys

from .config import from_env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="note-server")
    parser.add_argument("command", choices=["serve", "stdio", "reindex", "lint", "user", "intake", "remind",
                                                       "space", "webdav"])
    parser.add_argument("rest", nargs="*", help="user: add|passwd|grade|space|del|list 이름 [등급]")
    parser.add_argument("--space", default=None,
                        help="user add: 이 계정이 쓰는 회원 공간 (기본: 사람 계정은 아이디 이름의 새 공간, 에이전트는 기본 공간)")
    parser.add_argument("--every", type=float, default=0, help="lint·remind: 초 단위 반복 간격 (0이면 한 번)")
    parser.add_argument("--agent", default=None, help="user add: 커밋에 남을 에이전트 이름 (기본: 계정 이름)")
    parser.add_argument("--reviewer", action="store_true", help="user add: 승인 화면(/review)에 들어갈 사람 계정")
    args = parser.parse_args(argv)
    settings = from_env()

    if args.command == "user":
        return _user(settings, args)

    if args.command == "space":
        return _space(settings, args)

    if args.command == "webdav":
        import os

        import uvicorn

        from .webdav import DavApp

        from .watch import Watch, start_beat

        app = DavApp(settings, default_folder=os.environ.get("NOTE_DAV_FOLDER", "work").strip() or "work")
        port = int(os.environ.get("NOTE_DAV_PORT", "12096"))
        start_beat(Watch(settings), "webdav", port, "/dav/health")
        uvicorn.run(app, host=settings.host, port=port,
                    proxy_headers=True, forwarded_allow_ips="*")
        return 0

    if args.command == "reindex":
        from .core.index import Index
        from .core.spaces import Spaces

        sp = Spaces(settings)
        for name in sp.names():
            p = sp.paths(name)
            p.index.parent.mkdir(parents=True, exist_ok=True)
            n = Index(p.vault.resolve(), p.index).sync()
            print(f"색인 갱신({name}): {n}개 파일")
        return 0

    if args.command == "lint":
        import json
        import os
        import time

        from .linter import LintOptions, run

        e = os.environ
        opts = LintOptions(
            quiet_minutes=float(e.get("NOTE_LINT_QUIET_MINUTES", "10")),
            autolink=e.get("NOTE_LINT_AUTOLINK", "report"),
            hub_max=int(e.get("NOTE_LINT_HUB_MAX", "40")),
            common_min=int(e.get("NOTE_LINT_COMMON_MIN", "30")),
        )
        from .core.spaces import Spaces
        from .watch import write_lint_beat

        sp = Spaces(settings)
        while True:
            sp.forget_gone()
            for name in sp.names():  # 새로 만든 공간도 다음 바퀴에 들어온다
                if args.every > 0:
                    write_lint_beat(settings.vault, args.every)
                try:
                    r = run(sp.vault(name), opts)
                except Exception as e:  # noqa: BLE001 - 한 공간의 오류가 다른 공간을 막지 않게
                    print(f"정리 오류({name}): {type(e).__name__}: {e}", flush=True)
                    continue
                print(json.dumps({"space": name, "normalized": len(r.normalized),
                                  "autolink_candidates": len(r.linked), "report_written": r.report_written},
                                 ensure_ascii=False), flush=True)
            if args.every <= 0:
                return 0
            write_lint_beat(settings.vault, args.every)
            time.sleep(args.every)

    if args.command == "remind":
        return _remind(settings, args)

    if args.command == "intake":
        import os

        import uvicorn

        from .intake.app import IntakeRouter

        port = int(os.environ.get("NOTE_INTAKE_PORT", "12097"))
        intake = IntakeRouter(settings)
        intake.start(float(os.environ.get("NOTE_RECHECK_MINUTES", "30")) * 60)
        from .watch import Watch, start_beat

        watch = Watch(settings)
        start_beat(watch, "intake", port, "/collect/health")
        intake.start_llm_watch(watch)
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

    from .core.pages import back_to_page

    from .core import semantic
    from .core.spaces import Spaces

    spaces = Spaces(settings)
    if settings.embed_dir is not None:  # 뜻으로 찾기: 모델은 이 프로세스(창구)만 읽는다
        semantic.start(settings.embed_dir, lambda: [spaces.vault(n).meaning for n in spaces.names()])
    app = build(settings, spaces=spaces).streamable_http_app(host=settings.host)
    app.add_exception_handler(405, back_to_page)
    if settings.auth_mode == "token":
        from .gateway.auth import QueryKeyMiddleware

        app = QueryKeyMiddleware(app)
    elif settings.auth_mode == "none":
        print("경고: NOTE_AUTH=none 으로 HTTP를 엽니다. 외부에 노출하지 마세요.", file=sys.stderr)
    elif settings.auth_mode == "local":
        from .gateway.accounts import Accounts

        if not Accounts(settings.auth_db).has_users():
            base = settings.public_url.rstrip("/")
            print(f"계정이 아직 없습니다. {base}/setup 에 처음 접속한 사람이 관리자 계정을 만듭니다. "
                  "공개 주소를 열기 전에 먼저 만들어 두세요.", file=sys.stderr)
    _watch(settings)
    uvicorn.run(app, host=settings.host, port=settings.port, proxy_headers=True, forwarded_allow_ips="*",
                access_log=settings.auth_mode != "token")  # ?key= 토큰이 로그에 남지 않게
    return 0


def _watch(settings) -> None:
    """창구: 살아 있다는 기록을 남기고, 알림 서비스와 함께 모든 서비스를 지켜본다."""
    from .push import PushStore
    from .watch import Watch, build_version, start_beat, start_watch

    watch, admins = Watch(settings), None
    watch.started(build_version())
    if settings.auth_mode == "local":
        from .gateway.accounts import Accounts

        acc = Accounts(settings.auth_db)

        def admins() -> list[tuple[str, str]]:
            return [(u.username, u.space or settings.default_space) for u in acc.list_users() if u.admin and not u.disabled]

    start_beat(watch, "gateway", settings.port, "/health")
    start_watch(watch, PushStore(settings.push_path, settings.public_url), admins)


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
    import os

    from .gateway.accounts import Accounts
    from .gateway.audit import CONSOLE, GRADE_KO, AdminLog, perm_changes

    acc = Accounts(settings.auth_db)
    sub, *rest = args.rest or ["list"]

    def log(kind: str, text: str, name: str, detail: str = "") -> None:  # 관리 화면의 관리 기록에 '서버 콘솔'로 남긴다
        AdminLog(acc).add(CONSOLE, kind, text, name, detail)

    def perm(name: str, change) -> None:
        old = acc.get_user(name)
        change()
        if old and (what := perm_changes(old, acc.get_user(name))):
            log("perm", "{}의 권한을 바꿈", name, what)

    try:
        if sub == "list":
            for u in acc.list_users():
                print(f"{u.username}\t{u.grade}\t에이전트={u.agent}\t공간={u.space or settings.default_space}"
                      + ("\t검토자" if u.reviewer else "") + ("\t관리자" if u.admin else "") + ("\tWebDAV" if acc.has_dav(u.username) else "") + ("\tTOTP" if u.totp else "")
                      + ("\t꺼짐" if u.disabled else ""))
        elif sub == "add" and len(rest) == 2:
            space_arg = args.space
            if space_arg is None and args.reviewer and settings.spaces_dir is not None:
                from .core.spaces import Spaces
                from .gateway.quota import Quotas

                sp = Spaces(settings)
                if not sp.exists(rest[0]):  # 사람마다 자기 노트 폴더
                    sp.create(rest[0])
                    Quotas(acc, sp).fresh(rest[0])
                space_arg = rest[0]
            space = _known_space(settings, space_arg or "")
            acc.add_user(rest[0], _password(), rest[1], args.agent, reviewer=args.reviewer, space=space)
            log("join", "{} 계정을 만듦", rest[0], f"공간 {space or settings.default_space}, 등급 {GRADE_KO[rest[1]]}")
            print(f"추가함: {rest[0]} ({rest[1]}, 공간 {space or settings.default_space})")
        elif sub == "space" and len(rest) == 2:
            space = _known_space(settings, rest[1])
            old = acc._require(rest[0]).space
            acc.set_space(rest[0], space)
            log("perm", "{}의 공간을 옮김", rest[0], f"{old or settings.default_space} → {space or settings.default_space}")
            print(f"공간 변경: {rest[0]} -> {space or settings.default_space} (발급된 토큰은 끊었습니다)")
        elif sub == "passwd" and len(rest) == 1:
            acc.set_password(rest[0], _password())
            log("login", "{}의 비밀번호를 재설정함", rest[0])
            print(f"비밀번호를 바꾸고 발급된 토큰을 모두 끊었습니다: {rest[0]}")
        elif sub == "grade" and len(rest) == 2:
            perm(rest[0], lambda: acc.set_grade(rest[0], rest[1]))
            print(f"등급 변경: {rest[0]} -> {rest[1]}")
        elif sub == "reviewer" and len(rest) == 2 and rest[1] in ("on", "off"):
            perm(rest[0], lambda: acc.set_reviewer(rest[0], rest[1] == "on"))
            print(f"검토 권한 {'부여' if rest[1] == 'on' else '해제'}: {rest[0]}")
        elif sub == "admin" and len(rest) == 2 and rest[1] in ("on", "off"):
            perm(rest[0], lambda: acc.set_admin(rest[0], rest[1] == "on"))
            print(f"관리자 {'지정' if rest[1] == 'on' else '해제'}: {rest[0]} (관리 화면은 /admin)")
        elif sub in ("disable", "enable") and len(rest) == 1:
            acc.set_disabled(rest[0], sub == "disable")
            log("perm", "{} 계정을 끔" if sub == "disable" else "{} 계정을 다시 켬", rest[0])
            print(f"계정을 {'껐습니다(발급된 토큰도 끊음)' if sub == 'disable' else '다시 켰습니다'}: {rest[0]}")
        elif sub == "webdav" and len(rest) in (1, 2) and (len(rest) == 1 or rest[1] == "off"):
            if len(rest) == 2:
                acc.clear_dav(rest[0])
                log("login", "{}의 WebDAV를 끔", rest[0])
                print(f"WebDAV를 껐습니다: {rest[0]}")
            else:
                pw = acc.set_dav(rest[0])
                log("login", "{}의 WebDAV 비밀번호를 만듦", rest[0])
                u = acc.get_user(rest[0])
                space = u.space or settings.default_space
                folder = os.environ.get("NOTE_DAV_FOLDER", "work") if space == settings.default_space else space
                print(f"WebDAV 비밀번호({rest[0]}): {pw}\n"
                      f"동기화 앱에는 서버 주소 .../dav, 아이디 {rest[0]}, 이 비밀번호, 원격 기본 폴더 {folder}.\n"
                      "이 비밀번호는 다시 보여 주지 않습니다. 잃어버리면 같은 명령으로 새로 만듭니다.")
        elif sub == "totp-reset" and len(rest) == 1:
            acc.totp_disable(rest[0])
            log("login", "{}의 TOTP를 끔", rest[0])
            print(f"TOTP를 껐습니다: {rest[0]} (비밀번호만으로 로그인한 뒤 설정 › 로그인 보안에서 다시 켭니다)")
        elif sub == "passkeys-clear" and len(rest) == 1:
            n = acc.passkey_clear(rest[0])
            log("login", "{}의 패스키를 지움", rest[0], f"{n}개")
            print(f"패스키 {n}개를 지웠습니다: {rest[0]}")
        elif sub == "del" and len(rest) == 1:
            acc.delete_user(rest[0])
            log("join", "{} 계정을 지움", rest[0])
            print(f"삭제함: {rest[0]}")
        else:
            print("사용법: note-server user list | add 이름 등급 [--reviewer] [--space 공간] | passwd 이름 "
                  "| grade 이름 등급 | space 이름 공간 | reviewer 이름 on|off | admin 이름 on|off "
                  "| disable 이름 | enable 이름 | webdav 이름 [off] | totp-reset 이름 | passkeys-clear 이름 | del 이름",
                  file=sys.stderr)
            return 2
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


def _known_space(settings, name: str) -> str:
    """계정에 적을 공간 이름. 기본 공간은 빈 값으로 적는다. 없는 공간이면 거절한다."""
    from .core.spaces import Spaces, check_name

    if not name or name == settings.default_space:
        return ""
    check_name(name)
    if not Spaces(settings).exists(name):
        raise ValueError(f"없는 공간입니다: {name}. 먼저 note-server space add {name}")
    return name


def _space(settings, args) -> int:
    from .core.spaces import Spaces

    sp = Spaces(settings)
    sub, *rest = args.rest or ["list"]
    try:
        if sub == "list":
            for name in sp.names():
                p = sp.paths(name)
                print(f"{name}\t{p.vault}" + ("\t(기본)" if name == sp.default else ""))
        elif sub == "add" and len(rest) == 1:
            from .gateway.accounts import Accounts
            from .gateway.audit import CONSOLE, AdminLog
            from .gateway.quota import Quotas

            p, acc = sp.create(rest[0]), Accounts(settings.auth_db)
            Quotas(acc, sp).fresh(p.name)
            AdminLog(acc).add(CONSOLE, "space", "{} 공간을 만듦", p.name)
            print(f"만듦: {p.name} ({p.vault}). 계정은 note-server user add 이름 등급 --space {p.name}")
        else:
            print("사용법: note-server space list | add 이름", file=sys.stderr)
            return 2
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


def _remind(settings, args) -> int:
    from .core.spaces import Spaces
    from .reminder import config_from_env, loop_spaces, open_store, run_once, send_test, space_config

    cfg = config_from_env()
    sub = args.rest[0] if args.rest else ""
    sp = Spaces(settings)
    if args.every > 0 and sub != "test":
        from .watch import Watch, start_watch

        watch = Watch(settings)
        start_watch(watch, open_store(cfg))
        loop_spaces(sp, cfg, args.every, lambda: watch.beat("reminder", args.every))
        return 0
    # 한 번 실행·시험은 공간 하나: remind test|once [공간]
    space = args.rest[1] if len(args.rest) > 1 else sp.default
    store = open_store(cfg)
    if sub == "test":
        subs = store.subs(space)
        if not subs:
            print(f"'{space}' 공간에 알림을 받을 기기가 없습니다. 웹 화면 '알림'에서 '이 기기에서 알림 받기'를 누르세요.",
                  file=sys.stderr)
            return 2
        r = send_test(store, space)
        print(f"기기 {len(subs)}대: 성공 {r.ok}, 실패 {r.failed}, 끝난 구독 {r.gone}")
        return 0 if r.ok else 1
    print(run_once(sp.vault(space, git=False, readonly=True), space_config(cfg, space, sp.default), store, space))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
