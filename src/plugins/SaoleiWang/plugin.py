"""
SaoleiWang - 插件主类：扫雷网（saolei.wang）账户连接与破纪录录像上传

工作方式：
1. 设备授权流连接账号（无需复制粘贴 token，不经手密码）：
   点「连接扫雷网账号」→ POST /api/public/v1/connect/start 拿 code →
   打开系统浏览器到扫雷网授权页（用户点「允许」，密码只在雷网页面输入）→
   后台线程每 5 秒轮询 /api/public/v1/connect/poll，
   用户确认后拿到 90 天 Bearer token（uid/username/expires_at 落本地）。
2. 每局结束后（GameFinishedEvent，工作线程）筛选「可上传」对局：
   标准模式（mode=0）、正式且公平（is_official/is_fair）、初/中/高级
   （level=3/4/5）的胜局（game_state=6）。
3. 按「级别 + 3BV」维度维护本地三维度纪录（Time / 3BV/s / STNB，
   STNB 公式与雷网 replay-core.ts 胜局口径逐项对齐）：触发上传的四类——
   新BV（本地该BV首盘）、新PB（Time 最快）、纪录（3BV/s 或 STNB 最快，
   雷网排行维度）、非纪录（需开 ask_non_record 才询问）。前三类由对应
   开关决定自动上传与否，开关关=静默跳过不弹窗，结果弹窗回显；上传时把
   event.raw_data（evf4 二进制）原样传到雷网
   /api/public/v1/upload（multipart，Bearer token）。
4. 上传响应透传雷网侧判定（firstBv/pbBv/noRecord/remaining），
   以服务端结果为准纠正本地记录的漂移（换电脑/网页上传）。
5. 旁观（2026-12-13，与成绩口径完全独立的练习语义）：
   allow_live_watch 开时每局终局（完成 win=6 或踩雷 fail=5）自动把
   evf 原样 POST /api/watch/upload（暂存围观、不入库不排行，雷网重放
   校验判定胜负，同 gameId 重试替换不双计）；show_watchers 开时每
   30 秒轮询 /api/watch/list（Bearer token），有人旁观时经
   PluginOverlayCommand 在游戏主窗口右下角显示「N人旁观」浮层，
   悬停气泡列旁观者名单与观看时长（需在插件管理器控制授权中授权）。

公平性边界：正式录像字节由游戏引擎生成、原样上传，不做任何改写；
非正式/非公平对局一律不弹窗不上传，站点侧还会做完整校验。旁观上传
是独立的练习语义（暂存围观、不入库不排行），其信任模型由雷网侧定义。
"""
from __future__ import annotations

import json
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any
from uuid import uuid4

from PySide6.QtCore import QTimer, Slot
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtWidgets import QMessageBox, QWidget

from plugin_sdk import BasePlugin, PluginInfo, WindowMode
from shared_types.events import GameFinishedEvent

try:
    from shared_types.commands import PluginOverlayCommand
except Exception:  # 旧版程序包（PYZ 内无 plugin_overlay 命令）：
    # 本地定义同构命令（tag 与主程序/新包对齐）。此时旧版主程序同样没有
    # 该命令的 handler，浮层发不出去属预期——但插件不崩，其余功能照常；
    # 主程序重打包升级后浮层即可用，插件无需再改。
    from lib_zmq_plugins.shared.base import BaseCommand as _BaseCmd

    class PluginOverlayCommand(_BaseCmd, tag="plugin_overlay"):  # type: ignore[no-redef]
        channel: str = "default"
        text: str = ""
        tooltip: str = ""
        visible: bool = False
        msec: int = 0

from .client import (
    POLL_AUTHORIZED,
    POLL_DENIED,
    POLL_EXPIRED,
    POLL_INVALID,
    POLL_PENDING,
    SaoleiWangClient,
    UploadResult,
    WatchersResult,
    api_key_valid,
    load_api_key,
    split_name_title,
    token_expired,
)
from .config import DEFAULT_SITE_URL, SaoleiWangConfig
from .records import (
    LEVEL_KEYS,
    LEVEL_NAMES,
    RECORDS_VERSION as _RECORDS_VERSION,
    calc_3bvs,
    calc_stnb,
    migrate_records_v2,
    parse_records_v3,
)
from .widgets import (
    PHASE_IDLE,
    PHASE_LOGGED_IN,
    STATUS_EXPIRED,
    STATUS_LOGGED_IN_FMT,
    STATUS_NOT_LOGGED_IN,
    SaoleiWangWidget,
)

# GAME_STATE_ORDER 中的 win 索引（ready/study/show/playing/joking/fail/win…）
WIN_STATE = 6
# fail 索引（旁观口径：完成或踩雷的终局）
FAIL_STATE = 5
# 雷网仅收录标准模式（mode=0）录像，无猜等模式一律不弹窗
STANDARD_MODE = 0
# 3 初级 / 4 中级 / 5 高级（6 为自定义，雷网不收录）；LEVEL_NAMES /
# LEVEL_KEYS / STNB 公式等纯函数在 records.py（可独立测试）

# 轮询中允许的连续网络失败次数（超过即中止并提示）
MAX_POLL_NET_ERRORS = 3

# 旁观状态轮询间隔（秒）；雷网观众判活窗口 15s，30s 足够实时且省流量
WATCHERS_POLL_SEC = 30
# 浮层通道名（PluginOverlayCommand.channel，与其他插件/功能互不干扰）
WATCHERS_OVERLAY_CHANNEL = "saoleiwang_watchers"

_CREDENTIALS_FILE = "credentials.json"
_RECORDS_FILE = "records.json"

_PLUGIN_NAME = "SaoleiWang"


class SaoleiWangPlugin(BasePlugin[SaoleiWangConfig]):
    """扫雷网录像上传插件"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._client: SaoleiWangClient | None = None
        self._widget: SaoleiWangWidget | None = None
        # {uid, username, token, expires_at}
        self._credentials: dict[str, Any] = {}
        # {beg/int/exp: {bv(字符串): 最快用时秒}}
        self._records: dict[str, dict[str, float]] = {}
        self._lock = threading.Lock()
        self._uploading = False
        self._expired_notified = False
        # 旁观：live 上传互斥旗（与正式上传互不影响）
        self._live_uploading = False
        # 旁观状态轮询：GUI 线程 QTimer + 后台拉取互斥旗
        self._watchers_timer: QTimer | None = None
        self._watchers_polling = False
        # 设备授权流轮询：取消旗 + 当前轮询线程
        self._poll_cancel = threading.Event()
        self._poll_thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # 插件元信息与生命周期
    # ------------------------------------------------------------------
    @classmethod
    def plugin_info(cls) -> PluginInfo:
        return PluginInfo(
            name=_PLUGIN_NAME,
            version="1.0.0",
            author="saolei.wang",
            description=(
                "连接扫雷网账户（浏览器一键授权，无需复制令牌）；标准模式公平"
                "胜局新收集 BV、新 PB 或破纪录（3BV/s/STNB）时自动上传 evf "
                "录像到 saolei.wang，结果弹窗回显；可选开启旁观：每局"
                "结束后自动上传录像供粉丝在线观看（看后销毁不保存），并在"
                "游戏主窗口右下角实时显示旁观人数与名单"
            ),
            icon=QIcon(str(Path(__file__).resolve().with_name("icon.svg"))),
            window_mode=WindowMode.TAB,
            other_info=SaoleiWangConfig,
        )

    def _setup_subscriptions(self) -> None:
        self.subscribe(GameFinishedEvent, self._on_game_finished)

    def _create_widget(self) -> QWidget | None:
        self._widget = SaoleiWangWidget()
        self._widget.connect_requested.connect(self._on_connect_requested)
        self._widget.cancel_requested.connect(self._on_cancel_requested)
        self._widget.logout_requested.connect(self._on_logout_requested)
        self._widget.config_toggled.connect(self._on_config_toggled)
        # 任何途径改配置（含右键「设置…」对话框）→ 面板勾选联动刷新
        self.config_changed.connect(self._on_config_changed_signal)
        return self._widget

    @Slot(str, object)
    def _on_config_changed_signal(self, name: str, value: object) -> None:
        if self._widget is not None and name in SaoleiWangWidget.PANEL_CONFIG_KEYS:
            self._widget.set_config_values({name: bool(value)})

    def on_initialized(self) -> None:
        self._client = self._build_client()
        self._load_stores()
        self._refresh_widget_status()
        self._sync_widget_config()
        # 已登录且开了旁观显示 → 启动轮询（QTimer 归 GUI 线程）
        self.run_on_gui(self._sync_watchers_timer)

    @Slot(str, bool)
    def _on_config_toggled(self, key: str, value: bool) -> None:
        """面板内开关切换：写回配置并立即持久化（插件工作线程收到信号）。"""
        if self.other_info and hasattr(self.other_info, key):
            setattr(self.other_info, key, value)
            self.save_config()
            self.logger.info(f"配置已更新并保存：{key} = {value}")
        if key == "show_watchers":
            # 开浮层前检查控制授权（PluginOverlayCommand 需授权给本插件）
            if value and not self._overlay_authorized():
                self.run_on_gui(self._warn_overlay_auth)
            self.run_on_gui(self._sync_watchers_timer)

    def _warn_overlay_auth(self) -> None:
        """GUI 线程：提示去插件管理器授权「插件浮层显示」。"""
        QMessageBox.warning(
            self._widget,
            QGuiApplication.translate("SaoleiWang", "显示旁观状态"),
            QGuiApplication.translate(
                "SaoleiWang",
                "尚未授权本插件使用「插件浮层显示」：\n"
                "请到插件管理器「设置 → 控制授权配置」，把"
                "「插件浮层显示」授权给 SaoleiWang，\n"
                "否则游戏主窗口不会显示旁观人数浮层。"),
        )

    def _overlay_authorized(self) -> bool:
        """本插件是否已被授权发送 PluginOverlayCommand。"""
        try:
            from plugin_sdk.control_auth import ControlAuthorizationManager
            return ControlAuthorizationManager.instance().is_authorized(
                PluginOverlayCommand, _PLUGIN_NAME)
        except Exception:
            return True  # 授权系统不可用时宽松放行（主进程侧还会复查）

    def _sync_widget_config(self) -> None:
        """把当前配置值同步到面板开关勾选状态（静默）。"""
        if self.other_info and self._widget is not None:
            values = {
                key: bool(getattr(self.other_info, key))
                for key in self._widget.PANEL_CONFIG_KEYS
                if hasattr(self.other_info, key)
            }
            self._widget.set_config_values(values)

    def on_shutdown(self) -> None:
        # 中止轮询线程（daemon 线程不阻塞退出）；数据均在变更时落盘
        self._poll_cancel.set()
        # 停旁观轮询并隐藏浮层（QTimer 归 GUI 线程，退不出来也无妨——
        # 插件进程退出即销毁）
        try:
            if self._watchers_timer is not None:
                self._watchers_timer.stop()
            self.send_command(PluginOverlayCommand(
                channel=WATCHERS_OVERLAY_CHANNEL, visible=False))
        except Exception:
            pass

    def _build_client(self) -> SaoleiWangClient:
        site_url = DEFAULT_SITE_URL
        if self.other_info and self.other_info.site_url:
            site_url = (self.other_info.site_url or "").strip() or DEFAULT_SITE_URL
        # 合作方 key：环境变量 > 插件包目录 > 数据目录 api_key.txt
        api_key = load_api_key(self.data_dir)
        if api_key and not api_key_valid(api_key):
            self.logger.warning("api_key.txt 内容格式异常（应为 sk- 开头），按无 key 处理")
            api_key = ""
        if not api_key:
            self.logger.warning(
                "未找到扫雷网合作方 key（环境变量 / 插件包目录 / 数据目录的 api_key.txt 均为空）")
        return SaoleiWangClient(
            site_url=site_url,
            user_agent=f"MetaSweeper-SaoleiWang/{self.info.version}",
            api_key=api_key,
        )

    # ------------------------------------------------------------------
    # 本地存储
    # ------------------------------------------------------------------
    def _load_stores(self) -> None:
        with self._lock:
            cred_path = self.data_dir / _CREDENTIALS_FILE
            if cred_path.exists():
                try:
                    data = json.loads(
                        cred_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        self._credentials = data
                except (OSError, json.JSONDecodeError, TypeError):
                    self.logger.warning("凭据文件读取失败，按未登录处理")
            records_path = self.data_dir / _RECORDS_FILE
            if records_path.exists():
                try:
                    data = json.loads(
                        records_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(data, dict)
                        and data.get("version") == _RECORDS_VERSION
                        and isinstance(data.get("levels"), dict)
                    ):
                        self._records = parse_records_v3(data["levels"])
                    elif (
                        isinstance(data, dict)
                        and data.get("version") == 2
                        and isinstance(data.get("levels"), dict)
                    ):
                        # v2（Time 单维度）：反算 3bvs/stnb 精确成立（同一局
                        # 的派生值只依赖 bv / time / level），升级后即存 v3
                        self._records = migrate_records_v2(
                            data["levels"])
                        self._save_records()
                        self.logger.info("本地纪录已从 v2（Time 维度）升级为 v3（三维度）")
                    else:
                        # v1（级别维度）或损坏数据：口径已废弃，按三维度重开
                        self.logger.info(
                            "本地纪录为旧版（级别维度）或未知格式，"
                            "已按三维度口径重新统计")
                except (OSError, json.JSONDecodeError, TypeError, ValueError):
                    self.logger.warning("纪录文件读取失败，重新开始统计")

    def _save_credentials(self) -> None:
        path = self.data_dir / _CREDENTIALS_FILE
        try:
            path.write_text(
                json.dumps(self._credentials, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as e:
            self.logger.warning(f"凭据保存失败：{e}")

    def _save_records(self) -> None:
        path = self.data_dir / _RECORDS_FILE
        data = {"version": _RECORDS_VERSION, "levels": self._records}
        try:
            path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as e:
            self.logger.warning(f"纪录保存失败：{e}")

    # ------------------------------------------------------------------
    # 设备授权流（connect_requested 经信号投递到插件工作线程，
    # 轮询循环在独立后台线程，避免阻塞插件消息处理）
    # ------------------------------------------------------------------
    @Slot()
    def _on_connect_requested(self) -> None:
        if self._client is None:
            self._client = self._build_client()
        # 无 key 直接拦截（省一次必败的网络往返），提示放置位置
        if self._client is not None and not self._client.has_api_key:
            self.run_on_gui(
                self._connect_failed,
                "未配置扫雷网合作方 key：请在插件数据目录放置 api_key.txt"
                "（单行，内容为雷网管理后台创建的 sk- 开头 key），"
                "或设置环境变量 SAOLEIWANG_API_KEY 后重启本程序。",
            )
            return
        # 顶替旧轮询（若面板在轮询中又被点了连接——防双线程）
        self._poll_cancel.set()
        if self._poll_thread is not None and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=2)
        self._poll_cancel.clear()
        self._poll_thread = threading.Thread(
            target=self._do_connect,
            daemon=True,
            name="SaoleiWangConnect",
        )
        self._poll_thread.start()

    @Slot()
    def _on_cancel_requested(self) -> None:
        self._poll_cancel.set()
        self.logger.info("已取消扫雷网授权")

    def _do_connect(self) -> None:
        """后台线程：发起授权 → 开浏览器 → 轮询至用户确认/超时/取消。"""
        cancel = self._poll_cancel
        if self._client is None:
            return

        self.logger.info("正在发起扫雷网授权请求")
        start = self._client.connect_start()
        if not start.ok:
            message = start.message
            if "unauthorized" in message.lower():
                message = (
                    "合作方 key 无效或未授权（unauthorized）："
                    "请确认 api_key.txt 中的 key 为雷网管理后台创建的有效 key")
            self.logger.warning(f"发起授权失败：{start.message}")
            self.run_on_gui(self._connect_failed, f"发起授权失败：{message}")
            return

        authorize_url = self._client.site_url + start.authorize_url
        self.logger.info(
            f"授权页已生成，浏览器打开：{authorize_url}（{start.expires_in} 秒内有效）")
        webbrowser.open(authorize_url)

        deadline = time.time() + start.expires_in
        interval = max(2, start.interval)
        net_errors = 0
        while not cancel.is_set():
            remaining = deadline - time.time()
            if remaining <= 0:
                self.run_on_gui(
                    self._connect_failed, "授权超时（未在有效期内确认），请重试")
                return
            self.run_on_gui(
                self._widget.set_poll_remaining, int(remaining))

            cancel.wait(interval)
            if cancel.is_set():
                return

            result = self._client.connect_poll(start.code)
            if not result.status:
                # 网络错误/坏响应：容忍数轮
                net_errors += 1
                if net_errors >= MAX_POLL_NET_ERRORS:
                    self.run_on_gui(
                        self._connect_failed,
                        f"轮询授权状态连续失败：{result.message}")
                    return
                continue
            net_errors = 0

            if result.status == POLL_PENDING:
                continue

            if result.status == POLL_AUTHORIZED:
                with self._lock:
                    self._credentials = {
                        "uid": result.uid,
                        "username": result.username,
                        "token": result.token,
                        "expires_at": time.time() + result.expires_in,
                    }
                    self._save_credentials()
                self._expired_notified = False
                self.logger.info(
                    f"扫雷网授权成功：uid={result.uid}, "
                    f"username={result.username}")
                self.run_on_gui(self._connect_succeeded, result.username)
                return

            if result.status == POLL_DENIED:
                self.run_on_gui(
                    self._connect_failed, "您在网页上拒绝了本次授权")
                return

            # expired / invalid / consumed
            message = {
                POLL_EXPIRED: "授权请求已过期，请重新发起",
                POLL_INVALID: "授权请求无效（code 不存在），请重试",
                "consumed": "授权令牌已被取走（请勿重复轮询）",
            }.get(result.status, f"授权失败：{result.status}")
            self.run_on_gui(self._connect_failed, message)
            return

    def _connect_succeeded(self, username: str) -> None:
        self._refresh_widget_status()
        # 登录态变化 → 旁观轮询按配置启停
        self._sync_watchers_timer()
        QMessageBox.information(
            self._widget,
            "扫雷网连接",
            f"绑定成功！已连接账号：{username}\n授权 90 天有效，期间无需重复连接。",
        )

    def _connect_failed(self, message: str) -> None:
        # 失败必须弹窗（仅改状态栏小字会被忽略），文案透传服务端信息
        self._refresh_widget_status()
        QMessageBox.warning(self._widget, "扫雷网连接", message)

    @Slot()
    def _on_logout_requested(self) -> None:
        self._poll_cancel.set()
        with self._lock:
            self._credentials = {}
            self._save_credentials()
        self.logger.info("已退出扫雷网登录")
        self._expired_notified = False
        self._refresh_widget_status()
        # 退出登录：停旁观轮询并隐藏浮层（QTimer 归 GUI 线程）
        self.run_on_gui(self._sync_watchers_timer)

    def _refresh_widget_status(self) -> None:
        token = str(self._credentials.get("token") or "")
        uid = self._credentials.get("uid")
        username = str(self._credentials.get("username") or "")
        expires_at = self._credentials.get("expires_at")
        if not token:
            text = STATUS_NOT_LOGGED_IN
            phase = PHASE_IDLE
        elif not isinstance(expires_at, (int, float)) or token_expired(float(expires_at)):
            # 旧版凭据（无 expires_at，cookie 会话时代）一律视为过期
            text = STATUS_EXPIRED
            phase = PHASE_IDLE
        else:
            text = STATUS_LOGGED_IN_FMT.format(
                username=username, uid=uid)
            phase = PHASE_LOGGED_IN
        self.run_on_gui(self._widget.set_status, text)
        self.run_on_gui(self._widget.set_phase, phase)

    # ------------------------------------------------------------------
    # 游戏结束事件（插件工作线程）
    # ------------------------------------------------------------------
    def _on_game_finished(self, event: GameFinishedEvent) -> None:
        # 旁观（练习语义，与成绩口径独立）：终局即上传，不筛模式/公平性
        # ——雷网侧重放校验说了算（完整局才收，胜负由服务端判定）
        if event.game_state in (WIN_STATE, FAIL_STATE):
            self._maybe_upload_live(event)

        # 以下为正式纪录口径：仅标准模式、正式且公平的初/中/高级胜局
        if event.game_state != WIN_STATE:
            return
        if event.mode != STANDARD_MODE:
            return
        if event.level not in LEVEL_NAMES:
            return
        if not event.is_official or not event.is_fair:
            return
        bv = int(getattr(event, "bbbv", 0) or 0)
        if bv <= 0:
            return

        level_key = LEVEL_KEYS[event.level]
        rtime = float(event.rtime)
        bvs = calc_3bvs(bv, rtime)
        stnb = calc_stnb(bv, rtime, event.level)

        with self._lock:
            bv_map = self._records.setdefault(level_key, {})
            prev = bv_map.get(str(bv))
            if prev is None:
                # 新BV（本地该BV首盘）：三维度全部首开
                triggers = {"new_bv": True, "time_pb": True,
                            "bvs": True, "stnb": True}
                bv_map[str(bv)] = {"time": rtime, "3bvs": bvs, "stnb": stnb}
                self._save_records()
                self.logger.info(
                    f"新收集 BV：{LEVEL_NAMES[event.level]} BV{bv} {rtime:.3f}s")
            else:
                triggers = {
                    "new_bv": False,
                    "time_pb": rtime < prev["time"],
                    "bvs": bvs > prev["3bvs"],
                    "stnb": stnb > prev["stnb"],
                }
                if any(triggers.values()):
                    # 各维度分别取最优（同一局可同时刷多维度）
                    bv_map[str(bv)] = {
                        "time": min(prev["time"], rtime),
                        "3bvs": max(prev["3bvs"], bvs),
                        "stnb": max(prev["stnb"], stnb),
                    }
                    self._save_records()
                    hit = "、".join(
                        k for k, v in triggers.items() if v)
                    self.logger.info(
                        f"破本BV纪录（{hit}）：{LEVEL_NAMES[event.level]} "
                        f"BV{bv} {rtime:.3f}s / 3bvs={bvs:.3f} / stnb={stnb:.1f}")

        is_non_record = prev is not None and not any(triggers.values())
        if is_non_record and not (
            self.other_info and self.other_info.ask_non_record
        ):
            return

        token = str(self._credentials.get("token") or "")
        if not token:
            # 未连接账号不弹窗，避免打断游戏节奏；面板上有连接入口
            self.logger.info("未连接扫雷网账号，跳过上传")
            return
        expires_at = self._credentials.get("expires_at")
        if not isinstance(expires_at, (int, float)) or token_expired(float(expires_at)):
            if not self._expired_notified:
                self._expired_notified = True
                self._refresh_widget_status()
            self.logger.info("扫雷网授权已过期，跳过上传")
            return

        info = self._build_info(event, bv, rtime, bvs, stnb, prev, triggers)
        # 弹窗与用户交互、配置读取都回到 GUI 主线程
        self.run_on_gui(self._dispatch_upload, info)

    def _build_info(
        self,
        event: GameFinishedEvent,
        bv: int,
        rtime: float,
        bvs: float,
        stnb: float,
        prev: dict | None,
        triggers: dict,
    ) -> dict:
        return {
            "level_name": LEVEL_NAMES[event.level],
            "bv": bv,
            "rtime": rtime,
            "bvs": bvs,
            "stnb": stnb,
            "prev": prev,
            "triggers": triggers,
            "raw_data": bytes(event.raw_data),
        }

    # ------------------------------------------------------------------
    # 上传（决策与询问在主线程，网络 IO 在后台线程）
    # ------------------------------------------------------------------
    def _dispatch_upload(self, info: dict) -> None:
        """按配置分发：对应自动开关开 → 直接传；关 → 静默跳过不弹窗。

        触发分类：新BV → time PB → 3BV/s/STNB 纪录，各自由对应开关
        决定是否自动上传；开关关=不上传且不询问（2026-12-13 张老师：
        全关时应完全静默，弹窗兜底只留给非纪录局）。非纪录局
        （ask_non_record 开启时才会走到这里）恒走弹窗询问。
        """
        triggers = info.get("triggers") or {}
        if triggers.get("new_bv"):
            auto = bool(self.other_info and self.other_info.auto_upload_new_bv)
        elif triggers.get("time_pb"):
            auto = bool(self.other_info and self.other_info.auto_upload_pb)
        elif triggers.get("bvs") or triggers.get("stnb"):
            auto = bool(
                self.other_info and self.other_info.auto_upload_record)
        else:
            auto = False  # 非纪录（ask_non_record 开启路径）或无配置容器
        if auto:
            self._start_upload_thread(info)
        elif any(triggers.values()):
            # 纪录局但对应自动开关关：静默跳过（不弹窗打断）
            self.logger.info(
                "破纪录但对应自动上传开关未开启，静默跳过上传")
        else:
            self._ask_upload(info)

    def _start_upload_thread(self, info: dict) -> None:
        if self._uploading:
            self.logger.info("已有录像正在上传，跳过本次自动上传")
            return
        thread = threading.Thread(
            target=self._do_upload,
            args=(info["raw_data"],),
            daemon=True,
            name="SaoleiWangUpload",
        )
        thread.start()

    def _ask_upload(self, info: dict) -> None:
        prev = info.get("prev")
        triggers = info.get("triggers") or {}
        if prev is None:
            record_text = (
                f"{info['level_name']}首次完成 BV{info['bv']}："
                f"{info['rtime']:.3f} 秒（新收集）")
        elif not any(triggers.values()):
            record_text = (
                f"{info['level_name']}BV{info['bv']}：{info['rtime']:.3f} 秒"
                f"（未破本地纪录）")
        else:
            parts = []
            if triggers.get("time_pb"):
                parts.append(
                    f"Time {info['rtime']:.3f}s（原 {prev['time']:.3f}s）")
            if triggers.get("bvs"):
                parts.append(
                    f"3BV/s {info['bvs']:.3f}（原 {prev['3bvs']:.3f}）")
            if triggers.get("stnb"):
                parts.append(
                    f"STNB {info['stnb']:.1f}（原 {prev['stnb']:.1f}）")
            record_text = (
                f"{info['level_name']}BV{info['bv']} 破纪录："
                + "，".join(parts))
        answer = QMessageBox.question(
            self._widget,
            "上传录像",
            f"{record_text}\n是否将录像上传到扫雷网？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if self._uploading:
            QMessageBox.information(
                self._widget, "上传录像", "已有录像正在上传，请稍候。")
            return
        thread = threading.Thread(
            target=self._do_upload,
            args=(info["raw_data"],),
            daemon=True,
            name="SaoleiWangUpload",
        )
        thread.start()

    def _do_upload(self, raw_data: bytes) -> None:
        if self._client is None:
            return
        self._uploading = True
        try:
            token = str(self._credentials.get("token") or "")
            result: UploadResult = self._client.upload_video(token, raw_data)
        finally:
            self._uploading = False

        if result.status == 401:
            # 授权失效：清掉本地凭据并提示重新连接
            with self._lock:
                self._credentials = {}
                self._save_credentials()
            self._refresh_widget_status()
            self.run_on_gui(
                self._show_upload_message, False, "授权已过期，请重新连接账号后再上传")
            return

        if result.ok:
            self.logger.info(f"录像上传成功：{result.payload}")
            extra = self._celebrate_text(result.payload)
            self.run_on_gui(
                self._show_upload_message, True, f"上传成功！{extra}")
            if self.other_info and self.other_info.open_page_after_upload:
                site = (self.other_info.site_url or "").strip() or DEFAULT_SITE_URL
                video_id = result.payload.get("videoId")
                if isinstance(video_id, int) and not isinstance(video_id, bool) \
                        and video_id > 0:
                    # 雷网回传新录像 id（2026-12-13）：直开录像详情页
                    webbrowser.open(f"{site}/video/{video_id}")
                else:
                    # 旧站点响应无 videoId：回落站点首页
                    self.logger.info("上传响应无有效 videoId，回落打开站点首页")
                    webbrowser.open(site)
        else:
            self.logger.warning(
                f"录像上传失败（{result.status}）：{result.message}")
            self.run_on_gui(
                self._show_upload_message, False, f"上传失败：{result.message}")

    @staticmethod
    def _celebrate_text(payload: dict) -> str:
        """站点回传的本BV收集/破纪录信息，拼进成功文案。"""
        parts = []
        if payload.get("firstBv"):
            parts.append("新收集 BV")
        if payload.get("pbBv"):
            parts.append("破本BV纪录")
        return f"（{'、'.join(parts)}）" if parts else ""

    def _show_upload_message(self, ok: bool, message: str) -> None:
        if ok:
            QMessageBox.information(self._widget, "上传录像", message)
        else:
            QMessageBox.warning(self._widget, "上传录像", message)

    # ------------------------------------------------------------------
    # 旁观（2026-12-13）：终局上传围观 + 旁观状态浮层
    # ------------------------------------------------------------------
    def _maybe_upload_live(self, event: GameFinishedEvent) -> None:
        """终局（完成或踩雷）且开了允许旁观 → 后台上传围观录像。

        静默路径：不打断游戏（成功/失败都只记日志；401 清凭据刷面板）。
        """
        if not (self.other_info and self.other_info.allow_live_watch):
            return
        if self._live_uploading:
            self.logger.debug("上一局旁观录像仍在传，跳过本局")
            return
        raw = bytes(getattr(event, "raw_data", b"") or b"")
        if not raw:
            return
        with self._lock:
            token = str(self._credentials.get("token") or "")
            expires_at = self._credentials.get("expires_at")
        if not token or not isinstance(expires_at, (int, float)) \
                or token_expired(float(expires_at)):
            if not token:
                return  # 未登录静默跳过
            if not self._expired_notified:
                self._expired_notified = True
                self._refresh_widget_status()
            return
        # gameId 用局终微秒时间戳（同局网络重试同 id → 服务端原位替换不双计）
        game_id = str(event.end_time) if getattr(event, "end_time", 0) \
            else uuid4().hex
        self._live_uploading = True
        threading.Thread(
            target=self._do_upload_live,
            args=(token, game_id, raw),
            daemon=True,
            name="SaoleiWangLiveUpload",
        ).start()

    def _do_upload_live(self, token: str, game_id: str, raw: bytes) -> None:
        try:
            if self._client is None:
                return
            result: UploadResult = self._client.upload_live(token, game_id, raw)
        finally:
            self._live_uploading = False

        if result.status == 401:
            # 静默处理（不打断游戏）：清凭据、停旁观轮询、隐藏浮层
            with self._lock:
                self._credentials = {}
                self._save_credentials()
            self.logger.warning("旁观上传失败：授权已过期，请重新连接账号")
            self._refresh_widget_status()
            self.run_on_gui(self._sync_watchers_timer)
            return

        if result.ok:
            won = result.payload.get("won")
            level = result.payload.get("level")
            points = result.payload.get("points") or 0
            self.logger.info(
                f"旁观录像已上传（{level}，{'胜局' if won else '踩雷'}，"
                f"活跃值 +{points}）")
        else:
            self.logger.warning(
                f"旁观录像上传失败（{result.status}）：{result.message}")

    # ── 旁观状态轮询与主窗口浮层 ──────────────────────────────
    def _watchers_enabled(self) -> bool:
        """show_watchers 开 + 已登录且未过期。"""
        if not (self.other_info and self.other_info.show_watchers):
            return False
        with self._lock:
            token = str(self._credentials.get("token") or "")
            expires_at = self._credentials.get("expires_at")
        return bool(token) and isinstance(expires_at, (int, float)) \
            and not token_expired(float(expires_at))

    def _sync_watchers_timer(self) -> None:
        """GUI 线程：按「开关 + 登录态」启停旁观轮询并同步浮层。"""
        if self._watchers_enabled():
            if self._watchers_timer is None:
                self._watchers_timer = QTimer(self)
                self._watchers_timer.timeout.connect(self._on_watchers_tick)
            if not self._watchers_timer.isActive():
                self._watchers_timer.start(WATCHERS_POLL_SEC * 1000)
                self.logger.info(f"旁观轮询已启动（每 {WATCHERS_POLL_SEC} 秒）")
                self._on_watchers_tick()  # 立即拉一次
        else:
            if self._watchers_timer is not None:
                self._watchers_timer.stop()
                self.logger.info("旁观轮询已停止")
            # 顺带隐藏浮层（退出登录/关开关/未授权时清掉残留显示）
            self._send_watchers_overlay(0, [])

    def _on_watchers_tick(self) -> None:
        """GUI 线程 tick：起后台线程拉名单（HTTP 不占 GUI 线程）。"""
        if self._watchers_polling:
            return
        with self._lock:
            token = str(self._credentials.get("token") or "")
        if not token:
            return
        self._watchers_polling = True
        threading.Thread(
            target=self._do_fetch_watchers,
            args=(token,),
            daemon=True,
            name="SaoleiWangWatchers",
        ).start()

    def _do_fetch_watchers(self, token: str) -> None:
        """后台线程：拉旁观名单，结果回 GUI 线程刷浮层。"""
        try:
            if self._client is None:
                return
            result: WatchersResult = self._client.fetch_watchers(token)
        finally:
            self._watchers_polling = False

        if result.status == 401:
            with self._lock:
                self._credentials = {}
                self._save_credentials()
            self.logger.warning("旁观轮询发现授权已过期")
            self._refresh_widget_status()
            self.run_on_gui(self._sync_watchers_timer)
            return
        if not result.ok:
            # 纯增强功能：失败静默容忍，下轮再试
            self.logger.debug(f"旁观轮询失败：{result.message}")
            return
        entries = list(zip(result.watchers, result.minutes, result.colors))
        self.run_on_gui(self._send_watchers_overlay, result.count, entries)

    def _send_watchers_overlay(self, count: int, entries: list) -> None:
        """GUI 线程：把旁观状态发到游戏主窗口浮层（PluginOverlayCommand）。

        entries: [(「中文名(军衔)」, 已旁观分钟数, 军衔标准色), …]，与雷网
        返回对齐（colors 为雷网 TITLE_COLORS 口径的 #rrggbb，三平行数组
        恒对齐——client 归一保证）。
        tooltip 装结构化 JSON（2026-12-13 v2，主程序解析后渲染雷网同款
        徽标 + 名单气泡）：「中文名(军衔)」拆成 n/t 两列，m 为分钟数，
        c 为军衔色（军衔名按站内标准色渲染，缺省/非法回落默认色）；
        旧版主程序不识别该格式时回落纯文本 tooltip 显示 text。
        """
        if count <= 0 or not entries:
            self.send_command(PluginOverlayCommand(
                channel=WATCHERS_OVERLAY_CHANNEL, visible=False))
            return
        rows = []
        for combined, minutes, color in entries:
            name, title = split_name_title(str(combined))
            row = {"n": name, "t": title, "m": int(minutes)}
            if color:
                row["c"] = str(color)
            rows.append(row)
        tooltip = json.dumps(
            {"kind": "watchers", "count": int(count), "rows": rows},
            ensure_ascii=False, separators=(",", ":"))
        text = QGuiApplication.translate(
            "SaoleiWang", "%n 人正在旁观", "", count)
        self.send_command(PluginOverlayCommand(
            channel=WATCHERS_OVERLAY_CHANNEL,
            text=text,
            tooltip=tooltip,
            visible=True,
            msec=0,  # 常驻：轮询自然更新/隐藏
        ))
