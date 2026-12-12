"""
SaoleiWang - 本地纪录（纯函数，无 PySide6 / plugin_sdk 依赖，可独立测试）

本地纪录按「级别 + 3BV」分桶，每桶记三个维度（与雷网排行维度对齐）：
  · time  —— 用时（秒），越小越好
  · 3bvs  —— 3BV/s = 3BV ÷ 用时，越大越好
  · stnb  —— STNB 综合评分，越大越好

STNB 公式与雷网 replay-core.ts 逐项对齐（胜局完成度=1 时化简）：
  STNB = (73.5·L² − 94.5·L + 57) · 3BV / t^1.7
  L 为难度档：初级 1 / 中级 2 / 高级 3。

records.json 版本：
  v3 = {version: 3, levels: {level_key: {bv: {time, 3bvs, stnb}}}}
  v2 = {version: 2, levels: {level_key: {bv: 最快秒}}}（Time 单维度，
       迁移时反算 3bvs/stnb——同一局的派生值精确成立）
  v1 = {level: 最快秒}（已废弃，按 v3 重开）
"""
from __future__ import annotations

LEVEL_NAMES = {3: "初级", 4: "中级", 5: "高级"}
LEVEL_KEYS = {3: "beg", 4: "int", 5: "exp"}

# STNB 难度档（雷网 StatsRowSource.ln 口径）
LEVEL_LN = {3: 1, 4: 2, 5: 3}

RECORDS_VERSION = 3


def calc_3bvs(bv: int, rtime: float) -> float:
    """3BV/s = 3BV ÷ 用时（雷网排行维度）。"""
    return bv / rtime if rtime > 0 else 0.0


def calc_stnb(bv: int, rtime: float, level: int) -> float:
    """STNB 综合评分（雷网 replay-core.ts 胜局口径的化简式）。"""
    ln = LEVEL_LN.get(level)
    if ln is None or rtime <= 0 or bv <= 0:
        return 0.0
    cc = 73.5 * ln * ln - 94.5 * ln + 57
    return cc * bv / (rtime ** 1.7)


def parse_records_v3(levels: dict) -> dict[str, dict[str, dict[str, float]]]:
    """校验并归一 v3 纪录数据（levels: {lk: {bv: {time,3bvs,stnb}}}）。"""
    out: dict[str, dict[str, dict[str, float]]] = {}
    for lk, bv_map in levels.items():
        if not isinstance(bv_map, dict):
            continue
        bucket: dict[str, dict[str, float]] = {}
        for bv, rec in bv_map.items():
            if not isinstance(rec, dict):
                continue
            try:
                bucket[str(bv)] = {
                    "time": float(rec["time"]),
                    "3bvs": float(rec["3bvs"]),
                    "stnb": float(rec["stnb"]),
                }
            except (KeyError, TypeError, ValueError):
                continue
        out[str(lk)] = bucket
    return out


def migrate_records_v2(levels: dict) -> dict[str, dict[str, dict[str, float]]]:
    """v2 {lk: {bv: 最快秒}} → v3 三维度（3bvs/stnb 由该局精确反算）。"""
    level_from_key = {v: k for k, v in LEVEL_KEYS.items()}
    out: dict[str, dict[str, dict[str, float]]] = {}
    for lk, bv_map in levels.items():
        if not isinstance(bv_map, dict):
            continue
        level = level_from_key.get(str(lk))
        if level is None:
            continue
        bucket: dict[str, dict[str, dict[str, float]]] = {}
        for bv, t in bv_map.items():
            if not isinstance(t, (int, float)):
                continue
            try:
                bv_i, t_f = int(bv), float(t)
            except (TypeError, ValueError):
                continue
            bucket[str(bv_i)] = {
                "time": t_f,
                "3bvs": calc_3bvs(bv_i, t_f),
                "stnb": calc_stnb(bv_i, t_f, level),
            }
        out[str(lk)] = bucket
    return out
