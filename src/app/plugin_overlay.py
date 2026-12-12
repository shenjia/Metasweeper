"""插件浮层宿主：插件经 PluginOverlayCommand 在游戏主窗口右下角显示浮层标签。

设计要点（2026-12-13 张老师需求——旁观人数显示）：
· 每个通道（channel）一个 QLabel，同通道后发覆盖前发，不同通道独立；
· 浮层是游戏主控件（ui）的 child，锚定右下角；ui 尺寸变化经事件过滤器
  重定位（不侵入 ui 类的 resizeEvent）；
· 悬停「气泡」用 Qt 原生 tooltip（setToolTip，多行纯文本）承载；
· msec>0 自动隐藏（QTimer 复用，不每次新建）；visible=False 立即隐藏，
  label 保留复用不销毁；
· 纯显示层：不接收焦点，不影响棋盘与成绩。
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import QLabel

from utils.app_logger import logger

# 半透明深底白字圆角浮层（配色接近系统通知气泡，克制不抢游戏视觉）
_OVERLAY_STYLE = (
    "QLabel {"
    " background-color: rgba(58, 58, 66, 208);"
    " color: #ffffff;"
    " border-radius: 9px;"
    " padding: 4px 12px;"
    " font-weight: 600;"
    "}"
)


class PluginOverlayHost(QObject):
    """游戏主控件右下角的插件浮层宿主（单例挂在 ui 上）。"""

    MARGIN = 12  # 距右/下边缘像素

    def __init__(self, parent_widget) -> None:
        super().__init__(parent_widget)
        self._parent = parent_widget
        self._labels: dict[str, QLabel] = {}
        self._timers: dict[str, QTimer] = {}
        parent_widget.installEventFilter(self)
        logger.info("[PluginOverlay] 浮层宿主已挂载")

    # ── 事件过滤：ui 尺寸变化时重定位所有可见浮层 ───────────────
    def eventFilter(self, obj, event):  # noqa: N802（Qt 命名）
        if event.type() == QEvent.Resize:
            self._reposition_all()
        return super().eventFilter(obj, event)

    # ── 应用一条浮层指令 ──────────────────────────────────────
    def apply(self, channel: str, text: str, tooltip: str,
              visible: bool, msec: int) -> None:
        ch = channel or "default"
        label = self._labels.get(ch)
        if label is None:
            label = QLabel(self._parent)
            label.setStyleSheet(_OVERLAY_STYLE)
            self._labels[ch] = label

        timer = self._timers.get(ch)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(label.hide)
            self._timers[ch] = timer
        timer.stop()

        if not visible:
            label.hide()
            return

        label.setText(text or "")
        label.setToolTip(tooltip or "")
        label.adjustSize()
        label.setVisible(True)
        label.raise_()
        self._reposition(label)

        if msec and msec > 0:
            timer.start(int(msec))

    # ── 定位 ──────────────────────────────────────────────────
    def _reposition(self, label: QLabel) -> None:
        pw, ph = self._parent.width(), self._parent.height()
        lw, lh = label.width(), label.height()
        label.move(max(0, pw - lw - self.MARGIN),
                   max(0, ph - lh - self.MARGIN))

    def _reposition_all(self) -> None:
        for label in self._labels.values():
            if label.isVisible():
                self._reposition(label)


# ui 实例 → 宿主（一个 ui 只建一次）
_hosts: dict[int, PluginOverlayHost] = {}


def get_overlay_host(ui) -> PluginOverlayHost:
    """取（或懒创建）挂在游戏主控件上的浮层宿主。"""
    key = id(ui)
    host = _hosts.get(key)
    if host is None:
        host = PluginOverlayHost(ui)
        _hosts[key] = host
    return host
