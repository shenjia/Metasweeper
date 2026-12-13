"""
SaoleiWang 插件纯函数与 HTTP 客户端单元测试（不依赖 PySide6 / plugin_sdk）

client.py 保持纯 stdlib 实现，这里按文件路径直接加载，脱离插件包的
导入链，保证在任何环境都可运行。HTTP 契约测试用本地 mock 服务器
（http.server）覆盖设备授权流（start/poll）与上传三条链路。
"""
from __future__ import annotations

import http.server
import importlib.util
import json
import sys
import threading
import time
from pathlib import Path

_CLIENT_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "plugins" / "SaoleiWang" / "client.py"
)


def _load_client():
    spec = importlib.util.spec_from_file_location(
        "saoleiwang_client_standalone", _CLIENT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module  # dataclass 装饰器需要可寻址的模块
    spec.loader.exec_module(module)
    return module


client = _load_client()


# ----------------------------------------------------------------------
# token_expired（本地过期时间戳判定）
# ----------------------------------------------------------------------

class TestTokenExpired:
    def test_future_is_valid(self):
        assert client.token_expired(time.time() + 3600) is False

    def test_expired(self):
        assert client.token_expired(time.time() - 10) is True

    def test_within_margin(self):
        # 300 秒余量：还剩 10 秒视为已过期
        assert client.token_expired(time.time() + 10) is True

    def test_missing_or_zero(self):
        assert client.token_expired(0) is True
        assert client.token_expired(None) is True  # type: ignore[arg-type]


# ---------------------------------------------------------------------
# 请求头（合作方 key）
# ---------------------------------------------------------------------

class TestRequestHeaders:
    def test_site_url_strips_trailing_slash(self):
        c = client.SaoleiWangClient(site_url="https://saolei.wang/")
        assert c.site_url == "https://saolei.wang"

    def test_api_key_header_present(self):
        # A 形态：公开端点要求 X-Api-Key（合作方 key）
        c = client.SaoleiWangClient(api_key="sk-testkey123")
        headers = c._common_headers()
        assert headers["X-Api-Key"] == "sk-testkey123"
        assert headers["Accept"] == "application/json"
        assert c.has_api_key is True

    def test_no_api_key_header(self):
        # 未配置 key：不带头（服务端将 401；插件侧连接前有预检拦截）
        c = client.SaoleiWangClient()
        headers = c._common_headers()
        assert "X-Api-Key" not in headers
        assert c.has_api_key is False

    def test_api_key_stripped(self):
        c = client.SaoleiWangClient(api_key="  sk-testkey123 \n")
        assert c._api_key == "sk-testkey123"


# ---------------------------------------------------------------------
# load_api_key / api_key_valid（key 读取与格式预检）
# ---------------------------------------------------------------------

class TestLoadApiKey:
    def test_env_var_first(self):
        # 注：沙箱环境 pytest fixture（monkeypatch/tmp_path）不可用，
        # 手动保存/恢复环境变量 + tempfile.TemporaryDirectory
        import os
        import tempfile
        old = os.environ.get(client.API_KEY_ENV_VAR)
        os.environ[client.API_KEY_ENV_VAR] = "sk-fromenv000000000"
        try:
            with tempfile.TemporaryDirectory() as td:
                assert client.load_api_key(Path(td)) == "sk-fromenv000000000"
        finally:
            if old is None:
                os.environ.pop(client.API_KEY_ENV_VAR, None)
            else:
                os.environ[client.API_KEY_ENV_VAR] = old

    def test_data_dir_file(self):
        import os
        import tempfile
        old = os.environ.pop(client.API_KEY_ENV_VAR, None)
        try:
            with tempfile.TemporaryDirectory() as td:
                (Path(td) / "api_key.txt").write_text(
                    "\n  sk-fromfile123456789  \n\n", encoding="utf-8")
                assert client.load_api_key(Path(td)) == "sk-fromfile123456789"
        finally:
            if old is not None:
                os.environ[client.API_KEY_ENV_VAR] = old

    def test_not_found_returns_empty(self):
        import os
        import tempfile
        old = os.environ.pop(client.API_KEY_ENV_VAR, None)
        try:
            with tempfile.TemporaryDirectory() as td:
                assert client.load_api_key(Path(td)) == ""
        finally:
            if old is not None:
                os.environ[client.API_KEY_ENV_VAR] = old

    def test_format_check(self):
        assert client.api_key_valid("sk-abc123_ABC-xyz") is True
        assert client.api_key_valid("sk-") is False  # 空后缀无效
        assert client.api_key_valid("") is False
        assert client.api_key_valid("sk-abc def") is False  # 空格非法
        assert client.api_key_valid("sk-abc!@#") is False  # 特殊字符非法
        assert client.api_key_valid("pk-abc123") is False  # 前缀不对


# ---------------------------------------------------------------------
# multipart 构造
# ---------------------------------------------------------------------

class TestBuildMultipart:
    def test_structure(self):
        data = b"\x00\x01evf-bytes\xff"
        body, boundary = client.build_multipart("demo.evf", data)
        head = body[: body.index(b"\r\n\r\n")].decode("utf-8")
        assert head.startswith(f"--{boundary}")
        assert 'name="file"' in head
        assert 'filename="demo.evf"' in head
        assert body.endswith(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        # 文件字节原样保留
        assert data in body
        # boundary 不得与文件内容冲突（十六进制随机后缀保证）
        assert boundary.encode("ascii") not in data

    def test_boundary_unique_per_call(self):
        _, b1 = client.build_multipart("a.evf", b"x")
        _, b2 = client.build_multipart("a.evf", b"x")
        assert b1 != b2


# ---------------------------------------------------------------------
# HTTP 契约：设备授权流 + 上传（本地 mock 服务器）
# ---------------------------------------------------------------------

class _MockServer:
    """轻量 mock：按 (method, path) 返回 (status, json, cookies)。"""

    def __init__(self, routes: dict, capture: dict | None = None) -> None:
        self.routes = routes
        self.capture = capture if capture is not None else {}

        class Handler(http.server.BaseHTTPRequestHandler):
            srv = self

            def log_message(self, *a):
                pass

            def _respond(self, status: int, obj: dict):
                body = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _route_key(self, method: str):
                # GET poll 带 ?code=… query——路由按去 query 的路径匹配
                return (method, self.path.split("?")[0])

            def do_POST(self):
                srv: _MockServer = self.srv
                n = int(self.headers.get("Content-Length", 0))
                data = self.rfile.read(n)
                if srv.capture is not None:
                    srv.capture.setdefault("posts", []).append(
                        (self.path, data, dict(self.headers)))
                route = srv.routes.get(self._route_key("POST"))
                if route is None:
                    self._respond(404, {"error": "not found"})
                else:
                    status, obj, handler = route
                    if handler:
                        obj = handler(data, self.headers)
                    self._respond(status, obj)

            def do_GET(self):
                srv: _MockServer = self.srv
                route = srv.routes.get(self._route_key("GET"))
                if route is None:
                    self._respond(404, {"error": "not found"})
                else:
                    status, obj, handler = route
                    if handler:
                        obj = handler(None, self.headers)
                    self._respond(status, obj)

        self._httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


TOKEN = "ut-mocktoken0123456789"


class TestConnectFlow:
    def test_start_and_poll_authorized(self):
        captured = {}
        srv = _MockServer(
            routes={
                ("POST", "/api/public/v1/connect/start"): (
                    200,
                    {
                        "code": "cs-abc",
                        "authorize_url": "/connect?app=meta&code=cs-abc",
                        "expires_in": 600,
                        "interval": 5,
                    },
                    None,
                ),
                ("GET", "/api/public/v1/connect/poll"): (
                    200,
                    {
                        "status": "authorized",
                        "token": TOKEN,
                        "token_type": "Bearer",
                        "expires_in": 7776000,
                        "uid": 7,
                        "username": "tester",
                    },
                    None,
                ),
            },
            capture=captured,
        )
        try:
            c = client.SaoleiWangClient(
                site_url=srv.url(), timeout_sec=5,
                api_key="sk-testkey123")
            start = c.connect_start()
            assert start.ok
            assert start.code == "cs-abc"
            assert start.authorize_url.startswith("/connect?app=meta")
            assert start.expires_in == 600 and start.interval == 5

            poll = c.connect_poll(start.code)
            assert poll.status == "authorized"
            assert poll.token == TOKEN
            assert poll.uid == 7
            assert poll.username == "tester"
            assert poll.expires_in == 7776000

            # 请求头契约：start/poll 都带 X-Api-Key；start body 带 app=meta
            path, body, headers = captured["posts"][0]
            assert path == "/api/public/v1/connect/start"
            assert headers.get("X-Api-Key") == "sk-testkey123"
            assert json.loads(body) == {"app": "meta"}
        finally:
            srv.close()

    def test_poll_pending_then_denied(self):
        state = {"n": 0}

        def poll_handler(_data, _headers):
            state["n"] += 1
            return {"status": "pending"} if state["n"] < 2 else {"status": "denied"}

        srv = _MockServer(
            routes={
                ("GET", "/api/public/v1/connect/poll"): (
                    200, None, poll_handler),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            assert c.connect_poll("cs-x").status == "pending"
            assert c.connect_poll("cs-x").status == "denied"
        finally:
            srv.close()

    def test_poll_error_statuses_in_body(self):
        # 400 系：状态词在响应体里，客户端应解析而非只报 HTTP 码
        for status_word in ("expired", "invalid", "consumed"):
            srv = _MockServer(
                routes={
                    ("GET", "/api/public/v1/connect/poll"): (
                        400, {"status": status_word}, None),
                }
            )
            try:
                c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
                r = c.connect_poll("cs-bad")
                assert r.status == status_word, (status_word, r.status)
            finally:
                srv.close()

    def test_start_rejects_bad_response(self):
        srv = _MockServer(
            routes={
                ("POST", "/api/public/v1/connect/start"): (
                    200, {"foo": "bar"}, None),  # 缺 code
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.connect_start()
            assert not r.ok
        finally:
            srv.close()

    def test_start_401_error_message(self):
        srv = _MockServer(
            routes={
                ("POST", "/api/public/v1/connect/start"): (
                    401, {"error": "unauthorized"}, None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.connect_start()
            assert not r.ok and "unauthorized" in r.message
        finally:
            srv.close()

    def test_poll_empty_code(self):
        c = client.SaoleiWangClient()
        assert c.connect_poll("").ok is False


class TestUploadFlow:
    def test_upload_contract(self):
        captured = {}
        evf = b"\x00EVF4fake-bytes\xff" * 64

        def upload_handler(data, headers):
            captured["headers"] = dict(headers)
            captured["body"] = data
            return {
                "ok": True, "videoId": 12345, "firstBv": 1, "pbBv": 1,
                "remaining": 99,
            }

        srv = _MockServer(
            routes={
                ("POST", "/api/public/v1/upload"): (
                    200, None, upload_handler),
            },
            capture=captured,
        )
        try:
            c = client.SaoleiWangClient(
                site_url=srv.url(), timeout_sec=5,
                api_key="sk-testkey123")
            r = c.upload_video(TOKEN, evf)
            assert r.ok and r.payload.get("firstBv") == 1
            # videoId 透传（2026-12-13）：客户端按 /video/<id> 直开录像页
            assert r.payload.get("videoId") == 12345

            headers = captured["headers"]
            assert headers.get("Authorization") == f"Bearer {TOKEN}"
            # key 闸契约：上传带 X-Api-Key（与 Bearer token 双闸）
            assert headers.get("X-Api-Key") == "sk-testkey123"
            assert headers["Content-Type"].startswith(
                "multipart/form-data; boundary=")
            # evf 字节逐字节保留
            assert evf in captured["body"]
        finally:
            srv.close()

    def test_upload_401(self):
        srv = _MockServer(
            routes={
                ("POST", "/api/public/v1/upload"): (
                    401, {"error": "unauthorized",
                          "message": "缺少、无效或已过期的 Bearer token"}, None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.upload_video("bad-token", b"xxx")
            assert not r.ok and r.status == 401
            # _read_json_error 优先 error 字段（英文码），message 为兜底说明
            assert "unauthorized" in r.message
        finally:
            srv.close()

    def test_upload_empty_input(self):
        c = client.SaoleiWangClient()
        assert not c.upload_video(TOKEN, b"").ok
        assert not c.upload_video("", b"data").ok


class TestRecordCheckFlow:
    """纪录预检契约（2026-12-13）：POST /api/public/v1/record_check。

    上传前先问雷网「这局算不算纪录」，判定以服务端为准（本地纪录已
    退役）。JSON 请求 {level, bv, timeMs}、不传文件、Bearer + X-Api-Key
    双闸；响应 {ok, noRecord, firstBv, pbBv, pbPrev, prevBest}。
    """

    def test_record_check_contract(self):
        captured = {}

        def check_handler(data, headers):
            captured["headers"] = dict(headers)
            captured["body"] = data
            return {"ok": True, "noRecord": False, "firstBv": 0, "pbBv": 1,
                    "pbPrev": 51230, "prevBest": 51230}

        srv = _MockServer(
            routes={
                ("POST", "/api/public/v1/record_check"): (
                    200, None, check_handler),
            },
            capture=captured,
        )
        try:
            c = client.SaoleiWangClient(
                site_url=srv.url(), timeout_sec=5,
                api_key="sk-testkey123")
            r = c.record_check(TOKEN, "exp", 38, 47123)
            assert r.ok
            assert r.pb_bv and not r.first_bv and not r.no_record
            assert r.pb_prev_ms == 51230 and r.prev_best_ms == 51230

            headers = captured["headers"]
            assert headers.get("Authorization") == f"Bearer {TOKEN}"
            # key 闸契约：预检复用 upload scope，同样带 X-Api-Key 双闸
            assert headers.get("X-Api-Key") == "sk-testkey123"
            assert headers.get("Content-Type") == "application/json"
            # JSON 请求体逐字段核对（不传文件）
            body = json.loads(captured["body"].decode("utf-8"))
            assert body == {"level": "exp", "bv": 38, "timeMs": 47123}
        finally:
            srv.close()

    def test_record_check_first_bv_and_no_record(self):
        srv = _MockServer(
            routes={
                ("POST", "/api/public/v1/record_check"): (
                    200, {"ok": True, "noRecord": True, "firstBv": 0,
                          "pbBv": 0, "pbPrev": 0, "prevBest": 0}, None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.record_check(TOKEN, "beg", 1, 900)
            assert r.ok and r.no_record and not r.first_bv and not r.pb_bv
            assert r.prev_best_ms == 0
        finally:
            srv.close()

    def test_record_check_bool_variant_fields(self):
        """字段归一：服务端以 true/false 布尔下发时同样识别。"""
        srv = _MockServer(
            routes={
                ("POST", "/api/public/v1/record_check"): (
                    200, {"ok": True, "noRecord": False, "firstBv": True,
                          "pbBv": False, "pbPrev": 0, "prevBest": 0}, None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.record_check(TOKEN, "int", 40, 60000)
            assert r.ok and r.first_bv and not r.pb_bv
        finally:
            srv.close()

    def test_record_check_dirty_ms_fields(self):
        """脏数据归一：非正数毫秒字段一律归 0（弹窗不展示假原纪录）。"""
        srv = _MockServer(
            routes={
                ("POST", "/api/public/v1/record_check"): (
                    200, {"ok": True, "noRecord": False, "firstBv": 0,
                          "pbBv": 1, "pbPrev": -5, "prevBest": "x"}, None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.record_check(TOKEN, "exp", 100, 50000)
            assert r.ok and r.pb_bv
            assert r.pb_prev_ms == 0 and r.prev_best_ms == 0
        finally:
            srv.close()

    def test_record_check_401_and_network(self):
        srv = _MockServer(
            routes={
                ("POST", "/api/public/v1/record_check"): (
                    401, {"error": "unauthorized"}, None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.record_check("bad-token", "exp", 100, 50000)
            assert not r.ok and r.status == 401
        finally:
            srv.close()
        # 空参数本地拦截（不发请求）：空 token 返回 401；bv/timeMs 非正整数拒绝
        c = client.SaoleiWangClient()
        assert not c.record_check("", "exp", 100, 50000).ok
        assert c.record_check("", "exp", 100, 50000).status == 401
        assert not c.record_check(TOKEN, "exp", 0, 50000).ok
        assert not c.record_check(TOKEN, "exp", 100, -1).ok


class TestLiveWatchFlow:
    """旁观契约（2026-12-13）：/api/watch/upload 与 /api/watch/list。

    与 v1 上传的差异：octet-stream 裸字节 body（非 multipart）、
    无 X-Api-Key（站内 Bearer 链路）、gameId 走 query 参数。
    """

    EVF = b"\x00EVF4live-fake\xfe" * 32

    def test_upload_live_contract(self):
        captured = {}

        def live_handler(data, headers):
            captured["headers"] = dict(headers)
            captured["body"] = data
            return {"ok": True, "won": True, "level": "exp",
                    "sealed": False, "duplicate": False, "points": 10}

        srv = _MockServer(
            routes={
                ("POST", "/api/watch/upload"): (200, None, live_handler),
            },
            capture=captured,
        )
        try:
            c = client.SaoleiWangClient(
                site_url=srv.url(), timeout_sec=5,
                api_key="sk-testkey123")
            r = c.upload_live(TOKEN, "1734012345678901", self.EVF)
            assert r.ok
            assert r.payload.get("won") is True
            assert r.payload.get("points") == 10

            # 契约：octet-stream 裸字节 + Bearer；站内通道不带 X-Api-Key
            path, body, headers = captured["posts"][0]
            assert path == "/api/watch/upload?gameId=1734012345678901"
            assert headers.get("Authorization") == f"Bearer {TOKEN}"
            assert headers.get("X-Api-Key") is None
            assert headers.get("Content-Type") == "application/octet-stream"
            # EVF 字节逐字节原样
            assert body == self.EVF
        finally:
            srv.close()

    def test_upload_live_game_id_quoted(self):
        captured = {}
        srv = _MockServer(
            routes={
                ("POST", "/api/watch/upload"): (
                    200, {"ok": True, "won": False, "level": "beg",
                          "points": 0}, None),
            },
            capture=captured,
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            # 空格等非安全字符须 URL 编码（服务端 searchParams 解码）
            assert c.upload_live(TOKEN, "a b/c", b"x").ok
            assert captured["posts"][0][0] == \
                "/api/watch/upload?gameId=a%20b%2Fc"
        finally:
            srv.close()

    def test_upload_live_error_passthrough(self):
        # 400：EVF 解析失败等服务端校验错误，message 透传
        srv = _MockServer(
            routes={
                ("POST", "/api/watch/upload"): (
                    400, {"error": "EVF 解析失败或格式不支持"}, None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.upload_live(TOKEN, "g1", b"bad")
            assert not r.ok and r.status == 400
            assert "EVF" in r.message
        finally:
            srv.close()

    def test_fetch_watchers_contract(self):
        # 2026-12-13 契约扩展：colors 平行数组（军衔标准色，与行序严格对齐）
        srv = _MockServer(
            routes={
                ("GET", "/api/watch/list"): (
                    200,
                    {"ok": True, "count": 2,
                     "watchers": ["张三(中将)", "李四(少尉)"],
                     "minutes": [5, 1],
                     "colors": ["#f79646", "#9bbb59"]},
                    None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.fetch_watchers(TOKEN)
            assert r.ok and r.count == 2
            assert r.watchers == ["张三(中将)", "李四(少尉)"]
            assert r.minutes == [5, 1]
            assert r.colors == ["#f79646", "#9bbb59"]
        finally:
            srv.close()

    def test_fetch_watchers_colors_missing(self):
        # 旧服务器无 colors 字段 → 归一为空串列表（长度与 watchers 对齐，
        # 浮层回落默认军衔色）
        srv = _MockServer(
            routes={
                ("GET", "/api/watch/list"): (
                    200,
                    {"ok": True, "count": 2,
                     "watchers": ["张三(中将)", "李四(少尉)"],
                     "minutes": [5, 1]},
                    None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.fetch_watchers(TOKEN)
            assert r.ok and r.count == 2
            assert r.colors == ["", ""]
        finally:
            srv.close()

    def test_fetch_watchers_colors_dirty(self):
        # colors 脏数据归一：非 list → 全空串；非 str 项 → 空串；短列表 →
        # 补齐对齐（绝不截断 watchers 名单）
        srv = _MockServer(
            routes={
                ("GET", "/api/watch/list"): (
                    200,
                    {"ok": True, "count": 3,
                     "watchers": ["张三(中将)", "李四(少尉)", "王五(列兵)"],
                     "minutes": [5, 1, 2],
                     "colors": ["#f79646", 123]},
                    None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.fetch_watchers(TOKEN)
            assert r.ok and r.count == 3
            assert r.watchers == ["张三(中将)", "李四(少尉)", "王五(列兵)"]
            assert r.colors == ["#f79646", "", ""]
        finally:
            srv.close()

    def test_fetch_watchers_401(self):
        srv = _MockServer(
            routes={
                ("GET", "/api/watch/list"): (
                    401, {"error": "请先登录"}, None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.fetch_watchers("bad-token")
            assert not r.ok and r.status == 401
        finally:
            srv.close()

    def test_fetch_watchers_bad_shape(self):
        # watchers/minutes 缺失或非 list → bad_response（防脏数据崩 UI）
        srv = _MockServer(
            routes={
                ("GET", "/api/watch/list"): (
                    200, {"ok": True, "count": 1}, None),
            }
        )
        try:
            c = client.SaoleiWangClient(site_url=srv.url(), timeout_sec=5)
            r = c.fetch_watchers(TOKEN)
            assert not r.ok and r.message == client.ERR_BAD_RESPONSE
        finally:
            srv.close()

    def test_live_empty_input(self):
        c = client.SaoleiWangClient()
        assert not c.upload_live(TOKEN, "g", b"").ok
        assert c.upload_live("", "g", b"x").status == 401
        assert c.fetch_watchers("").status == 401


# ----------------------------------------------------------------------
# split_name_title（/api/watchers 名单行「中文名(军衔)」拆列）
# ----------------------------------------------------------------------

class TestSplitNameTitle:
    def test_normal(self):
        assert client.split_name_title("张三(中将)") == ("张三", "中将")

    def test_name_contains_parens(self):
        # 名字本身含半角括号：取最后一个左括号分界，军衔侧不被污染
        assert client.split_name_title("小雷(菜鸟)粉丝(少尉)") == \
            ("小雷(菜鸟)粉丝", "少尉")

    def test_no_parens(self):
        assert client.split_name_title("张三") == ("张三", "")

    def test_unclosed(self):
        assert client.split_name_title("张三(中将") == ("张三(中将", "")

    def test_leading_paren_only(self):
        # 左括号在行首（idx=0）→ 名字为空，按原文回落
        assert client.split_name_title("(中将)") == ("(中将)", "")

    def test_strip_internal_whitespace(self):
        # 名字与括号间有空格：两侧 strip 后归位
        assert client.split_name_title("张三 (中将)") == ("张三", "中将")

    def test_empty_title(self):
        # 军衔为空串：名字保留、军衔空（气泡不画军衔列）
        assert client.split_name_title("张三()") == ("张三", "")

    def test_empty_string(self):
        assert client.split_name_title("") == ("", "")
