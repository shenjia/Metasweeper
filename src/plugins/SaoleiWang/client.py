"""
扫雷网（saolei.wang）HTTP 客户端（stdlib urllib，无第三方依赖）

走雷网公开 API v1（2026-11-12 上线，专为合作方客户端设计）：
- 合作方鉴权：X-Api-Key 头（雷网管理后台创建，api_key 表落库管理；
  只存 sha256，明文仅创建时回显一次）。key 不进仓库——运行时从
  环境变量 / 插件包目录 / 数据目录的 api_key.txt 读取（见 load_api_key）。
- 用户鉴权：Authorization: Bearer <token>（设备授权流签发，90 天有效，
  服务端落库 sha256，客户端按 expiresIn 记本地过期时间）。

设备授权流（device flow，用户无需复制粘贴 token）：
  ① connect_start()：POST /api/public/v1/connect/start
     → {code, authorize_url, expires_in, interval}
  ② 打开系统浏览器访问 authorize_url（用户在雷网页面点「允许」，
     密码只在雷网自己的页面输入，插件不经手）
  ③ connect_poll(code)：每 interval 秒轮询
     GET /api/public/v1/connect/poll?code=…
     → {status: pending} …
     → {status: authorized, token, expires_in, uid, username}（仅出现一次）

上传：POST /api/public/v1/upload（multipart，Bearer token）
     → {ok, firstBv, pbBv, pbPrev, noRecord, remaining, celebrate}
     firstBv=本玩家首次完成本BV（新收集）；pbBv=破本BV个人最好成绩。
     站点侧校验：≤500KB、md5 去重、标准模式、初/中/高级、胜局等。

纪录预检（2026-12-13）：POST /api/public/v1/record_check（JSON，Bearer token）
     → {ok, noRecord, firstBv, pbBv, pbPrev, prevBest}
     上传前先问雷网「这局算不算纪录」——判定以雷网库为准，本地不再维护
     纪录库（换电脑/网页上传会漂移）。请求 {level, bv, timeMs}，不传文件。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 站点常量（config.py 复用；本模块保持纯 stdlib 以便独立测试）
DEFAULT_SITE_URL = "https://saolei.wang"
REQUEST_TIMEOUT_SEC = 15

# 合作方 key：环境变量名 + 文件名（插件包目录 / 数据目录两处）
API_KEY_ENV_VAR = "SAOLEIWANG_API_KEY"
API_KEY_FILENAME = "api_key.txt"

# 公开 API v1 端点
CONNECT_START_PATH = "/api/public/v1/connect/start"
CONNECT_POLL_PATH = "/api/public/v1/connect/poll"
UPLOAD_PATH = "/api/public/v1/upload"
RECORD_CHECK_PATH = "/api/public/v1/record_check"

# 旁观端点（2026-12-13；站内自用通道，Bearer 用户 token 鉴权，无 X-Api-Key）
WATCH_UPLOAD_PATH = "/api/watch/upload"
WATCH_LIST_PATH = "/api/watch/list"

# 雷网 /connect 注册表里的元扫雷 app key（connect-apps.ts：META_APP.key）
CONNECT_APP_KEY = "meta"

# poll 状态词表（与服务端 connect_session.status 对应）
POLL_PENDING = "pending"
POLL_AUTHORIZED = "authorized"
POLL_DENIED = "denied"
POLL_INVALID = "invalid"
POLL_EXPIRED = "expired"
POLL_CONSUMED = "consumed"

# 演示给测试与调用方看的统一错误码
ERR_NETWORK = "network"
ERR_BAD_RESPONSE = "bad_response"


# key 明文格式校验：sk- + URL 安全字符（雷网 generateApiKey 口径）
_API_KEY_RE = re.compile(r"^sk-[A-Za-z0-9_-]+$")


def load_api_key(data_dir: Path | None = None) -> str:
    """按优先级读取合作方 key：环境变量 > 插件包目录 > 数据目录。

    返回空串 = 三处都没配（调用方应在发起连接前提示用户放置）。
    文件格式：单行 key 文本，允许首尾空白与多余空行。
    """
    env = (os.environ.get(API_KEY_ENV_VAR) or "").strip()
    if env:
        return env
    bases = [Path(__file__).resolve().parent]
    if data_dir is not None:
        bases.append(Path(data_dir))
    for base in bases:
        path = base / API_KEY_FILENAME
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            key = line.strip()
            if key:
                return key
    return ""


def api_key_valid(key: str) -> bool:
    """key 明文格式预检（sk- 前缀）。格式不符直接判无效，省一次网络往返。"""
    return bool(_API_KEY_RE.match(key or ""))


@dataclass
class ConnectStartResult:
    """connect_start 结果：code + 授权页地址 + 轮询参数。"""
    ok: bool
    message: str = ""
    code: str = ""
    authorize_url: str = ""  # 站内相对路径，调用方拼 site_url 打开浏览器
    expires_in: int = 0  # 会话寿命（秒）
    interval: int = 5  # 建议轮询间隔（秒）


@dataclass
class ConnectPollResult:
    """connect_poll 结果。status 为上述 POLL_* 词表。"""
    status: str = ""
    message: str = ""
    token: str = ""
    uid: int = 0
    username: str = ""
    expires_in: int = 0

    @property
    def ok(self) -> bool:
        """请求本身成功（HTTP 层面）。授权是否通过看 status。"""
        return bool(self.status)


@dataclass
class UploadResult:
    ok: bool
    status: int = 0
    message: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class RecordCheckResult:
    """record_check 预检结果：雷网库口径的「本局算不算纪录」判定。

    判定与正式上传链路完全同源（同 SQL：status<>BANNED、不钳下限、
    不跳运气盘），只读不落库。no_record=低于级别 3BV 下限的运气盘；
    first_bv=本玩家首次完成该 BV；pb_bv=破本BV个人最好成绩（同 BV 桶内
    Time/3BV/s/STNB 三维度单调等价，pb 即三维度全破）；prev_best_ms=
    该 BV 现最快成绩（毫秒，无历史为 0，弹窗展示原纪录用）。
    status=401 时 token 失效，调用方应清凭据。
    """
    ok: bool
    status: int = 0
    message: str = ""
    no_record: bool = False
    first_bv: bool = False
    pb_bv: bool = False
    pb_prev_ms: int = 0
    prev_best_ms: int = 0


@dataclass
class WatchersResult:
    """/api/watch/list 轮询结果：旁观人数 + 名单 + 各自已旁观分钟数 + 军衔色。

    watchers[i] 形如「张三(中将)」，minutes[i]/colors[i] 与 watchers[i]
    严格对齐（colors 为雷网 TITLE_COLORS 口径的 #rrggbb 军衔标准色，
    2026-12-13 增；旧服务器无该字段时为空串列表，浮层回落默认军衔色）。
    status=401 时 token 失效，调用方应停止轮询并清凭据。
    """
    ok: bool
    status: int = 0
    message: str = ""
    count: int = 0
    watchers: list[str] = field(default_factory=list)
    minutes: list[int] = field(default_factory=list)
    colors: list[str] = field(default_factory=list)


def split_name_title(combined: str) -> tuple[str, str]:
    """拆雷网 /api/watch/list 名单行「中文名(军衔)」→ (中文名, 军衔)。

    服务端拼接口径：半角括号且总在行尾；名字本身含半角括号时取最后
    一个左括号分界，保证军衔侧不被污染。无括号/括号不闭合/名字为空 →
    (原文, "")。纯函数便于独立测试；浮层气泡按「姓名 + 军衔」分列渲染。
    """
    if combined.endswith(")"):
        idx = combined.rfind("(")
        if idx > 0:
            name = combined[:idx].strip()
            title = combined[idx + 1:-1].strip()
            if name:
                return name, title
    return combined, ""


def token_expired(expires_at: float, margin_sec: int = 300) -> bool:
    """token 已过期或即将过期（留 margin 秒余量）。无过期时间视为过期。"""
    if not expires_at or expires_at <= 0:
        return True
    return expires_at <= time.time() + margin_sec


def build_multipart(filename: str, data: bytes, field_name: str = "file") -> tuple[bytes, str]:
    """构造 multipart/form-data 请求体，返回 (body, boundary)。"""
    boundary = "----SaoleiWang" + uuid.uuid4().hex
    header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; '
        f'filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")
    body = header + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return body, boundary


def _read_json_error(e: urllib.error.HTTPError) -> str:
    """从 HTTPError 响应体里解析 {error} 或 {message}；失败给通用文案。"""
    try:
        raw = e.read()
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict):
            # v1 通道部分错误带 message（英文码 + 中文说明），优先人类可读的
            msg = data.get("error") or data.get("message")
            if msg:
                return str(msg)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        pass
    return f"HTTP {e.code}"


def _read_json_body(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeError, json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


class SaoleiWangClient:
    """扫雷网公开 API v1 客户端：设备授权流换 token + 录像上传。"""

    def __init__(
        self,
        *,
        site_url: str = DEFAULT_SITE_URL,
        timeout_sec: float = REQUEST_TIMEOUT_SEC,
        user_agent: str = "MetaSweeper-SaoleiWang/1.0.0",
        api_key: str = "",
    ) -> None:
        self._site_url = (site_url or "").strip().rstrip("/")
        self._timeout_sec = timeout_sec
        self._user_agent = user_agent
        self._api_key = (api_key or "").strip()

    @property
    def site_url(self) -> str:
        """站点根地址（无尾斜杠），用于拼接 authorize_url 等相对路径。"""
        return self._site_url

    @property
    def has_api_key(self) -> bool:
        """合作方 key 是否已配置（发起连接的前置条件）。"""
        return bool(self._api_key)

    def _common_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": self._user_agent,
        }
        if self._api_key:
            headers["X-Api-Key"] = self._api_key
        return headers

    # ------------------------------------------------------------------
    # 设备授权流
    # ------------------------------------------------------------------
    def connect_start(self) -> ConnectStartResult:
        """发起授权会话。成功后用 authorize_url 打开浏览器，按 interval 轮询。"""
        url = f"{self._site_url}{CONNECT_START_PATH}"
        payload = json.dumps({"app": CONNECT_APP_KEY}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json",
                **self._common_headers(),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            return ConnectStartResult(ok=False, message=_read_json_error(e))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return ConnectStartResult(
                ok=False, message=f"网络错误：{e}")

        data = _read_json_body(raw)
        code = str(data.get("code") or "")
        authorize_url = str(data.get("authorize_url") or "")
        expires_in = data.get("expires_in")
        interval = data.get("interval")
        if not code or not authorize_url or not isinstance(expires_in, int):
            return ConnectStartResult(ok=False, message=ERR_BAD_RESPONSE)
        return ConnectStartResult(
            ok=True,
            code=code,
            authorize_url=authorize_url,
            expires_in=expires_in,
            interval=int(interval) if isinstance(interval, int) else 5,
        )

    def connect_poll(self, code: str) -> ConnectPollResult:
        """轮询授权状态。status 见 POLL_* 词表；authorized 时带 token。"""
        if not code:
            return ConnectPollResult(status="", message="code 为空")
        url = (
            f"{self._site_url}{CONNECT_POLL_PATH}"
            f"?code={urllib.parse.quote(code, safe='')}"
        )
        req = urllib.request.Request(
            url,
            method="GET",
            headers=self._common_headers(),
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            # 400 invalid/expired/consumed 都在响应体里带 status 词
            data = _read_json_body(e.read())
            status = str(data.get("status") or "")
            if status:
                return ConnectPollResult(
                    status=status, message=_read_json_error(e))
            return ConnectPollResult(status="", message=_read_json_error(e))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return ConnectPollResult(status="", message=f"网络错误：{e}")

        data = _read_json_body(raw)
        status = str(data.get("status") or "")
        if not status:
            return ConnectPollResult(status="", message=ERR_BAD_RESPONSE)
        result = ConnectPollResult(status=status)
        if status == POLL_AUTHORIZED:
            result.token = str(data.get("token") or "")
            result.uid = data.get("uid") or 0
            result.username = str(data.get("username") or "")
            result.expires_in = data.get("expires_in") or 0
            if not result.token or not result.uid:
                return ConnectPollResult(
                    status="", message=ERR_BAD_RESPONSE)
        return result

    # ------------------------------------------------------------------
    # 上传
    # ------------------------------------------------------------------
    def upload_video(self, token: str, evf_bytes: bytes) -> UploadResult:
        """上传 evf 录像（Bearer token）。文件名固定 .evf 后缀
        （站点按扩展名选解析器）。响应含雷网侧 firstBv/pbBv 判定。"""
        if not evf_bytes:
            return UploadResult(ok=False, message="录像数据为空")
        if not token:
            return UploadResult(
                ok=False, status=401, message="未登录")
        url = f"{self._site_url}{UPLOAD_PATH}"
        filename = f"metasweeper_{int(time.time() * 1000)}.evf"
        body, boundary = build_multipart(filename, evf_bytes)
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                **self._common_headers(),
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                status = int(getattr(resp, "status", 200))
                raw = resp.read()
        except urllib.error.HTTPError as e:
            return UploadResult(
                ok=False,
                status=e.code,
                message=_read_json_error(e),
            )
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return UploadResult(
                ok=False,
                status=-1,
                message=f"网络错误：{e}",
            )

        data = _read_json_body(raw)
        if status != 200 or data.get("ok") is not True:
            message = str(data.get("error") or f"HTTP {status}")
            return UploadResult(ok=False, status=status, message=message, payload=data)
        return UploadResult(ok=True, status=status, message="上传成功", payload=data)

    def record_check(
        self, token: str, level: str, bv: int, time_ms: int
    ) -> RecordCheckResult:
        """上传前纪录预检（Bearer token，JSON 请求、不传文件）。

        协议：POST /api/public/v1/record_check，body={level, bv, timeMs}。
        服务端按雷网库判定（与正式上传链路同源 SQL），响应
        {noRecord, firstBv, pbBv, pbPrev, prevBest}。判定失败（网络/HTTP
        错误）由调用方决定降级策略——本方法不做静默兜底，如实上抛状态。
        """
        if not token:
            return RecordCheckResult(ok=False, status=401, message="未登录")
        if not isinstance(bv, int) or bv <= 0 or not isinstance(time_ms, int) \
                or time_ms <= 0:
            return RecordCheckResult(ok=False, message="bv/timeMs 必须为正整数")
        url = f"{self._site_url}{RECORD_CHECK_PATH}"
        payload = json.dumps(
            {"level": level, "bv": int(bv), "timeMs": int(time_ms)},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json",
                **self._common_headers(),
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                status = int(getattr(resp, "status", 200))
                raw = resp.read()
        except urllib.error.HTTPError as e:
            return RecordCheckResult(
                ok=False, status=e.code, message=_read_json_error(e))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return RecordCheckResult(
                ok=False, status=-1, message=f"网络错误：{e}")

        data = _read_json_body(raw)
        if status != 200 or data.get("ok") is not True:
            message = str(data.get("error") or f"HTTP {status}")
            return RecordCheckResult(ok=False, status=status, message=message)

        def _flag(key: str) -> bool:
            v = data.get(key)
            return v == 1 or v is True

        def _ms(key: str) -> int:
            v = data.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                return int(v)
            return 0

        return RecordCheckResult(
            ok=True,
            status=status,
            no_record=_flag("noRecord"),
            first_bv=_flag("firstBv"),
            pb_bv=_flag("pbBv"),
            pb_prev_ms=_ms("pbPrev"),
            prev_best_ms=_ms("prevBest"),
        )

    # ------------------------------------------------------------------
    # 旁观（2026-12-13）：练习录像暂存围观 + 旁观者名单
    # ------------------------------------------------------------------
    def upload_live(self, token: str, game_id: str, evf_bytes: bytes) -> UploadResult:
        """把完整局（含踩雷败局）的 evf 上传到雷网旁观暂存区。

        协议：POST /api/watch/upload?gameId=<id>，body=EVF 原始字节
        （octet-stream），Bearer 用户 token 鉴权。雷网侧重放校验后
        暂存（不入 video 表、不参与排行），供粉丝在旁观页观看；
        同 gameId 重试原位替换、活跃值只计一次。响应 payload 含
        won/level/points 等（won 由服务端重放判定，非客户端声明）。
        """
        if not evf_bytes:
            return UploadResult(ok=False, message="录像数据为空")
        if not token:
            return UploadResult(ok=False, status=401, message="未登录")
        url = (
            f"{self._site_url}{WATCH_UPLOAD_PATH}"
            f"?gameId={urllib.parse.quote(str(game_id or ''), safe='')}"
        )
        req = urllib.request.Request(
            url,
            data=evf_bytes,
            method="POST",
            headers={
                "Content-Type": "application/octet-stream",
                "Accept": "application/json",
                "User-Agent": self._user_agent,
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                status = int(getattr(resp, "status", 200))
                raw = resp.read()
        except urllib.error.HTTPError as e:
            return UploadResult(
                ok=False, status=e.code, message=_read_json_error(e))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return UploadResult(
                ok=False, status=-1, message=f"网络错误：{e}")

        data = _read_json_body(raw)
        if status != 200 or data.get("ok") is not True:
            message = str(data.get("error") or f"HTTP {status}")
            return UploadResult(ok=False, status=status, message=message, payload=data)
        return UploadResult(ok=True, status=status, message="已上传", payload=data)

    def fetch_watchers(self, token: str) -> WatchersResult:
        """拉取当前正在旁观自己的用户（Bearer 用户 token 鉴权）。

        返回 count/watchers/minutes/colors（名单行「中文名(军衔)」，三平行
        数组与其严格对齐——雷网 /api/watch/list 契约；colors 为军衔标准色，
        旧服务器无该字段/脏数据时归一为空串，长度恒与 watchers 对齐）。
        401 时调用方应停轮询清凭据。
        """
        if not token:
            return WatchersResult(ok=False, status=401, message="未登录")
        url = f"{self._site_url}{WATCH_LIST_PATH}"
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Accept": "application/json",
                "User-Agent": self._user_agent,
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                status = int(getattr(resp, "status", 200))
                raw = resp.read()
        except urllib.error.HTTPError as e:
            return WatchersResult(
                ok=False, status=e.code, message=_read_json_error(e))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return WatchersResult(
                ok=False, status=-1, message=f"网络错误：{e}")

        data = _read_json_body(raw)
        if status != 200 or data.get("ok") is not True:
            message = str(data.get("error") or f"HTTP {status}")
            return WatchersResult(ok=False, status=status, message=message)
        watchers = data.get("watchers")
        minutes = data.get("minutes")
        if not isinstance(watchers, list) or not isinstance(minutes, list):
            return WatchersResult(
                ok=False, status=status, message=ERR_BAD_RESPONSE)
        rows = [str(w) for w in watchers]
        mins = [int(m) if isinstance(m, (int, float)) else 0 for m in minutes]
        # 军衔标准色（2026-12-13 增，#rrggbb）：字段缺失/非 list/非 str 项归一
        # 为空串（浮层回落默认军衔色），并裁齐到 watchers 长度——保证三平行
        # 数组恒对齐，调用方 zip 不会因 colors 短截断名单
        colors_raw = data.get("colors")
        if isinstance(colors_raw, list):
            colors = [c if isinstance(c, str) else "" for c in colors_raw]
        else:
            colors = []
        colors = (colors + [""] * len(rows))[:len(rows)]
        return WatchersResult(
            ok=True, status=status, count=len(rows), watchers=rows,
            minutes=mins, colors=colors)
