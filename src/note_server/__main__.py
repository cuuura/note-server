"""실행: `note-server serve` (HTTP), `note-server stdio` (로컬 에이전트), `note-server reindex`."""

from __future__ import annotations

import argparse
import sys

from .config import from_env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="note-server")
    parser.add_argument("command", choices=["serve", "stdio", "reindex"])
    args = parser.parse_args(argv)
    settings = from_env()

    if args.command == "reindex":
        from .core.index import Index

        n = Index(settings.vault.resolve(), settings.index_path).sync()
        print(f"색인 갱신: {n}개 파일")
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
    uvicorn.run(app, host=settings.host, port=settings.port, proxy_headers=True, forwarded_allow_ips="*")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
