"""插件浮层 v2 结构化 tooltip 载荷解析测试（纯函数，无需 QApplication）。

_parse_watchers_payload 是浮层渲染的唯一入口守卫：合法载荷 → 结构化行
（2026-12-13 v2 含军衔色 c），任何必填字段脏数据整体判废回落纯文本路径，
可选的 c（军衔色）脏数据按缺省处理不判废——军衔色是渐进增强，旧服务器/
旧插件没有该字段，绝不能因它丢了整个名单。
"""
from __future__ import annotations

import json

from app.plugin_overlay import _parse_watchers_payload


def _payload(**overrides) -> str:
    base = {
        "kind": "watchers",
        "count": 2,
        "rows": [
            {"n": "张三", "t": "中将", "m": 12, "c": "#f79646"},
            {"n": "李四", "t": "少尉", "m": 3, "c": "#9bbb59"},
        ],
    }
    base.update(overrides)
    return json.dumps(base, ensure_ascii=False)


class TestParseWatchersPayload:
    def test_valid_with_colors(self):
        out = _parse_watchers_payload(_payload())
        assert out is not None
        assert out["count"] == 2
        assert out["rows"] == [
            ("张三", "中将", 12, "#f79646"),
            ("李四", "少尉", 3, "#9bbb59"),
        ]

    def test_color_optional(self):
        # 旧插件（无 c 字段）→ 色串为空串，行不判废
        out = _parse_watchers_payload(_payload(rows=[
            {"n": "张三", "t": "中将", "m": 12},
        ]))
        assert out is not None
        assert out["rows"] == [("张三", "中将", 12, "")]

    def test_color_dirty_not_fatal(self):
        # c 脏数据（非字符串）→ 按缺省处理，不整体判废
        out = _parse_watchers_payload(_payload(rows=[
            {"n": "张三", "t": "中将", "m": 12, "c": 123},
        ]))
        assert out is not None
        assert out["rows"] == [("张三", "中将", 12, "")]

    def test_missing_name_fatal(self):
        assert _parse_watchers_payload(_payload(rows=[
            {"t": "中将", "m": 12},
        ])) is None

    def test_bad_minutes_fatal(self):
        # m 负数/布尔/浮点都判废（绝半渲染）
        for bad in (-1, True, 1.5):
            assert _parse_watchers_payload(_payload(rows=[
                {"n": "张三", "t": "中将", "m": bad},
            ])) is None

    def test_non_dict_row_fatal(self):
        assert _parse_watchers_payload(_payload(rows=["张三"])) is None

    def test_wrong_kind_fatal(self):
        assert _parse_watchers_payload(_payload(kind="other")) is None

    def test_plain_text_falls_through(self):
        # 纯文本/非 JSON/损坏 JSON → None（走 v1 通用浮层路径）
        assert _parse_watchers_payload("第一行\n第二行") is None
        assert _parse_watchers_payload("") is None
        assert _parse_watchers_payload("{broken json") is None
