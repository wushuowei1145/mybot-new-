"""
Web 控制台鉴权

- 管理令牌来自环境变量 MYBOT_ADMIN_TOKEN（可写在 config/.env）。
  未配置时首次启动自动生成一个随机令牌并追加写入 config/.env，之后保持不变。
- 浏览器登录：访问 /login 输入令牌，或直接打开 http://<地址>:8000/?token=<令牌>，
  成功后写入 HttpOnly + SameSite=Strict 的 Cookie，之后页面里的请求自动带上。
- 脚本 / 内部调用：请求头 X-MyBot-Token: <令牌>。
- WebSocket：同源浏览器带 Cookie；脚本可用 ?token=<令牌>。
  来自本机且没有 Origin 头（即非浏览器）的 /ws/minecraft 连接视为本地桥接程序，免令牌。
- 免鉴权的只有纯展示用的资源（VRM 预览页、动捕数据流、静态文件、皮套状态），
  其余 /api/*、控制台页面、/ws/* 全部需要令牌。
"""
import hashlib
import hmac
import os
import secrets
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode

TOKEN_ENV = "MYBOT_ADMIN_TOKEN"
TOKEN_HEADER = "x-mybot-token"
COOKIE_NAME = "mybot_session"
COOKIE_MAX_AGE = 30 * 24 * 3600

ENV_PATH = Path(__file__).resolve().parent.parent / "config" / ".env"

# 不需要登录即可访问的路径（只读展示类）
PUBLIC_EXACT = {"/login", "/logout", "/vrm", "/vrm-viewer", "/favicon.ico"}
PUBLIC_PREFIX = ("/static/",)
PUBLIC_GET_EXACT = {"/api/avatar/state"}
PUBLIC_WS = {"/ws/vmc"}
# 本机非浏览器程序（Node 桥接、内置 MC 适配器）可免令牌连接的 WS
LOCAL_TRUSTED_WS = {"/ws/minecraft"}
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

_token_cache = None


def _append_token_to_env(token: str) -> bool:
    try:
        ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
        prefix = ""
        if ENV_PATH.exists():
            content = ENV_PATH.read_text(encoding="utf-8")
            if content and not content.endswith("\n"):
                prefix = "\n"
        with open(ENV_PATH, "a", encoding="utf-8") as f:
            f.write(f"{prefix}# Web 控制台管理令牌（自动生成，可自行修改）\n{TOKEN_ENV}={token}\n")
        try:
            os.chmod(ENV_PATH, 0o600)
        except OSError:
            pass
        return True
    except OSError as e:
        print(f"⚠️ 无法把管理令牌写入 {ENV_PATH}: {e}（本次运行使用临时令牌）")
        return False


def get_admin_token() -> str:
    """返回管理令牌；未配置时生成并持久化。"""
    global _token_cache
    if _token_cache:
        return _token_cache
    token = os.environ.get(TOKEN_ENV, "").strip()
    if len(token) < 12:
        if token:
            print(f"⚠️ {TOKEN_ENV} 太短（少于 12 位），已改用自动生成的令牌")
        token = secrets.token_urlsafe(24)
        _append_token_to_env(token)
        os.environ[TOKEN_ENV] = token
    _token_cache = token
    return token


def _session_value(token: str) -> str:
    # Cookie 里存派生值而不是令牌本身
    return hmac.new(token.encode(), b"mybot-web-session-v1", hashlib.sha256).hexdigest()


def _check_token(candidate: str) -> bool:
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode(), get_admin_token().encode())


def _check_session(candidate: str) -> bool:
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode(), _session_value(get_admin_token()).encode())


def session_cookie_header(clear: bool = False) -> str:
    if clear:
        return f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
    return (f"{COOKIE_NAME}={_session_value(get_admin_token())}; Path=/; "
            f"Max-Age={COOKIE_MAX_AGE}; HttpOnly; SameSite=Strict")


def verify_login_token(token: str) -> bool:
    return _check_token((token or "").strip())


def _headers(scope) -> dict:
    out = {}
    for k, v in scope.get("headers", []):
        out[k.decode("latin-1").lower()] = v.decode("latin-1")
    return out


def _cookie(headers: dict, name: str) -> str:
    raw = headers.get("cookie", "")
    if not raw:
        return ""
    try:
        c = SimpleCookie()
        c.load(raw)
        return c[name].value if name in c else ""
    except Exception:
        return ""


def _origin_matches_host(headers: dict) -> bool:
    origin = headers.get("origin")
    if not origin:
        return True
    host = headers.get("host", "")
    return origin.split("://", 1)[-1].rstrip("/") == host


def _is_loopback(scope) -> bool:
    client = scope.get("client")
    return bool(client) and client[0] in LOOPBACK_HOSTS


def _is_public(scope_type: str, method: str, path: str) -> bool:
    if path in PUBLIC_EXACT or path.startswith(PUBLIC_PREFIX):
        return True
    if scope_type == "http" and method in ("GET", "HEAD") and path in PUBLIC_GET_EXACT:
        return True
    if scope_type == "websocket" and path in PUBLIC_WS:
        return True
    return False


class AuthMiddleware:
    """纯 ASGI 中间件，同时覆盖 HTTP 与 WebSocket。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        path = scope.get("path", "")
        method = scope.get("method", "GET")
        headers = _headers(scope)

        # WebSocket 一律拒绝跨站来源（防止恶意网页连本机 WS）
        if scope_type == "websocket" and not _origin_matches_host(headers):
            return await self._reject_ws(send)

        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        query_token = (query.get("token") or [""])[0]

        if _is_public(scope_type, method, path) and not (
                query_token and scope_type == "http" and method == "GET"):
            return await self.app(scope, receive, send)

        authed = (
            _check_session(_cookie(headers, COOKIE_NAME))
            or _check_token(headers.get(TOKEN_HEADER, ""))
        )

        if not authed and query_token and _check_token(query_token):
            if scope_type == "http" and method == "GET":
                # 用 ?token= 登录：写 Cookie 后重定向到去掉 token 的地址，避免令牌留在地址栏
                rest = {k: v for k, v in query.items() if k != "token"}
                location = quote(path) + (("?" + urlencode(rest, doseq=True)) if rest else "")
                return await self._send_simple(send, 303, b"", [
                    (b"location", location.encode("latin-1")),
                    (b"set-cookie", session_cookie_header().encode("latin-1")),
                    (b"cache-control", b"no-store"),
                ])
            authed = True

        if not authed and _is_public(scope_type, method, path):
            # 公开页面带了错误的 token：忽略它，照常放行
            return await self.app(scope, receive, send)

        if not authed and scope_type == "websocket" and path in LOCAL_TRUSTED_WS:
            if _is_loopback(scope) and "origin" not in headers:
                authed = True

        if authed:
            return await self.app(scope, receive, send)

        if scope_type == "websocket":
            return await self._reject_ws(send)

        accept = headers.get("accept", "")
        if method == "GET" and not path.startswith("/api/") and "text/html" in accept:
            return await self._send_simple(send, 303, b"", [(b"location", b"/login")])
        body = '{"error": "unauthorized", "detail": "需要登录：请访问 /login 或在请求头带 X-MyBot-Token"}'.encode("utf-8")
        return await self._send_simple(send, 401, body, [(b"content-type", b"application/json; charset=utf-8")])

    @staticmethod
    async def _reject_ws(send):
        # 在 accept 之前发送 close，服务器会以 HTTP 403 拒绝握手
        await send({"type": "websocket.close", "code": 1008})

    @staticmethod
    async def _send_simple(send, status: int, body: bytes, extra_headers: list):
        hdrs = [(b"content-length", str(len(body)).encode())] + extra_headers
        await send({"type": "http.response.start", "status": status, "headers": hdrs})
        await send({"type": "http.response.body", "body": body})


LOGIN_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>MyBot 登录</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="/static/ui/dashboard.css"></head>
<body class="login-shell"><div class="ambient" aria-hidden="true"></div><form class="login-panel" method="post" action="/login">
<div class="brand"><span class="brand-mark">M<span>+</span></span><span>MYBOT<small>FIELD CONTROL SYSTEM</small></span></div>
<span class="eyebrow">ACCESS TERMINAL / 本地管理入口</span>
<h1>连接控制终端</h1>
<p>输入启动日志中的管理令牌，或使用 config/.env 中的 MYBOT_ADMIN_TOKEN。</p>
<div aria-live="polite">
__ERROR__
</div>
<label for="loginToken">管理令牌</label>
<input id="loginToken" type="password" name="token" autocomplete="current-password" placeholder="输入你的管理令牌" autofocus required>
<button class="btn" type="submit">进入控制台</button>
<div class="login-foot">MYBOT / LOCAL CONTROL INTERFACE</div>
</form></body></html>"""

