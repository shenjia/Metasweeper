"""
SaoleiWang 本地纪录纯函数测试（records.py，无 PySide6 / plugin_sdk 依赖）

关键回归保护：STNB 化简式必须与雷网 replay-core.ts 的原式在胜局
（完成度=1）时逐值恒等——公式漂移会让本地「纪录判定」与雷网排行失配。
"""
from __future__ import annotations

import importlib.util
import math
from pathlib import Path

_RECORDS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "plugins" / "SaoleiWang" / "records.py"
)

_spec = importlib.util.spec_from_file_location("saoleiwang_records", _RECORDS_PATH)
records = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(records)


# ---------------------------------------------------------------------
# 维度公式
# ---------------------------------------------------------------------

class TestCalc:
    def test_3bvs(self):
        assert records.calc_3bvs(100, 50) == 2.0
        assert records.calc_3bvs(100, 0) == 0.0  # 除零保护
        assert abs(records.calc_3bvs(87, 29.0) - 3.0) < 1e-9

    def test_stnb_matches_saoleiwang_formula(self):
        """化简式 vs 雷网原式（胜局 solved=3BV → est=t，sqrt(1)=1）逐值恒等。"""
        for level in (3, 4, 5):
            for bv, t in [(100, 50.0), (87, 29.0), (200, 120.5), (2, 3.4)]:
                # 雷网原式（replay-core.ts statsRows 的逐行翻译）
                ln = {3: 1, 4: 2, 5: 3}[level]
                cc = 73.5 * ln * ln - 94.5 * ln + 57
                est = t * (bv / bv)          # 完整局：est = t
                qg = est ** 1.7 / bv
                expected = (cc / qg) * math.sqrt(bv / bv)
                assert abs(records.calc_stnb(bv, t, level) - expected) < 1e-9, (
                    f"level={level} bv={bv} t={t}")

    def test_stnb_guards(self):
        assert records.calc_stnb(100, 50, 6) == 0.0  # 自定义难度不在档
        assert records.calc_stnb(100, 0, 5) == 0.0   # 零用时
        assert records.calc_stnb(0, 50, 5) == 0.0    # 零BV

    def test_stnb_monotonic_in_time(self):
        """用时越短 STNB 越高（同 BV 同级别）——纪录判定依赖单调性。"""
        s = [records.calc_stnb(100, t, 5) for t in (80, 60, 45, 30)]
        assert s == sorted(s)  # t 递减 → STNB 递增（升序）


# ---------------------------------------------------------------------
# v3 解析 / v2 迁移
# ---------------------------------------------------------------------

class TestParseV3:
    def test_roundtrip_shape(self):
        levels = {"exp": {"100": {"time": 50.0, "3bvs": 2.0, "stnb": 56.3}}}
        out = records.parse_records_v3(levels)
        assert out == {"exp": {"100": {"time": 50.0, "3bvs": 2.0, "stnb": 56.3}}}

    def test_drops_bad_entries(self):
        levels = {
            "exp": {
                "100": {"time": 50.0, "3bvs": 2.0},        # 缺 stnb
                "101": {"time": "x", "3bvs": 2, "stnb": 1},  # 非数值
                "102": "not-a-dict",                        # 非法结构
            },
            "custom-lk": {"1": {"time": 1, "3bvs": 1, "stnb": 1}},  # 未知桶保留（不丢数据）
        }
        out = records.parse_records_v3(levels)
        assert "100" not in out["exp"]
        assert "101" not in out["exp"]
        assert "102" not in out["exp"]
        assert "1" in out["custom-lk"]


class TestMigrateV2:
    def test_derived_values_exact(self):
        """v2 → v3 反算：3bvs = bv/time、stnb 由公式精确成立（同一局派生值）。"""
        out = records.migrate_records_v2({"beg": {"2": 10.0}})
        rec = out["beg"]["2"]
        assert rec["time"] == 10.0
        assert abs(rec["3bvs"] - 0.2) < 1e-12
        assert abs(rec["stnb"] - records.calc_stnb(2, 10.0, 3)) < 1e-12

    def test_multi_levels_and_bad_keys(self):
        out = records.migrate_records_v2({
            "beg": {"2": 10.0}, "int": {"40": 100}, "exp": {"99": 40.5},
            "unknown": {"5": 10},  # 未知 level_key 丢弃
        })
        assert set(out) == {"beg", "int", "exp"}
        assert out["exp"]["99"]["time"] == 40.5
        assert out["int"]["40"]["3bvs"] == records.calc_3bvs(40, 100)

    def test_version_constant(self):
        assert records.RECORDS_VERSION == 3
