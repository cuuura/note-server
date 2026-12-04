"""실행: `note-server serve` (HTTP), `note-server stdio` (로컬 에이전트), `note-server reindex`."""

from __future__ import annotations

import argparse
import sys

from .config import from_env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="note-server")
    parser.add_argument("command", choices=["serve", "stdio", "reindex", "lint"])
    parser.add_argument("--every", type=float, default=0, help="lint: 초 단위 반복 간격 (0이면 한 번)")
    args = parser.parse_args(argv)
    settings = from_env()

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
                      mask_allow=settings.mask_allow)
        while True:
            r = run(vault, opts)
            print(json.dumps({"normalized": len(r.normalized), "autolink_candidates": len(r.linked),
                              "report_written": r.report_written}, ensure_ascii=False), flush=True)
            if args.every <= 0:
                return 0
            time.sleep(args.every)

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


if __name__ == "__main__":
    raise SystemExit(main())
