"""버튼으로만 보내는 주소(POST 전용)를 브라우저가 그냥 열었을 때.

휴대폰은 앱을 정리했다가 다시 띄우면서 마지막 주소를 GET으로 연다. 로그인 실패 화면(/collect/login)이나
공유 주소(/collect/share)에서 그러면 'Method Not Allowed'만 보이므로, 그 기능의 첫 화면으로 돌려보낸다.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

# 앞의 것부터 맞춰 본다. 돌려보내는 곳은 모두 GET으로 열리는 화면이다
_HOME = ("/collect/secret", "/collect/import", "/collect", "/review", "/notes/settings", "/notes", "/admin")


async def back_to_page(request: Request, exc: Exception) -> Response:
    path = request.url.path
    if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
        for home in _HOME:
            if path.startswith(home + "/"):
                return RedirectResponse(home, status_code=303)
    return PlainTextResponse("Method Not Allowed", status_code=405, headers=getattr(exc, "headers", None))
