# -*- coding: utf-8 -*-
"""全局配置。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "数据" / "缓存"
OUT_DIR = ROOT / "输出"
REPORT_DIR = ROOT / "报告"
DASH_DIR = ROOT / "看板"
MODEL_DIR = ROOT / "模型"

for _d in (CACHE_DIR, OUT_DIR, REPORT_DIR, DASH_DIR, MODEL_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# 预测周期：未来 20 个交易日
HORIZON = 20

# 历史起始日（预留 250 日以上的特征预热窗口）
START_DATE = "2015-01-01"

# 股票池规模（按当日成交额取最活跃的一批，兼顾流动性与训练样本量）
A_UNIVERSE = 400
HK_UNIVERSE = 150

# 滚动外样本回测的起点（此前的数据只用于训练）
OOS_START = "2021-01-01"

# 训练/预测共用参数
LGB_CLF_PARAMS = dict(
    n_estimators=400,
    learning_rate=0.04,
    num_leaves=31,
    max_depth=-1,
    min_child_samples=100,
    subsample=0.8,
    subsample_freq=1,
    colsample_bytree=0.7,
    reg_alpha=0.5,
    reg_lambda=2.0,
    random_state=42,
    n_jobs=-1,
    verbose=-1,
)

LGB_REG_PARAMS = dict(LGB_CLF_PARAMS)
LGB_REG_PARAMS.update(dict(objective="regression_l1", n_estimators=500))

# 特征选择：只用训练期的重要性取前 K 个（0 表示全部使用）
SELECT_K = 40

MARKET_NAMES = {"A": "A股", "HK": "港股"}


def cache_path(market: str, symbol: str) -> Path:
    d = CACHE_DIR / market
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{symbol}.csv"
