"""插件浮层宿主：插件经 PluginOverlayCommand 在游戏主窗口右下角显示浮层标签。

v2（2026-12-13 张老师需求——复刻雷网旁观徽标与名单气泡样式）：
· tooltip 传结构化 JSON（{"kind":"watchers","count":N,"rows":[{"n":姓名,
  "t":军衔,"m":已旁观分钟,"c":军衔色#rrggbb},…]}）时，渲染雷网
  saolei.wang 练习页旁观徽标（LiveViewersBadge）+ 名单气泡
  （LiveViewersPopover）的桌面复刻版：1px 描边 #656355 圆角矩形 +
  7px 脉冲绿点 +「N人正在旁观」；悬停时徽标上方 6px 弹深底卡片
  （#272822）列「姓名 军衔(按站内标准色) 时长」，时长右对齐、
  ≥60 分钟换「N小时M分钟」，默认 5 行 +「···」就地展开/收起，底部
  脚注提示可在插件设置关闭；鼠标移开 150ms 延迟收起（跨进气泡即取消）。
  配色/尺寸逐项取自雷网 globals.css（.live_viewers_badge 等）。
· 普通文本 tooltip（其他插件/旧版插件）维持 v1 的通用 QLabel + 原生
  tooltip，互不影响。
· 浮层与气泡都是游戏主控件（ui）的 child：窗口移动时随父容器自动跟随
  （v1 原生 tooltip 钉在全局坐标、窗口一动就不跟——气泡改自绘的直接
  原因）；ui 尺寸变化经事件过滤器重定位（不侵入 ui 的 resizeEvent），
  徽标贴角重定位时气泡经 moveEvent 同步贴位。
· msec>0 自动隐藏（QTimer 复用）；visible=False 立即隐藏，组件保留
  复用不销毁；纯显示层：不抢焦点、不影响棋盘与成绩。
"""
from __future__ import annotations

import json
import math

from PySide6.QtCore import (
    QCoreApplication,
    QEasingCurve,
    QEvent,
    QObject,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from utils.app_logger import logger

_tr = QCoreApplication.translate

# ── 雷网同款配色（globals.css .live_viewers_* 系列）─────────────────
_C_CARD_BG = QColor(0x27, 0x28, 0x22)     # 深底卡片/徽标底
_C_BORDER = QColor(0x65, 0x63, 0x55)      # 1px 描边
_C_BADGE_TEXT = QColor(0xB1, 0xB1, 0xA4)  # 徽标文字（亮灰）
_C_NAME = QColor(0xF2, 0xF2, 0xEA)        # 名单姓名（亮白）
_C_TITLE = QColor(0xB1, 0xB1, 0xA4)       # 军衔名缺省色（亮灰）：雷网按军衔
                                           # 标准色着色，色值随载荷 c 字段
                                           # 下发（2026-12-13 增），缺省/非法
                                           # 时回落此色
_C_SINCE = QColor(0x93, 0x93, 0x87)       # 时长（暗灰）
_C_FOOT = QColor(0x63, 0x63, 0x59)        # 脚注（深灰）
_C_GREEN = QColor(0x3A, 0xA6, 0x5A)       # 脉冲绿点
_C_SEP = QColor(0x3F, 0x3E, 0x36)         # 脚注上方分割线（卡内深一档）

# ── 雷网同款尺寸 ────────────────────────────────────────────────────
_FONT_PX = 12          # 12px/18px 行
_LINE_H = 18
_ROW_H = 28            # .live_viewer_row min-height
_NAME_MAX_W = 144      # .live_viewer_name max-width（超出省略）
_POPOVER_MIN_W = 250   # .live_viewers_popover min-width
_POPOVER_GAP = 6       # 气泡距徽标（bottom: calc(100% + 6px)）
_HOVER_LEAVE_MS = 150  # 离开延迟收起（雷网同款 150ms）
_PREVIEW_ROWS = 5      # 展开前默认行数（.dots_more）
_MAX_LIST_H = 320      # 展开后列表最大高（雷网 max-height: min(320px,60vh)）
_EDGE = 12             # 气泡距视口（父容器）左右边缘最小留白

# v1 通用浮层样式（纯文本 tooltip 路径原样保留）
_OVERLAY_STYLE = (
    "QLabel {"
    " background-color: rgba(58, 58, 66, 208);"
    " color: #ffffff;"
    " border-radius: 9px;"
    " padding: 4px 12px;"
    " font-weight: 600;"
    "}"
)

# 结构化 tooltip 的载荷类型标记（与插件端约定）
_WATCHERS_KIND = "watchers"


def _fmt(template: str, *values: int) -> str:
    """Qt translate() 在 PySide6 返回纯 str（无 QString.arg），按 %1/%2
    序号手工替换。"""
    for index, value in enumerate(values, start=1):
        template = template.replace(f"%{index}", str(value))
    return template


def _format_since(minutes: int) -> str:
    """旁观时长文案（与雷网 LiveViewersPopover.formatSince 同口径）：
    <60 分钟「已旁观 N 分钟」；≥60 小时级、整点省略分钟。"""
    if minutes < 60:
        return _fmt(_tr("PluginOverlay", "已旁观 %1 分钟"), minutes)
    hours, mins = divmod(minutes, 60)
    if mins == 0:
        return _fmt(_tr("PluginOverlay", "%1 小时"), hours)
    return _fmt(_tr("PluginOverlay", "%1 小时 %2 分钟"), hours, mins)


def _parse_watchers_payload(tooltip: str) -> dict | None:
    """解析结构化 tooltip：合法 watchers 载荷 → {"count","rows"}，否则 None。

    任何字段脏数据都整体判无效（回落纯文本路径），绝不半渲染。
    """
    if not tooltip or not tooltip.startswith("{"):
        return None
    try:
        data = json.loads(tooltip)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("kind") != _WATCHERS_KIND:
        return None
    rows_raw = data.get("rows")
    if not isinstance(rows_raw, list):
        return None
    rows: list[tuple[str, str, int, str]] = []
    for item in rows_raw:
        if not isinstance(item, dict):
            return None
        name = item.get("n")
        title = item.get("t", "")
        minutes = item.get("m")
        color = item.get("c", "")
        if not isinstance(name, str) or not name:
            return None
        if not isinstance(title, str):
            title = ""
        if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
            return None
        # c：军衔标准色（#rrggbb，雷网服务端 TITLE_COLORS 口径下发）。
        # 可选增强字段：非字符串直接按缺省处理（不整体判废——旧服务器/旧插件
        # 无此字段，渲染端回落默认军衔色）
        if not isinstance(color, str):
            color = ""
        rows.append((name, title, minutes, color))
    count = data.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        count = len(rows)
    return {"count": count, "rows": rows}


class _PulseDot(QWidget):
    """7px 脉冲绿点：雷网 live_pulse（opacity 1→0.35→1，1.4s ease-in-out
    循环）+ 2px 光晕环（box-shadow 0 0 0 2px rgba(58,166,90,.22)）。"""

    DOT = 7
    HALO = 2

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(self.DOT + 2 * self.HALO, self.DOT + 2 * self.HALO)
        self._phase = 1.0
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(1400)
        self._anim.setLoopCount(-1)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._anim.valueChanged.connect(self._on_phase)

    def _on_phase(self, value) -> None:
        # 0→1 循环映射为呼吸相位 1 → 0.35 → 1（sin πt）
        self._phase = 1.0 - 0.65 * math.sin(math.pi * float(value))
        self.update()

    def start(self) -> None:
        if self._anim.state() != QVariantAnimation.State.Running:
            self._anim.start()

    def stop(self) -> None:
        self._anim.stop()
        self._phase = 1.0

    def paintEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        center = QPointF(self.rect().center())
        painter.setPen(Qt.PenStyle.NoPen)
        halo = QColor(_C_GREEN)
        halo.setAlphaF(0.22 * self._phase)
        painter.setBrush(halo)
        painter.drawEllipse(center, self.width() / 2.0, self.height() / 2.0)
        dot = QColor(_C_GREEN)
        dot.setAlphaF(self._phase)
        painter.setBrush(dot)
        painter.drawEllipse(center, self.DOT / 2.0, self.DOT / 2.0)


def _make_label(text: str, color: QColor) -> QLabel:
    """雷网 12px/18px 行文字：字色经调色板（不用样式表，避免字体度量漂移）。"""
    label = QLabel(text)
    font = label.font()
    font.setPixelSize(_FONT_PX)
    label.setFont(font)
    label.setMinimumHeight(_LINE_H)
    label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    palette = label.palette()
    palette.setColor(palette.ColorRole.WindowText, color)
    label.setPalette(palette)
    return label


class WatchersPopover(QWidget):
    """雷网旁观名单气泡复刻：深底卡片（#272822 + 描边 + 阴影），行「姓名
    军衔 时长(右对齐)」；默认 5 行 +「···」展开；底部脚注。

    挂在游戏主控件（ui）而非徽标上——Qt 的 child 会被父矩形裁剪，徽标
    本体太小装不下气泡；徽标移动时经 reposition() 同步贴位。
    """

    def __init__(self, parent: QWidget, badge: "WatchersBadge") -> None:
        super().__init__(parent)
        self._badge = badge
        self._rows: list[tuple[str, str, int]] = []
        self._expanded = False
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # 雷网 box-shadow: 0 4px 12px rgba(0,0,0,.45)
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(12)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(0, 0, 0, 115))
        self.setGraphicsEffect(shadow)

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(10, 6, 10, 6)  # 雷网 padding: 6px 10px
        self._root.setSpacing(0)
        self.setMinimumWidth(_POPOVER_MIN_W)
        self.hide()

    # ── 数据 ──────────────────────────────────────────────────
    def set_rows(self, rows: list[tuple[str, str, int, str]]) -> None:
        """轮询推新名单：展开态跨刷新保留（雷网同款会话内交互）。

        行四元组：(姓名, 军衔, 已旁观分钟, 军衔色 #rrggbb——空串回落默认色)。
        """
        self._rows = list(rows)
        self._rebuild()

    def _root_add(self, widget: QWidget) -> None:
        """加进根布局并立即 show()。

        Qt 在「父容器可见 + 布局已激活」时对 takeAt 后新加入的子项会先标
        hidden、要等一轮事件循环布局重激活才自愈——紧接着的 adjustSize()
        会按「布局为空」算出纯 margin 高度（实测 12px），气泡塌掉。显式
        show() 同步清掉 hidden 标记（父隐藏时 show 仅清除显式隐藏标志，
        不会真的显示），尺寸计算立刻正确。
        """
        self._root.addWidget(widget)
        widget.show()

    def _rebuild(self) -> None:
        while self._root.count():
            item = self._root.takeAt(0)
            widget = item.widget()
            if widget is not None:
                # 先立即摘除视觉再延迟销毁：deleteLater 要等一轮事件循环，
                # 期间旧件仍参与绘制（轮询刷名单/展开重排时会与新建行
                # 同帧重叠成「鬼影」）
                widget.hide()
                widget.deleteLater()
        if not self._rows:
            state = _make_label(
                _tr("PluginOverlay", "暂无旁观者"), _C_SINCE)
            state.setAlignment(Qt.AlignmentFlag.AlignCenter)
            state.setStyleSheet("padding: 7px 4px;")
            self._root_add(state)
        else:
            shown = (self._rows if self._expanded
                     or len(self._rows) <= _PREVIEW_ROWS
                     else self._rows[:_PREVIEW_ROWS])
            holder = QWidget()
            holder.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            column = QVBoxLayout(holder)
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(0)
            for name, title, minutes, color in shown:
                column.addWidget(self._make_row(name, title, minutes, color))
            if len(self._rows) > _PREVIEW_ROWS:
                column.addWidget(self._make_expand_loader())
            if holder.sizeHint().height() > _MAX_LIST_H:
                scroll = QScrollArea()
                scroll.setWidgetResizable(True)
                scroll.setWidget(holder)
                scroll.setFixedHeight(_MAX_LIST_H)
                scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                scroll.setFrameShape(QFrame.Shape.NoFrame)
                scroll.setStyleSheet(
                    "QScrollArea { background: transparent; border: none; }")
                self._root_add(scroll)
            else:
                self._root_add(holder)
            # 脚注：横分割线 + 深灰小字（雷网 .live_viewers_foot）
            separator = QFrame()
            separator.setFixedHeight(1)
            separator.setStyleSheet(
                f"background-color: {_C_SEP.name()}; border: none;")
            footnote = _make_label(
                _tr("PluginOverlay", "可以在插件设置中关闭旁观功能"), _C_FOOT)
            self._root_add(separator)
            self._root_add(footnote)
        self.adjustSize()
        if self.isVisible():
            self.reposition()

    def _make_row(self, name: str, title: str, minutes: int,
                  color: str = "") -> QWidget:
        row = QWidget()
        row.setMinimumHeight(_ROW_H)
        row.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        name_label = _make_label(name, _C_NAME)
        metrics = QFontMetrics(name_label.font())
        if metrics.horizontalAdvance(name) > _NAME_MAX_W:
            name_label.setText(metrics.elidedText(
                name, Qt.TextElideMode.ElideRight, _NAME_MAX_W))
            name_label.setToolTip(name)
        layout.addWidget(name_label, 0, Qt.AlignmentFlag.AlignVCenter)
        if title:
            # 军衔按雷网标准色渲染（2026-12-13 张老师需求）：服务端
            # TITLE_COLORS 口径（总司令金 #fdc61a / 元帅 #e6db74 / 将官橙
            # #f79646 / 校官深橙 #e26b0a / 尉官绿 #9bbb59 / 士官亮灰
            # #b1b1a4 / 士兵灰 #939387 / 预备役深灰 #636359）；色值非法或
            # 缺省（旧服务器/旧插件）回落亮灰
            title_color = QColor(color)
            if not title_color.isValid():
                title_color = QColor(_C_TITLE)
            layout.addWidget(_make_label(title, title_color), 0,
                             Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)
        layout.addWidget(_make_label(_format_since(minutes), _C_SINCE), 0,
                         Qt.AlignmentFlag.AlignVCenter)
        return row

    def _make_expand_loader(self) -> QWidget:
        """雷网 .more_loader：默认「···」三点按钮，点击展开全部，再点收起。"""
        wrapper = QWidget()
        wrapper.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 5, 0, 1)
        button = QPushButton()
        button.setFlat(True)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setText(_tr("PluginOverlay", "收起") if self._expanded else "···")
        # 两分支各自字面量调用（条件表达式里的串 lupdate 抽不出来）
        if self._expanded:
            button.setToolTip(_tr("PluginOverlay", "收起旁观者列表"))
        else:
            button.setToolTip(_tr("PluginOverlay", "显示全部旁观者"))
        button.setStyleSheet(
            "QPushButton {"
            " color: #939387;"
            " font-size: 12px;"
            " border: none;"
            " padding: 2px 10px;"
            " border-radius: 3px;"
            " background: transparent;"
            "}"
            "QPushButton:hover { background-color: rgba(255,255,255,0.08); }")
        button.clicked.connect(self._toggle_expanded)
        layout.addWidget(button, 0, Qt.AlignmentFlag.AlignHCenter)
        return wrapper

    def _toggle_expanded(self) -> None:
        self._expanded = not self._expanded
        self._rebuild()
        self.reposition()

    # ── 定位与显隐 ────────────────────────────────────────────
    def reposition(self) -> None:
        """贴徽标上方 6px、水平居中对齐（雷网同款），出界平移钳制。"""
        if self._badge is None:
            return
        geometry = self._badge.geometry()
        x = geometry.center().x() - self.width() // 2
        parent = self.parentWidget()
        if parent is not None:
            x = max(_EDGE, min(x, parent.width() - self.width() - _EDGE))
            y = geometry.top() - self.height() - _POPOVER_GAP
            y = max(_EDGE, y)
            self.move(x, y)
        self.raise_()

    def enterEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        # 鼠标从徽标移进气泡：取消徽标侧的 150ms 延迟收起
        self._badge.cancel_leave()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        self._badge.schedule_leave()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(_C_BORDER, 1.0))
        painter.setBrush(_C_CARD_BG)
        painter.drawRoundedRect(rect, 5, 5)  # 雷网 border-radius: 5px


class WatchersBadge(QWidget):
    """雷网旁观徽标复刻：1px 描边圆角矩形 + 脉冲绿点 +「N人正在旁观」。"""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._popover: WatchersPopover | None = None
        self._leave_timer = QTimer(self)
        self._leave_timer.setSingleShot(True)
        self._leave_timer.setInterval(_HOVER_LEAVE_MS)
        self._leave_timer.timeout.connect(self._on_leave_timeout)
        self._auto_timer = QTimer(self)
        self._auto_timer.setSingleShot(True)
        self._auto_timer.timeout.connect(self.hide)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 4, 10, 4)  # 雷网 padding: 4px 10px
        layout.setSpacing(6)                     # 雷网 gap: 6px
        self._dot = _PulseDot()
        self._label = _make_label("", _C_BADGE_TEXT)
        layout.addWidget(self._dot, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self._label, 0, Qt.AlignmentFlag.AlignVCenter)

    # ── 数据 ──────────────────────────────────────────────────
    def set_count(self, count: int) -> None:
        self._label.setText(_fmt(
            _tr("PluginOverlay", "%1 人正在旁观"), count))
        self.adjustSize()

    def set_auto_hide(self, msec: int) -> None:
        self._auto_timer.stop()
        if msec and msec > 0:
            self._auto_timer.start(int(msec))

    def popover(self) -> WatchersPopover:
        if self._popover is None:
            self._popover = WatchersPopover(self.parentWidget(), self)
        return self._popover

    # ── hover 交互（150ms 延迟收起，跨进气泡即取消）─────────────
    def enterEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        self._leave_timer.stop()
        popover = self.popover()
        popover.reposition()
        popover.show()
        popover.raise_()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        self.schedule_leave()
        super().leaveEvent(event)

    def schedule_leave(self) -> None:
        self._leave_timer.start()

    def cancel_leave(self) -> None:
        self._leave_timer.stop()

    def _on_leave_timeout(self) -> None:
        if self._popover is not None:
            self._popover.hide()

    def hide_popover(self) -> None:
        self._leave_timer.stop()
        if self._popover is not None:
            self._popover.hide()

    # ── 显隐/移动钩子 ──────────────────────────────────────────
    def showEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        self._dot.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        self._dot.stop()
        self._auto_timer.stop()
        self.hide_popover()
        super().hideEvent(event)

    def moveEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        # 徽标贴角重定位（ui resize）时气泡同步贴位；窗口整体移动时
        # 气泡与徽标同为 ui 的 child，随父容器自动跟随，无需处理。
        if self._popover is not None and self._popover.isVisible():
            self._popover.reposition()
        super().moveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(_C_BORDER, 1.0))
        painter.setBrush(_C_CARD_BG)
        painter.drawRoundedRect(rect, 4, 4)  # 雷网 border-radius: 4px


class PluginOverlayHost(QObject):
    """游戏主控件右下角的插件浮层宿主（单例挂在 ui 上）。"""

    MARGIN = 10  # 距右/下边缘像素（对齐雷网 right/bottom: 10px）

    def __init__(self, parent_widget) -> None:
        super().__init__(parent_widget)
        self._parent = parent_widget
        self._labels: dict[str, QLabel] = {}       # v1 通用浮层
        self._timers: dict[str, QTimer] = {}
        self._badges: dict[str, WatchersBadge] = {}  # v2 旁观徽标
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
        payload = _parse_watchers_payload(tooltip)
        if payload is not None:
            self._apply_watchers(ch, payload, visible, msec)
        else:
            self._apply_plain(ch, text, tooltip, visible, msec)

    # ── v2：雷网复刻徽标 + 名单气泡 ────────────────────────────
    def _apply_watchers(self, ch: str, payload: dict,
                        visible: bool, msec: int) -> None:
        badge = self._badges.get(ch)
        if badge is None:
            badge = WatchersBadge(self._parent)
            self._badges[ch] = badge
        if not visible:
            badge.hide()  # hideEvent 连带收起气泡
            return
        badge.set_count(payload["count"])
        badge.popover().set_rows(payload["rows"])
        badge.set_auto_hide(msec)
        badge.setVisible(True)
        badge.raise_()
        self._reposition(badge)
        if badge.popover().isVisible():
            badge.popover().reposition()

    # ── v1：通用 QLabel + 原生 tooltip（原行为保留） ────────────
    def _apply_plain(self, ch: str, text: str, tooltip: str,
                     visible: bool, msec: int) -> None:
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
    def _reposition(self, widget: QWidget) -> None:
        pw, ph = self._parent.width(), self._parent.height()
        lw, lh = widget.width(), widget.height()
        widget.move(max(0, pw - lw - self.MARGIN),
                    max(0, ph - lh - self.MARGIN))

    def _reposition_all(self) -> None:
        for label in self._labels.values():
            if label.isVisible():
                self._reposition(label)
        for badge in self._badges.values():
            if badge.isVisible():
                self._reposition(badge)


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
