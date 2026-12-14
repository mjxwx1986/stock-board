# -*- coding: utf-8 -*-
"""盘中「启动潜力榜」：现价可买（五档有卖单）的票，按资金吸筹/位置/涨幅/量能/质地打分。

数据源（2026-11 实测）：
- 腾讯 qt.gtimg.cn 批量快照：现价、涨跌幅、量比、换手、PE、总市值、买卖五档、涨跌停价
- 同花顺 stock_fund_flow_individual("即时")：今日主力流入/流出/净额/净占比
- 本地日线缓存（2018 起）：60 日涨幅、年内涨幅、250 日位置、量能

用法：
  python3 src/live_rank.py            # 算一遍，写 看板/直播/
  python3 src/live_rank.py --publish  # 算完顺手推到 GitHub Pages 的 live/ 目录
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import DASH_DIR, ROOT, cache_path  # noqa: E402

OUT = DASH_DIR / "直播"
OUT.mkdir(parents=True, exist_ok=True)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
TENCENT = "https://qt.gtimg.cn/q="
THS_HEAD = {"User-Agent": UA, "Referer": "https://q.10jqka.com.cn/"}


def _num(x, default=0.0):
    try:
        v = float(x)
        return v if np.isfinite(v) else default
    except Exception:
        return default


# ---------------------------------------------------------------- 股票池
def load_pool(max_n: int = 400, market: str = "A") -> pd.DataFrame:
    """优先拿当日活跃池（新浪列表），失败就退回最近一期预测 CSV 的标的。"""
    try:
        from data import get_universe

        uni = get_universe(market, n=max_n)
        return uni[["symbol", "name", "amount", "price"]].copy()
    except Exception as exc:  # noqa: BLE001
        print(f"[池子] 新浪列表不可用（{type(exc).__name__}），退回最近预测 CSV")
        csvs = sorted((ROOT / "输出" / "预测").glob(f"预测_{market}_*.csv"))
        if not csvs:
            raise
        df = pd.read_csv(csvs[-1], dtype=str)
        sym_col = "symbol" if "symbol" in df.columns else df.columns[0]
        name_col = next((c for c in df.columns if c in ("name", "名称")), sym_col)
        out = pd.DataFrame({"symbol": df[sym_col].astype(str), "name": df[name_col]})
        out["amount"] = np.nan
        out["price"] = np.nan
        return out.head(max_n)


def ak_code(sym: str, market: str = "A") -> str:
    if market == "HK":
        return "hk" + sym          # 腾讯港股：hk00700
    return ("sh" if (sym[0] in "65" or sym.startswith("900")) else "sz") + sym


# ---------------------------------------------------------------- 腾讯快照
def tencent_quotes(symbols: list[str], market: str = "A") -> dict[str, dict]:
    """批量拿快照 + 五档。每批 60 只，失败重试一次。"""
    out: dict[str, dict] = {}
    for i in range(0, len(symbols), 60):
        batch = symbols[i:i + 60]
        codes = ",".join(ak_code(s, market) for s in batch)
        for attempt in range(2):
            try:
                r = requests.get(TENCENT + codes, timeout=10,
                                 headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"})
                r.encoding = "gbk"
                for line in r.text.split(";"):
                    if "=" not in line or '"' not in line:
                        continue
                    body = line.split("=", 1)[1].strip().strip('"')
                    f = body.split("~")
                    if len(f) < 50 or not f[2]:
                        continue
                    sym = f[2]
                    out[sym] = {
                        "name": f[1],
                        "price": _num(f[3]),
                        "prev_close": _num(f[4]),
                        "open": _num(f[5]),
                        "volume_lots": _num(f[6]),
                        "bid1": _num(f[9]), "bid1_vol": _num(f[10]),
                        "ask1": _num(f[19]), "ask1_vol": _num(f[20]),
                        "ask_vol_5": sum(_num(f[k]) for k in (20, 22, 24, 26, 28)),
                        "asks": [{"p": _num(f[19 + 2 * k]), "v": _num(f[20 + 2 * k])} for k in range(5)],
                        "bids": [{"p": _num(f[9 + 2 * k]), "v": _num(f[10 + 2 * k])} for k in range(5)],
                        "ts": f[30],
                        "pct": _num(f[32]),
                        "high": _num(f[33]), "low": _num(f[34]),
                        "turnover": _num(f[38]),
                        "pe": _num(f[39]),
                        "amplitude": _num(f[43]),
                        "float_cap_yi": _num(f[44]),
                        "total_cap_yi": _num(f[45]),
                        "limit_up": _num(f[47]),
                        "limit_down": _num(f[48]),
                        "volume_ratio": _num(f[49]),
                    }
                    if market == "HK":
                        # 港股该接口：无五档、无换手率、无量比、无涨跌停
                        d = out[sym]
                        d["asks"] = [{"p": np.nan, "v": 0} for _ in range(5)]
                        d["bids"] = [{"p": np.nan, "v": 0} for _ in range(5)]
                        d["ask1"] = d["bid1"] = np.nan
                        d["ask1_vol"] = d["bid1_vol"] = 0
                        d["turnover"] = np.nan
                        d["volume_ratio"] = np.nan
                        d["limit_up"] = d["limit_down"] = None
                break
            except Exception as exc:  # noqa: BLE001
                if attempt:
                    print(f"[腾讯] 批次 {i} 失败：{type(exc).__name__}")
                time.sleep(1.5)
    return out


# ---------------------------------------------------------------- 同花顺资金流
_UNIT = {"亿": 1e8, "万": 1e4}


def _money(s) -> float:
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip().replace(",", "")
    m = re.match(r"^(-?\d+(?:\.\d+)?)(亿|万)?$", s)
    if not m:
        return 0.0
    return float(m.group(1)) * _UNIT.get(m.group(2), 1.0)


def fund_flow() -> pd.DataFrame:
    """今日主力净额（全 A）。同花顺口径，实测 20 秒左右。"""
    try:
        import akshare as ak

        df = ak.stock_fund_flow_individual(symbol="即时")
    except Exception as exc:  # noqa: BLE001
        print(f"[资金流] 同花顺不可用：{type(exc).__name__}")
        return pd.DataFrame(columns=["symbol", "net_yi", "net_ratio", "turnover_ths"])
    df = df.rename(columns={"股票代码": "symbol"})
    df["symbol"] = df["symbol"].astype(str).str.zfill(6)
    df["net_yi"] = df["净额"].map(_money) / 1e8
    df["flow_yi"] = df["成交额"].map(_money) / 1e8
    df["net_ratio"] = np.where(df["flow_yi"] > 0, df["net_yi"] / df["flow_yi"] * 100, np.nan)
    df["turnover_ths"] = df["换手率"].astype(str).str.rstrip("%").map(_num)
    return df[["symbol", "net_yi", "net_ratio", "turnover_ths"]]



IND_MAP = ROOT / "数据" / "行业映射.csv"
_IND = None


def industry_map() -> pd.DataFrame:
    """行业 / 两融 映射（东财 F10 落盘，3 天刷新）。缺失返回空表。"""
    global _IND
    if _IND is not None:
        return _IND
    cols = ["symbol", "industry", "margin"]
    if not IND_MAP.exists():
        _IND = pd.DataFrame(columns=cols)
        return _IND
    try:
        d = pd.read_csv(IND_MAP, dtype={"symbol": str})
        d["symbol"] = d["symbol"].astype(str).str.zfill(6)
        _IND = d[[c for c in cols if c in d.columns]].copy()
    except Exception:
        _IND = pd.DataFrame(columns=cols)
    return _IND


FLOW_HIST = ROOT / "数据" / "资金流历史.csv"
FLOW_WORD = "今日"      # 资金流口径词：今日 / 上一交易日


def flow_fallback() -> pd.DataFrame:
    """同花顺即时接口挂掉时，退回最近一个有数据交易日的收盘主力净额。"""
    if not FLOW_HIST.exists():
        return pd.DataFrame(columns=["symbol", "net_yi", "net_ratio", "turnover_ths"])
    try:
        old = pd.read_csv(FLOW_HIST, dtype={"symbol": str})
        old = old.dropna(subset=["net_yi"])
        if not len(old):
            return pd.DataFrame(columns=["symbol", "net_yi", "net_ratio", "turnover_ths"])
        last = old["date"].max()
        d = old[old["date"] == last][["symbol", "net_yi"]].copy()
        d["net_ratio"] = np.nan
        d["turnover_ths"] = np.nan
        print(f"[资金流] 即时接口不可用，回退 {last} 收盘口径（{len(d)} 只）")
        return d
    except Exception as exc:  # noqa: BLE001
        print(f"[资金流] 回退失败：{type(exc).__name__}")
        return pd.DataFrame(columns=["symbol", "net_yi", "net_ratio", "turnover_ths"])


def record_flow(ff: pd.DataFrame, trade_date: str) -> pd.DataFrame:
    """把当日主力净额落盘累积，供 5 日 / 10 日口径使用（东财历史接口不可用时靠它攒）。"""
    if not len(ff):
        return pd.DataFrame()
    new = ff[["symbol", "net_yi"]].copy()
    new["date"] = trade_date
    if FLOW_HIST.exists():
        old = pd.read_csv(FLOW_HIST, dtype={"symbol": str})
        old = old[old["date"] != trade_date]
    else:
        old = pd.DataFrame(columns=["symbol", "date", "net_yi"])
    hist = pd.concat([old, new], ignore_index=True)
    hist.to_csv(FLOW_HIST, index=False, encoding="utf-8")
    # 汇总最近 5 / 10 个交易日
    dates = sorted(hist["date"].unique())[-10:]
    agg = hist[hist["date"].isin(dates)].groupby("symbol")["net_yi"]
    out = pd.DataFrame({
        "sum5": hist[hist["date"].isin(dates[-5:])].groupby("symbol")["net_yi"].sum(),
        "sum10": agg.sum(),
        "days5": hist[hist["date"].isin(dates[-5:])].groupby("symbol")["net_yi"].count(),
    })
    out.index.name = "symbol"
    return out.reset_index()


# ---------------------------------------------------------------- 本地日线
LIVE_STATS = ROOT / "数据" / "live_stats.csv"    # 逐股日线的聚合快照（云端/Actions 无缓存时用）


def daily_stats(symbols: list[str], market: str = "A") -> pd.DataFrame:
    rows = []
    today = pd.Timestamp(datetime.today().strftime("%Y-%m-%d"))
    for s in symbols:
        p = cache_path(market, s)
        if not p.exists():
            continue
        try:
            df = pd.read_csv(p, usecols=["date", "high", "low", "close", "volume"])
        except Exception:  # noqa: BLE001
            continue
        if len(df) < 60:
            continue
        df["date"] = pd.to_datetime(df["date"])
        df = df[df["date"] < today]  # 只用今天之前，算"未启动"基准
        if len(df) < 60:
            continue
        c = df["close"].to_numpy(float)
        close = c[-1]
        hi250 = df["high"].tail(250).max()
        lo250 = df["low"].tail(250).min()
        pos250 = (close - lo250) / (hi250 - lo250) * 100 if hi250 > lo250 else 50.0
        r60 = (close / c[-61] - 1) * 100 if len(c) > 60 else np.nan
        ytd = df[df["date"] >= pd.Timestamp(f"{today.year}-01-01")]
        ytd_base = ytd["close"].iloc[0] if len(ytd) else c[-200 if len(c) > 200 else 0]
        ytd_pct = (close / ytd_base - 1) * 100 if ytd_base else np.nan
        rows.append({
            "symbol": s, "hist_rows": len(df),
            "pos250": pos250, "r60": r60, "ytd": ytd_pct,
            "vol20": df["volume"].tail(20).mean(),
        })
    out = pd.DataFrame(rows)
    # 云端无逐股日线缓存时（GitHub Actions 跑盘中榜），退回每日生成的聚合快照
    if LIVE_STATS.exists():
        got = set(out["symbol"]) if len(out) else set()
        miss = [s for s in symbols if s not in got]
        if miss:
            try:
                agg = pd.read_csv(LIVE_STATS, dtype={"symbol": str})
                agg["symbol"] = agg["symbol"].astype(str).str.zfill(5 if market == "HK" else 6)
                if "market" in agg.columns:
                    agg = agg[agg["market"] == market]
                agg = agg.drop_duplicates(subset="symbol", keep="last")
                agg = agg[agg["symbol"].isin(miss)]
                if len(agg):
                    cols = ["symbol", "hist_rows", "pos250", "r60", "ytd", "vol20"]
                    out = pd.concat([out, agg[[c for c in cols if c in agg.columns]]],
                                    ignore_index=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[日线] 聚合快照读取失败：{type(exc).__name__}")
    return out


# ---------------------------------------------------------------- 打分
W = {"fund": 44, "pos": 23, "flat": 18, "vol": 12, "quality": 10}


def _score_fund(net_ratio: float, sum5=float("nan"), sum10=float("nan"), days5=0, net_yi=None) -> tuple[float, str]:
    if (net_ratio is None or not np.isfinite(net_ratio)) and net_yi is not None and np.isfinite(net_yi):
        # 净占比缺失（回退口径）时按主力净额绝对值分档
        a = abs(net_yi)
        if net_yi <= 0:
            base, note = 0.0, f"{FLOW_WORD}主力净流出"
        elif a >= 2:
            base, note = W["fund"], f"{FLOW_WORD}主力净额 +{net_yi:.2f} 亿（净占比缺失，按净额分档）"
        elif a >= 1:
            base, note = W["fund"] * 0.85, f"{FLOW_WORD}主力净额 +{net_yi:.2f} 亿"
        elif a >= 0.5:
            base, note = W["fund"] * 0.7, f"{FLOW_WORD}主力净额 +{net_yi:.2f} 亿"
        elif a >= 0.2:
            base, note = W["fund"] * 0.55, f"{FLOW_WORD}主力净额 +{net_yi:.2f} 亿"
        else:
            base, note = W["fund"] * 0.35, f"{FLOW_WORD}主力净额 +{net_yi:.2f} 亿（量小）"
        return base, note
    if not np.isfinite(net_ratio) or net_ratio <= 0:
        base, note = 0.0, f"{FLOW_WORD}主力净流出"
    elif net_ratio >= 5:
        base, note = W["fund"], f"{FLOW_WORD}主力净占比 ≥5%（强吸筹）"
    elif net_ratio >= 3:
        base, note = W["fund"] * 0.8, f"{FLOW_WORD}主力净占比 3%~5%"
    elif net_ratio >= 1:
        base, note = W["fund"] * 0.55, f"{FLOW_WORD}主力净占比 1%~3%"
    else:
        base, note = W["fund"] * 0.3, "今日主力微净流入（<1%）"
    if days5 and days5 >= 5 and np.isfinite(sum5 or float("nan")):
        if sum5 > 0:
            note += f"；5 日主力累计净流入 {sum5:+.2f} 亿"
        else:
            base *= 0.5
            note += f"；5 日主力累计净流出 {sum5:+.2f} 亿（扣分）"
    elif days5 and days5 < 5:
        note += f"；5 日口径积累中（已 {int(days5)} 天）"
    return base, note


def _score_pos(pos250: float) -> tuple[float, str]:
    if not np.isfinite(pos250):
        return W["pos"] * 0.5, "位置数据不足"
    if pos250 <= 20:
        return W["pos"], "250 日低位（分位 ≤20%）"
    if pos250 <= 40:
        return W["pos"] * 0.7, "250 日偏低（分位 20%~40%）"
    if pos250 <= 60:
        return W["pos"] * 0.4, "250 日中位（40%~60%）"
    return W["pos"] * 0.15, "250 日高位（>60%）"


def _score_flat(pct: float, r60: float) -> tuple[float, str]:
    base = 0.0
    if abs(pct) <= 2:
        base = 1.0
    elif abs(pct) <= 4:
        base = 0.66
    elif abs(pct) <= 6:
        base = 0.33
    note = f"今日 {pct:+.2f}%"
    if np.isfinite(r60) and r60 > 30:
        base *= 0.5
        note += f"、60 日已涨 {r60:.1f}%（追高扣分）"
    return W["flat"] * base, note


def _score_vol(vr: float) -> tuple[float, str]:
    if not np.isfinite(vr) or vr <= 0:
        return W["vol"] * 0.4, "量比缺失"
    if 1.0 <= vr <= 2.0:
        return W["vol"], f"量比 {vr:.2f}（温和放量）"
    if vr < 0.6:
        return W["vol"] * 0.3, f"量比 {vr:.2f}（明显缩量）"
    if vr < 1.0:
        return W["vol"] * 0.7, f"量比 {vr:.2f}"
    if vr <= 3.0:
        return W["vol"] * 0.7, f"量比 {vr:.2f}"
    return W["vol"] * 0.2, f"量比 {vr:.2f}（放量过猛）"


def _score_quality(cap_yi: float, pe: float) -> tuple[float, str]:
    pts, note = 0.0, []
    if 40 <= cap_yi <= 800:
        pts += W["quality"] / 2
        note.append(f"市值 {cap_yi:.0f} 亿")
    elif cap_yi > 0:
        note.append(f"市值 {cap_yi:.0f} 亿（不在 40~800 亿）")
    if 0 < pe <= 40:
        pts += W["quality"] / 2
        note.append(f"PE {pe:.1f}")
    elif pe > 0:
        note.append(f"PE {pe:.1f}（偏高）")
    return pts, "、".join(note)


def score_one(row) -> dict:
    s_f, n_f = _score_fund(row.get("net_ratio"), row.get("sum5", float("nan")),
                            row.get("sum10", float("nan")), row.get("days5", 0),
                            row.get("net_yi"))
    s_p, n_p = _score_pos(row["pos250"])
    s_a, n_a = _score_flat(row["pct"], row["r60"])
    s_v, n_v = _score_vol(row["volume_ratio"])
    s_q, n_q = _score_quality(row["total_cap_yi"], row["pe"])
    total = s_f + s_p + s_a + s_v + s_q
    wsum = sum(W.values())
    scaled = total / wsum * 100
    return {
        "score": round(scaled, 1),
        "why": [n_f, n_p, n_a, n_v, n_q],
        "parts": {"fund": round(s_f, 1), "pos": round(s_p, 1), "flat": round(s_a, 1),
                  "vol": round(s_v, 1), "quality": round(s_q, 1)},
    }


# ---------------------------------------------------------------- 风险清单
def risks_of(r: dict) -> list[str]:
    out = []
    parts = r.get("parts") or {}
    if (r.get("net_yi") or 0) <= 0:
        out.append(f"{FLOW_WORD}主力净流出 {abs(r.get('net_yi') or 0):.2f} 亿，资金端还没确认")
    p50 = r.get("pos250") or 0
    if p50 >= 60:
        out.append(f"位于 250 日 {p50:.0f}% 高位，一旦补跌回撤幅度大")
    if (r.get("pct") or 0) >= 5:
        out.append(f"当日已涨 {r['pct']:.2f}%，现价追高容易被套")
    if (r.get("volume_ratio") or 0) >= 3:
        out.append(f"量比 {r['volume_ratio']:.2f}，已属异动放量，不再是'还没启动'状态")
    if (r.get("bid1_vol") or 0) <= 0:
        out.append("买一无挂单，想立刻卖出只能往下挂")
    if (r.get("total_cap_yi") or 0) < 40:
        out.append(f"总市值 {(r.get('total_cap_yi') or 0):.0f} 亿偏小，波动与流动性差")
    if (r.get("pe") or 0) >= 60:
        out.append(f"PE {r['pe']:.1f} 偏高，估值没有安全垫")
    if (parts.get("fund") or 0) <= 0 and (parts.get("flat") or 0) <= 0:
        out.append("资金与'股价未动'两项都没分，属于纯位置型候选，胜率低")
    out.append("评分只是概率排序，不是买入信号；跌破 MA20 或止损位要离场")
    return out


# ---------------------------------------------------------------- 可买判断
def buyable(q: dict, now: datetime) -> tuple[bool, str]:
    ts = str(q.get("ts") or "").replace("/", "").replace(":", "").replace(" ", "")
    if q.get("m") == "HK":
        # 港股该接口不返回五档盘口，只能按现价参考
        if q["price"] <= 0:
            return False, "无成交价（停牌？）"
        if q["volume_lots"] <= 0:
            return False, "当日无成交"
        if ts[:8] and ts[:8] != now.strftime("%Y%m%d"):
            return False, "行情时间不是当天"
        if now.hour * 60 + now.minute < 9 * 60 + 30:
            return False, "未开盘"
        return True, "港股无五档盘口，按现价参考成交；实际以券商盘口为准"
    if q["price"] <= 0:
        return False, "无成交价（停牌？）"
    if q["volume_lots"] <= 0:
        return False, "当日无成交"
    if q["limit_up"] and q["price"] >= q["limit_up"] - 1e-6:
        return False, "已封涨停，买不到"
    if q["limit_down"] and q["price"] <= q["limit_down"] + 1e-6:
        return False, "已跌停"
    if q["ask1_vol"] <= 0:
        return False, "卖一无挂单"
    if q["ts"] and not q["ts"].startswith(now.strftime("%Y%m%d")):
        return False, "行情时间不是当天（停牌或数据滞后）"
    if now.hour * 60 + now.minute < 9 * 60 + 30:
        return False, "未开盘"
    note = f"卖一 {q['ask1']:.2f} × {int(q['ask1_vol'])} 手，现价可直接成交"
    if q['bid1_vol'] <= 0:
        note += "；买一无挂单，想立刻卖要挂低"
    return True, note


# ---------------------------------------------------------------- 主流程
def _scan(market: str, max_n: int, ff, flow_hist, now) -> list[dict]:
    pool = load_pool(max_n, market)
    want = 5 if market == "HK" else 6
    symbols = [x for x in pool["symbol"].astype(str).tolist() if len(x) == want]
    names = dict(zip(pool["symbol"].astype(str), pool["name"].astype(str)))

    q = tencent_quotes(symbols, market)
    ds = daily_stats(symbols, market)
    df = pd.DataFrame([{"symbol": k, **v} for k, v in q.items()])

    def _dedup(d):
        """右表按 symbol 去重，否则 merge 时一对多会把同一只票复制成多行（榜单出现重复卡片）"""
        if d is None or not len(d) or "symbol" not in d.columns:
            return d
        return d.drop_duplicates(subset="symbol", keep="last")

    if ff is not None and len(ff):
        df = df.merge(_dedup(ff), on="symbol", how="left")
    df = df.merge(_dedup(ds), on="symbol", how="left")
    if flow_hist is not None and len(flow_hist):
        df = df.merge(_dedup(flow_hist), on="symbol", how="left")
    for col in ("net_yi", "net_ratio", "sum5", "sum10"):
        if col not in df.columns:
            df[col] = np.nan
    if "days5" not in df.columns:
        df["days5"] = 0
    df["name"] = df["symbol"].map(names).fillna(df["name"])
    df["m"] = market
    if market == "A":
        ind = industry_map()
        if len(ind):
            df = df.merge(_dedup(ind), on="symbol", how="left")
        else:
            df["industry"], df["margin"] = "", np.nan

    df = df.drop_duplicates(subset="symbol", keep="first")   # 兜底：一行一只票

    recs = []
    for row in df.to_dict("records"):
        ok, note = buyable(row, now)
        sc = score_one(row)
        rec = {**row, "m": market, "buyable": ok, "buy_note": note, **sc}
        if market == "HK":
            rec["parts"]["vol"] = 0.0
            rec["score"] = round(sum(rec["parts"].values()) / sum(W.values()) * 100, 1)
            rec["why"] = ["港股没有主力资金流数据（资金项按 0 计）",
                          rec["why"][1], rec["why"][2],
                          "港股无量比数据（量能项按 0 计）",
                          rec["why"][4]]
        rec["industry"] = (str(row.get("industry")) if pd.notna(row.get("industry")) else "") if market == "A" else ""
        rec["margin"] = bool(row.get("margin") == 1) if market == "A" else False
        rec["lot_amount"] = round(float(rec.get("price") or 0) * 100 / 1e4, 2)
        rec["risks"] = risks_of(rec)
        recs.append(rec)
    return recs, len(symbols)


def run(max_n: int = 400, top: int = 60, hk_n: int = 150, hk_top: int = 40) -> dict:
    t0 = time.time()
    now = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8)))  # 固定北京时间，避免 Actions(UTC) 与容器时区不一致
    global FLOW_WORD
    ff = fund_flow()
    flow_src = "即时"
    if not len(ff):
        ff = flow_fallback()
        if len(ff):
            flow_src = "回退"
            FLOW_WORD = "上一交易日"
    flow_hist = record_flow(ff, datetime.today().strftime("%Y-%m-%d")) if flow_src == "即时" else pd.DataFrame()

    recs, n_a = _scan("A", max_n, ff, flow_hist, now)
    try:
        recs_hk, n_hk = _scan("HK", hk_n, None, None, now)
    except Exception as exc:  # noqa: BLE001
        print(f"[港股] 扫描失败：{type(exc).__name__}")
        recs_hk, n_hk = [], 0

    live = [r for r in recs if r["buyable"]]
    live.sort(key=lambda r: r["score"], reverse=True)
    live = live[:top]
    live_hk = [r for r in recs_hk if r["buyable"]]
    live_hk.sort(key=lambda r: r["score"], reverse=True)
    live_hk = live_hk[:hk_top]
    blocked = [r for r in recs if not r["buyable"]]

    keep = ("symbol", "m", "name", "price", "pct", "ask1", "ask1_vol", "bid1", "bid1_vol",
            "net_yi", "net_ratio", "volume_ratio", "turnover", "r60", "ytd", "pos250",
            "pe", "total_cap_yi", "limit_up", "limit_down", "buyable", "buy_note",
            "score", "parts", "why", "risks", "bids", "asks",
            "industry", "margin", "lot_amount")

    def slim(r):
        d = {k: r.get(k) for k in keep}
        for k in ("net_ratio", "r60", "ytd", "pos250", "net_yi", "pe", "turnover", "volume_ratio"):
            v = d.get(k)
            if v is None or (isinstance(v, float) and not np.isfinite(v)):
                d[k] = None
        return d

    payload = {
        "生成时间": now.strftime("%Y-%m-%d %H:%M:%S"),
        "池子": n_a,
        "抓到行情": len(recs),
        "可买": len(live),
        "剔除": len(blocked),
        "港股池": n_hk,
        "港股可买": len(live_hk),
        "资金流可用": bool(len(ff)) if hasattr(ff, "__len__") else False,
        "资金流口径": flow_src,
        "耗时秒": round(time.time() - t0, 1),
        "items": live,
        "items_hk": live_hk,
        "all": [slim(r) for r in recs] + [slim(r) for r in recs_hk],
    }
    return payload


# ---------------------------------------------------------------- 渲染
LIVE_JS = r"""/* ===== 浏览器直连盘中榜：不依赖云主机/CI，打开页面就用行情接口自己算 ===== */
(function(){
  var W={fund:44,pos:23,flat:18,vol:12,quality:10}, WSUM=107;
  var POOL=null, timer=null, busy=false, lastOK=null, fundMap=null;

  function isNum(v){ return typeof v==='number' && isFinite(v); }
  function fmt(v,d,u,alt){ return isNum(v) ? v.toFixed(d)+(u||'') : (alt||'—'); }
  function sfmt(v,d,u,alt){ return isNum(v) ? ((v>=0?'+':'')+v.toFixed(d)+(u||'')) : (alt||'—'); }
  function esc(s){ return String(s==null?'':s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];}); }
  function nowBJ(){
    var t=new Date(), u=t.getTime()+ (t.getTimezoneOffset()*60000) + 8*3600000;
    return new Date(u);
  }
  function inWindow(d){
    var day=d.getDay(); if(day===0||day===6) return false;
    var m=d.getHours()*60+d.getMinutes();
    return (m>=9*60+25 && m<=11*60+35) || (m>=12*60+55 && m<=15*60+5);
  }
  function hms(d){ function p(x){return (x<10?'0':'')+x;} return p(d.getHours())+':'+p(d.getMinutes())+':'+p(d.getSeconds()); }
  function tenc(sym){ return (('65'.indexOf(sym[0])>=0 || sym.slice(0,3)==='900') ? 'sh' : 'sz') + sym; }

  /* ---------- 评分（与 src/live_rank.py 同口径） ---------- */
  function scoreFund(net_ratio, net_yi){
    var base=0, note='';
    if(!isNum(net_ratio) && isNum(net_yi)){
      var a=Math.abs(net_yi);
      if(net_yi<=0){ base=0; note='主力净流出'; }
      else if(a>=2){ base=W.fund; note='主力净额 +'+net_yi.toFixed(2)+' 亿'; }
      else if(a>=1){ base=W.fund*0.85; note='主力净额 +'+net_yi.toFixed(2)+' 亿'; }
      else if(a>=0.5){ base=W.fund*0.7; note='主力净额 +'+net_yi.toFixed(2)+' 亿'; }
      else if(a>=0.2){ base=W.fund*0.55; note='主力净额 +'+net_yi.toFixed(2)+' 亿'; }
      else { base=W.fund*0.35; note='主力净额 +'+net_yi.toFixed(2)+' 亿（量小）'; }
      return [base,note];
    }
    if(!isNum(net_ratio) || net_ratio<=0){ base=0; note='主力净流出'; }
    else if(net_ratio>=5){ base=W.fund; note='主力净占比 ≥5%（强吸筹）'; }
    else if(net_ratio>=3){ base=W.fund*0.8; note='主力净占比 3%~5%'; }
    else if(net_ratio>=1){ base=W.fund*0.55; note='主力净占比 1%~3%'; }
    else { base=W.fund*0.3; note='今日主力微净流入（<1%）'; }
    return [base,note];
  }
  function scorePos(p){
    if(!isNum(p)) return [W.pos*0.5,'位置数据不足'];
    if(p<=20) return [W.pos,'250 日低位（分位 ≤20%）'];
    if(p<=40) return [W.pos*0.7,'250 日偏低（分位 20%~40%）'];
    if(p<=60) return [W.pos*0.4,'250 日中位（40%~60%）'];
    return [W.pos*0.15,'250 日高位（>60%）'];
  }
  function scoreFlat(pct,r60){
    var b=0, a=Math.abs(pct||0);
    if(!isNum(pct)) b=0; else if(a<=2) b=1; else if(a<=4) b=0.66; else if(a<=6) b=0.33;
    var note='今日 '+(isNum(pct)?((pct>=0?'+':'')+pct.toFixed(2)+'%'):'—');
    if(isNum(r60) && r60>30){ b*=0.5; note+='、60 日已涨 '+r60.toFixed(1)+'%（追高扣分）'; }
    return [W.flat*b,note];
  }
  function scoreVol(vr){
    if(!isNum(vr) || vr<=0) return [W.vol*0.4,'量比缺失'];
    if(vr>=1 && vr<=2) return [W.vol,'量比 '+vr.toFixed(2)+'（温和放量）'];
    if(vr<0.6) return [W.vol*0.3,'量比 '+vr.toFixed(2)+'（明显缩量）'];
    if(vr<1) return [W.vol*0.7,'量比 '+vr.toFixed(2)];
    if(vr<=3) return [W.vol*0.7,'量比 '+vr.toFixed(2)];
    return [W.vol*0.2,'量比 '+vr.toFixed(2)+'（放量过猛）'];
  }
  function scoreQuality(cap,pe){
    var pts=0, note=[];
    if(isNum(cap) && cap>=40 && cap<=800){ pts+=W.quality/2; note.push('市值 '+cap.toFixed(0)+' 亿'); }
    else if(isNum(cap) && cap>0) note.push('市值 '+cap.toFixed(0)+' 亿（不在 40~800 亿）');
    if(isNum(pe) && pe>0 && pe<=40){ pts+=W.quality/2; note.push('PE '+pe.toFixed(1)); }
    else if(isNum(pe) && pe>0) note.push('PE '+pe.toFixed(1)+'（偏高）');
    return [pts, note.length?note.join('、'):'质地数据不足'];
  }

  /* ---------- 拉行情（腾讯 qt.gtimg.cn，脚本标签跨域，不用 CORS） ---------- */
  function quotes(symbols, cb){
    var got={}, i=0, pending=0, done=false;
    function finish(){ if(!done){ done=true; cb(got); } }
    function next(){
      if(i>=symbols.length){ if(pending===0) finish(); return; }
      var batch=symbols.slice(i,i+60); i+=60;
      var s=document.createElement('script');
      s.charset='gbk';
      s.src='https://qt.gtimg.cn/q='+batch.map(tenc).join(',')+'&_='+Date.now();
      pending++;
      var settled=false;
      function ok(){ if(settled) return; settled=true; pending--;
        batch.forEach(function(sym){
          var raw=window['v_'+tenc(sym)]; if(!raw) return;
          var f=String(raw).split('~'); if(f.length<50 || !f[2]) return;
          got[sym]={price:+f[3], prev:+f[4], vol:+f[6], bid1:+f[9], bid1v:+f[10],
            ask1:+f[19], ask1v:+f[20], ts:String(f[30]).replace(/[^0-9]/g,''),
            pct:+f[32], high:+f[33], low:+f[34], turnover:+f[38], pe:+f[39],
            cap:+(f[45]||f[44]), lu:+f[47], ld:+f[48], vr:+f[49],
            asks:[0,1,2,3,4].map(function(k){return {p:+f[19+2*k], v:+f[20+2*k]};}),
            bids:[0,1,2,3,4].map(function(k){return {p:+f[9+2*k], v:+f[10+2*k]};})};
        });
        next();
      }
      s.onload=ok;
      s.onerror=function(){ if(settled) return; settled=true; pending--; next(); };
      setTimeout(function(){ if(!settled) ok(); }, 6000);
      document.head.appendChild(s);
      setTimeout(next, 60);   // 小间隔，避免同批叠太多
    }
    next();
  }

  /* ---------- 资金流（东财 JSONP，失败就退回收盘快照值） ---------- */
  function fundFlow(cb){
    var s=document.createElement('script'), settled=false;
    window.__lsFund=function(d){
      if(settled) return; settled=true;
      var m={};
      try{
        var diff=(d&&d.data&&d.data.diff)||{};
        Object.keys(diff).forEach(function(k){
          var it=diff[k], sym=String(it.f12||'');
          if(!sym) return;
          var ny=isNum(+it.f62)? (+it.f62)/1e8 : NaN;
          var nr=isNum(+it.f184)? +it.f184 : NaN;
          m[sym]={net_yi:ny, net_ratio:nr};
        });
      }catch(e){}
      cb(Object.keys(m).length?m:null);
    };
    s.src='https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=6000&po=1&np=1&fltt=2&invt=2&fid=f62'
         +'&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048&fields=f12,f62,f184&cb=__lsFund&_='+Date.now();
    s.onerror=function(){ if(!settled){ settled=true; cb(null); } };
    setTimeout(function(){ if(!settled){ settled=true; cb(null); } }, 5000);
    document.head.appendChild(s);
  }

  /* ---------- 组卡片 ---------- */
  function tags(it){
    var out=[];
    if(it.industry) out.push('<span class="tag mut">'+esc(it.industry)+'</span>');
    if(it.margin) out.push('<span class="tag mut">两融标的</span>');
    if(it.lot_amount) out.push('<span class="tag mut">一手 '+it.lot_amount.toFixed(2)+' 万</span>');
    return out.join('');
  }
  function card(it,i){
    var pt=it.parts;
    var rows='';
    for(var k=4;k>=0;k--){ var a=(it.asks||[])[k]; rows+='<tr style="color:#c2410c"><td>卖'+(k+1)+'</td><td style="text-align:right">'+fmt(a?a.p:NaN,2)+'</td><td style="text-align:right">'+fmt(a?a.v:NaN,0,' 手')+'</td></tr>'; }
    rows+='<tr style="font-weight:600"><td>现价</td><td style="text-align:right">'+fmt(it.price,2)+'</td><td></td></tr>';
    for(var j=0;j<5;j++){ var b=(it.bids||[])[j]; rows+='<tr style="color:#15803d"><td>买'+(j+1)+'</td><td style="text-align:right">'+fmt(b?b.p:NaN,2)+'</td><td style="text-align:right">'+fmt(b?b.v:NaN,0,' 手')+'</td></tr>'; }
    var spread=(it.bid1 && it.ask1) ? ((it.ask1/it.bid1-1)*100) : NaN;
    return '<div class="'+(i<=3?'card top':'card')+'">'
      + '<div class="hd"><span class="rk">#'+i+'</span><span class="nm">'+esc(it.name)+'</span>'
      + '<span class="cd">'+esc(it.symbol)+'</span><span class="tag">现价可买</span>'+tags(it)
      + '<span class="tag '+(it.pct>=0?'g':'')+'">今日 '+sfmt(it.pct,2,'%')+'</span>'
      + '<span class="score">启动潜力 '+it.score+'</span></div>'
      + '<div class="bar"><i style="width:'+Math.min(100,it.score)+'%"></i></div>'
      + '<div class="grid">'
      + '<div><div class="k">现价</div><div class="v">'+fmt(it.price,2)+'</div></div>'
      + '<div><div class="k">卖一（手）</div><div class="v">'+fmt(it.ask1,2)+' / '+fmt(it.ask1v,0)+'</div></div>'
      + '<div><div class="k">主力净额</div><div class="v">'+sfmt(it.net_yi,2,' 亿')+'</div></div>'
      + '<div><div class="k">主力净占比</div><div class="v">'+sfmt(it.net_ratio,2,'%')+'</div></div>'
      + '<div><div class="k">量比</div><div class="v">'+fmt(it.vr,2)+'</div></div>'
      + '<div><div class="k">换手率</div><div class="v">'+fmt(it.turnover,2,'%')+'</div></div>'
      + '<div><div class="k">60 日涨幅</div><div class="v">'+sfmt(it.r60,1,'%')+'</div></div>'
      + '<div><div class="k">250 日位置</div><div class="v">'+fmt(it.pos250,0,'%')+'</div></div>'
      + '<div><div class="k">PE(动)</div><div class="v">'+fmt(it.pe,1)+'</div></div>'
      + '<div><div class="k">总市值</div><div class="v">'+fmt(it.cap,0,' 亿')+'</div></div>'
      + '<div><div class="k">买一 / 卖一价差</div><div class="v">'+fmt(spread,3,'%')+'</div></div>'
      + '</div>'
      + '<div class="why"><b>为什么算「等待启动」：</b>'+it.why.join('·')+'　<br><span class="k">可买依据：</span>'+esc(it.note)+'</div>'
      + '<details style="margin-top:7px;font-size:12px"><summary style="cursor:pointer;color:#1d4ed8">▸ 展开：命中依据 / 风险 / 五档挂单明细</summary>'
      + '<div style="display:flex;gap:22px;flex-wrap:wrap;align-items:flex-start;margin-top:7px">'
      + '<div><b>命中依据</b><div style="color:#475569;line-height:1.8">资金 '+pt.fund+'/44　位置 '+pt.pos+'/23　股价未动 '+pt.flat+'/18　量能 '+pt.vol+'/12　质地 '+pt.quality+'/10<br>合计 '+it.score+'/100（按 107 分折算）</div></div>'
      + '<div style="min-width:260px"><b>风险</b><ul style="margin:2px 0 0 16px;padding:0;color:#7c2d12;line-height:1.75">'+it.risks.map(function(x){return '<li>'+esc(x)+'</li>';}).join('')+'</ul></div>'
      + '<div><b>五档挂单明细</b><table style="border-collapse:collapse;font-size:12px;margin-top:2px">'+rows+'</table><div style="color:#94a3b8;margin-top:2px">挂单会变，此表为刷新时点</div></div>'
      + '</div></details></div>';
  }

  /* ---------- 主流程 ---------- */
  function build(){
    var items=[];
    POOL.forEach(function(s){
      if(s.m!=='A') return;
      var p=s.price, q=s._q;                 // q = 实时快照（可能为空）
      var price = q? q.price : s.price, pct = q? q.pct : s.pct;
      if(!(price>0)) return;
      var base60 = (isNum(s.r60)&&s.price>0) ? s.price/(1+s.r60/100) : NaN;
      var r60 = (isNum(base60)&&price>0) ? (price/base60-1)*100 : s.r60;
      var cap = (isNum(s.total_cap_yi)&&s.price>0&&price>0) ? s.total_cap_yi*price/s.price : s.total_cap_yi;
      var vr = q? q.vr : s.volume_ratio;
      var turn = q? q.turnover : s.turnover;
      var pe = (q && isNum(q.pe) && q.pe>0) ? q.pe : s.pe;
      var f = fundMap && fundMap[s.symbol] ? fundMap[s.symbol] : null;
      var ny = f&&isNum(f.net_yi) ? f.net_yi : s.net_yi;
      var nr = f&&isNum(f.net_ratio) ? f.net_ratio : s.net_ratio;
      var ask1=q?q.ask1:s.ask1, ask1v=q?q.ask1v:s.ask1_vol;
      var bid1=q?q.bid1:s.bid1, bid1v=q?q.bid1v:s.bid1_vol;
      var lu=q?(q.lu||s.limit_up):s.limit_up, ld=q?(q.ld||s.limit_down):s.limit_down;
      var vol=q?q.vol:null, ts=q?q.ts:null;
      // 可买判定
      var ok=true, note='';
      if(!(ask1>0) || !(ask1v>0)){ ok=false; }
      else if(lu && price>=lu-1e-6){ ok=false; }
      else if(ld && price<=ld+1e-6){ ok=false; }
      else note='卖一 '+ask1.toFixed(2)+' × '+Math.round(ask1v)+' 手，现价可直接成交'+(bid1v>0?'':'；买一无挂单，想立刻卖要挂低');
      if(!ok) return;
      var sf=scoreFund(nr,ny), sp=scorePos(s.pos250), sa=scoreFlat(pct,r60), sv=scoreVol(vr), sq=scoreQuality(cap,pe);
      var total=sf[0]+sp[0]+sa[0]+sv[0]+sq[0], score=Math.round(total/WSUM*1000)/10;
      var risks=['评分只是概率排序，不是买入信号；跌破 MA20 或止损位要离场'];
      if(isNum(ny)&&ny<=0) risks.unshift('今日主力净流出 '+Math.abs(ny).toFixed(2)+' 亿，资金端还没确认');
      items.push({symbol:s.symbol,name:s.name,price:price,pct:pct,ask1:ask1,ask1v:ask1v,bid1:bid1,bid1v:bid1v,
        asks:q?q.asks:s.asks, bids:q?q.bids:s.bids, net_yi:ny, net_ratio:nr, vr:vr, turnover:turn,
        r60:r60, pos250:s.pos250, pe:pe, cap:cap, score:score, note:note, risks:risks,
        industry:s.industry, margin:s.margin, lot_amount:s.lot_amount,
        parts:{fund:+sf[0].toFixed(1),pos:+sp[0].toFixed(1),flat:+sa[0].toFixed(1),vol:+sv[0].toFixed(1),quality:+sq[0].toFixed(1)},
        why:[sf[1],sp[1],sa[1],sv[1],sq[1]]});
    });
    items.sort(function(a,b){ return b.score-a.score; });
    return items.slice(0,60);
  }

  function paint(items){
    var box=document.getElementById('listA'); if(!box) return;
    box.innerHTML = items.length ? items.map(function(it,i){ return card(it,i+1); }).join('')
      : '<div class="card">当前没有满足「现价可买」条件的标的。</div>';
  }
  function status(txt,bad){
    var el=document.getElementById('livebar'); if(!el) return;
    el.innerHTML='<span style="color:'+(bad?'#b45309':'#0a6')+'">'+txt+'</span>'
      + '　<span style="color:#666">｜ 浏览器直连行情，20 秒自动刷新（仅交易时段）</span>'
      + '　<button id="rfBtn" style="margin-left:8px;padding:3px 10px;border:1px solid #d0d5dd;background:#fff;border-radius:6px;cursor:pointer">⟳ 立即刷新</button>';
    var b=document.getElementById('rfBtn'); if(b) b.onclick=function(){ tick(true); };
  }

  function tick(force){
    if(busy) return;
    var d=nowBJ();
    if(!force && !inWindow(d)) return;
    busy=true;
    status('正在刷新…',false);
    var syms=POOL.filter(function(s){return s.m==='A';}).map(function(s){return s.symbol;});
    fundFlow(function(fm){
      fundMap=fm;
      quotes(syms, function(qs){
        POOL.forEach(function(s){ if(qs[s.symbol]) s._q=qs[s.symbol]; });
        var items=build();
        paint(items);
        lastOK=nowBJ();
        status('已刷新 '+hms(lastOK)+'　当前可买 '+items.length+' 只'+(fm?'　资金流：实时':'　资金流：收盘快照')
               +(inWindow(nowBJ())?'':'（非交易时段，行情＝最近收盘价）'), !fm);
        busy=false;
      });
    });
  }

  function boot(){
    fetch('data.json?t='+Date.now(),{cache:'no-store'}).then(function(r){return r.json();}).then(function(d){
      var all=(d&&d.all)||[];
      if(!all.length) throw 0;
      POOL=all.map(function(s){ return Object.assign({},s); });
      window.__POOL__=POOL;
      if(POOL.length){ paint(build()); }
      tick(true);                                  // 打开就先拉一次（收盘后即当日收盘价）
      if(timer) clearInterval(timer);
      timer=setInterval(function(){ if(inWindow(nowBJ())) tick(false); }, 20000);
    }).catch(function(){
      status('静态快照不可用（data.json 读取失败），显示服务端生成内容',true);
    });
  }
  if(document.readyState==='loading') document.addEventListener('DOMContentLoaded',boot); else boot();
})();
"""

PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>启动潜力榜 · 现价可买</title>
<style>
body{{margin:0;background:#f5f6f8;font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;color:#222}}
.wrap{{max-width:1280px;margin:0 auto;padding:18px 16px 60px}}
h1{{font-size:20px;margin:0 0 6px}}
.sub{{color:#666;font-size:13px;margin-bottom:14px}}
.meta{{background:#fff;border-radius:10px;padding:12px 14px;margin-bottom:14px;font-size:13px;color:#444;box-shadow:0 1px 3px rgba(0,0,0,.06)}}
.meta b{{color:#0a6}}
.card{{background:#fff;border-radius:12px;padding:14px 16px;margin-bottom:12px;box-shadow:0 1px 4px rgba(0,0,0,.07);border-left:4px solid #e6e8eb}}
.card.top{{border-left-color:#e4393c}}
.hd{{display:flex;align-items:center;gap:10px;flex-wrap:wrap}}
.rk{{color:#e4393c;font-weight:700}}
.nm{{font-size:17px;font-weight:700}}
.cd{{color:#888;font-size:13px}}
.tag{{background:#fdecea;color:#d93026;border:1px solid #f5c2bd;border-radius:4px;padding:1px 6px;font-size:12px}}
.tag.g{{background:#eaf7ee;color:#1a7f43;border-color:#bfe3cb}}
.tag.mut{{background:#f1f5f9;color:#334155;border-color:#e2e8f0}}
.score{{margin-left:auto;font-weight:700;color:#e4393c;font-size:16px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px 14px;margin-top:10px;font-size:13px}}
.k{{color:#888}}
.v{{font-weight:600}}
.why{{margin-top:10px;padding-top:8px;border-top:1px dashed #eee;color:#333;font-size:13px}}
.why b{{color:#e4393c}}
.bar{{height:6px;background:#f0f1f3;border-radius:3px;margin-top:8px;overflow:hidden}}
.bar i{{display:block;height:100%;background:linear-gradient(90deg,#ffb36b,#e4393c)}}
.note{{color:#999;font-size:12px;margin-top:10px}}
</style></head><body><div class="wrap">
<h1>启动潜力榜 · 现价可买</h1>
<div class="sub">按「启动潜力分」排序，只列五档有卖单、能按现价直接成交的票。页面打开后由浏览器直接连行情自己算，交易时段每 20 秒刷新一次——不用等服务器跑。</div>
<div class="meta">{META}</div>
<div class="meta" id="livebar">浏览器直连行情准备中…</div>
<div id="listA">{CARDS}</div>
<div id="listHK">{CARDS_HK}</div>
<div class="note">打分口径：中期资金吸筹 {W1} + 位置低 {W2} + 股价未动 {W3} + 量能温和 {W4} + 质地 {W5}。
五档与资金流为盘中快照，挂单会变，「可买」只代表当下不用排队等卖盘，不代表一定成交。仅用于量化研究，不构成投资建议。</div>
</div>
<script>{LIVEJS}</script>
</body></html>
"""


def _fa(v, spec='.2f', unit='', dash='—'):
    """安全格式化：None/NaN -> dash。"""
    try:
        if v is None:
            return dash
        fv = float(v)
        if fv != fv:
            return dash
        return format(fv, spec) + unit
    except Exception:
        return dash


def _tags(it: dict) -> str:
    """行业 / 两融 / 一手金额 标签（照第三方那种灰底小标签）"""
    out = []
    ind = it.get("industry") or ""
    if ind:
        out.append(f'<span class="tag mut">{ind}</span>')
    if it.get("margin"):
        out.append('<span class="tag mut">两融标的</span>')
    lot = it.get("lot_amount")
    if lot:
        out.append(f'<span class="tag mut">一手 {lot:.2f} 万</span>')
    return "".join(out)


def render(payload: dict) -> str:
    items = payload["items"]
    meta = (f"生成时间 <b>{payload['生成时间']}</b>　｜　扫描 {payload['池子']} 只"
            f"（当日成交额前 400）　｜　可买 {payload['可买']} 只　｜　"
            f"剔除 {payload['剔除']} 只（涨停/停牌/无卖单）　｜　"
            f"资金流 {('即时' if payload.get('资金流口径') == '即时' else ('回退·上一交易日收盘' if payload['资金流可用'] else '不可用'))}　｜　"
            f"港股 {payload.get('港股池', 0)} 只 / 现价参考 {payload.get("港股可买", 0)}　｜　"
            f"耗时 {payload['耗时秒']}s")
    cards = []
    for i, it in enumerate(items, 1):
        cls = "card top" if i <= 3 else "card"
        pct = it.get("pct")
        sign = "g" if (pct or 0) >= 0 else ""
        asks = it.get('asks') or []
        bids = it.get('bids') or []
        ob_rows = ''.join(
            f'<tr style="color:#c2410c"><td>卖{5 - k}</td>'
            f'<td style="text-align:right">{_fa(a["p"])}</td>'
            f'<td style="text-align:right">{_fa(a["v"], ".0f")} 手</td></tr>'
            for k, a in enumerate(reversed(asks))) \
            + f'<tr style="font-weight:600"><td>现价</td><td style="text-align:right">{_fa(it["price"])}</td><td></td></tr>' \
            + ''.join(
            f'<tr style="color:#15803d"><td>买{k + 1}</td>'
            f'<td style="text-align:right">{_fa(b["p"])}</td>'
            f'<td style="text-align:right">{_fa(b["v"], ".0f")} 手</td></tr>'
            for k, b in enumerate(bids))
        pt = it.get('parts') or {}
        detail = (
            '<details style="margin-top:7px;font-size:12px">'
            '<summary style="cursor:pointer;color:#1d4ed8">▸ 展开：命中依据 / 风险 / 五档挂单明细</summary>'
            '<div style="display:flex;gap:22px;flex-wrap:wrap;align-items:flex-start;margin-top:7px">'
            '<div><b>命中依据</b><div style="color:#475569;line-height:1.8">'
            f'资金 {pt.get("fund", 0)}/44　位置 {pt.get("pos", 0)}/23　股价未动 {pt.get("flat", 0)}/18　'
            f'量能 {pt.get("vol", 0)}/12　质地 {pt.get("quality", 0)}/10<br>'
            f'合计 {it["score"]}/100（按 107 分折算）</div></div>'
            '<div style="min-width:260px"><b>风险</b><ul style="margin:2px 0 0 16px;padding:0;color:#7c2d12;line-height:1.75">'
            + ''.join(f'<li>{x}</li>' for x in (it.get('risks') or []))
            + '</ul></div>'
            '<div><b>五档挂单明细</b><table style="border-collapse:collapse;font-size:12px;margin-top:2px">'
            f'{ob_rows}</table>'
            '<div style="color:#94a3b8;margin-top:2px">挂单会变，此表为快照时点</div></div>'
            '</div></details>')

        cards.append(f"""<div class="{cls}">
<div class="hd"><span class="rk">#{i}</span><span class="nm">{it['name']}</span>
<span class="cd">{it['symbol']}</span>
<span class="tag">现价可买</span>{_tags(it)}<span class="tag {sign}">今日 {_fa(pct, '+.2f', '%')}</span>
<span class="score">启动潜力 {it['score']}</span></div>
<div class="bar"><i style="width:{min(100, it['score'])}%"></i></div>
<div class="grid">
<div><div class="k">现价</div><div class="v">{_fa(it['price'])}</div></div>
<div><div class="k">卖一（手）</div><div class="v">{_fa(it['ask1'])} / {_fa(it['ask1_vol'], '.0f')}</div></div>
<div><div class="k">{FLOW_WORD}主力净额</div><div class="v">{_fa(it['net_yi'], '+.2f', ' 亿')}</div></div>
<div><div class="k">{FLOW_WORD}主力净占比</div><div class="v">{_fa(it['net_ratio'], '+.2f', '%')}</div></div>
<div><div class="k">量比</div><div class="v">{_fa(it['volume_ratio'])}</div></div>
<div><div class="k">换手率</div><div class="v">{_fa(it['turnover'], '.2f', '%')}</div></div>
<div><div class="k">60 日涨幅</div><div class="v">{_fa(it['r60'], '+.1f', '%')}</div></div>
<div><div class="k">年内涨幅</div><div class="v">{_fa(it['ytd'], '+.1f', '%')}</div></div>
<div><div class="k">250 日位置</div><div class="v">{_fa(it['pos250'], '.0f', '%')}</div></div>
<div><div class="k">PE(动)</div><div class="v">{_fa(it['pe'], '.1f')}</div></div>
<div><div class="k">总市值</div><div class="v">{_fa(it['total_cap_yi'], '.0f', ' 亿')}</div></div>
<div><div class="k">买一 / 卖一价差</div><div class="v">{_fa(((it['ask1'] / it['bid1'] - 1) * 100) if (it['bid1'] and it['ask1']) else None, '.3f', '%')}</div></div>
</div>
<div class="why"><b>为什么算「等待启动」：</b>{'·'.join(it['why'])}　<br><span class="k">可买依据：</span>{it['buy_note']}</div>
{detail}
</div>""")
    cards_a = cards
    cards = []
    if payload.get("items_hk"):
        cards.append('<div class="note" style="margin-top:18px"><b>港股部分</b>'
                     '（港股无主力资金流数据，资金项按 0 计；涨停/跌停不适用；浏览器自刷目前只覆盖 A 股，港股为本次快照）</div>')
        for j, hit in enumerate(payload["items_hk"], 1):
            ob_rows_hk = ('<tr><td colspan="3" style="color:#94a3b8">'
                          '港股该行情源不返回五档挂单，无法给出买一/卖一数量</td></tr>')
            hp = hit.get('parts') or {}
            hk_detail = (
                '<details style="margin-top:7px;font-size:12px">'
                '<summary style="cursor:pointer;color:#1d4ed8">▸ 展开：命中依据 / 风险 / 五档挂单明细</summary>'
                '<div style="display:flex;gap:22px;flex-wrap:wrap;align-items:flex-start;margin-top:7px">'
                '<div><b>命中依据</b><div style="color:#475569;line-height:1.8">'
                f'资金 {hp.get("fund", 0)}/44　位置 {hp.get("pos", 0)}/23　股价未动 {hp.get("flat", 0)}/18　'
                f'量能 {hp.get("vol", 0)}/12　质地 {hp.get("quality", 0)}/10<br>'
                f'合计 {hit["score"]}/100（按 107 分折算）</div></div>'
                '<div style="min-width:260px"><b>风险</b><ul style="margin:2px 0 0 16px;padding:0;color:#7c2d12;line-height:1.75">'
                + ''.join(f'<li>{x}</li>' for x in (hit.get('risks') or []))
                + '</ul></div>'
                '<div><b>五档挂单明细</b><table style="border-collapse:collapse;font-size:12px;margin-top:2px">'
                f'{ob_rows_hk}</table>'
                '<div style="color:#94a3b8;margin-top:2px">挂单会变，此表为快照时点</div></div>'
                '</div></details>')
            cards.append(f"""<div class="card">
<div class="hd"><span class="rk">HK#{j}</span><span class="nm">{hit['name']}</span>
<span class="cd">{hit['symbol']}</span>
<span class="tag">现价参考</span><span class="tag mut">港股</span><span class="tag {('g' if hit['pct'] >= 0 else '')}">今日 {_fa(hit['pct'], '+.2f', '%')}</span>
<span class="score">启动潜力 {hit['score']}</span></div>
<div class="bar"><i style="width:{min(100, hit['score'])}%"></i></div>
<div class="grid">
<div><div class="k">现价</div><div class="v">{hit['price']:.3f}</div></div>
<div><div class="k">卖一（手）</div><div class="v">—（港股无五档）</div></div>
<div><div class="k">量比</div><div class="v">{(hit['volume_ratio'] if hit['volume_ratio'] is not None else 0):.2f}</div></div>
<div><div class="k">换手率</div><div class="v">{(hit['turnover'] if hit['turnover'] is not None else 0):.2f}%</div></div>
<div><div class="k">60 日涨幅</div><div class="v">{(hit['r60'] if hit['r60'] is not None else 0):+.1f}%</div></div>
<div><div class="k">250 日位置</div><div class="v">{(hit['pos250'] if hit['pos250'] is not None else 50):.0f}%</div></div>
<div><div class="k">PE(动)</div><div class="v">{(hit['pe'] if hit['pe'] is not None else 0):.1f}</div></div>
<div><div class="k">总市值</div><div class="v">{(hit['total_cap_yi'] if hit['total_cap_yi'] is not None else 0):.0f} 亿(HKD)</div></div>
</div>
<div class="why"><b>为什么算「等待启动」：</b>{'·'.join(hit['why'])}　<br><span class="k">可买依据：</span>{hit['buy_note']}</div>
{hk_detail}
</div>""")

    return PAGE.format(
        META=meta,
        CARDS="\n".join(cards_a) if cards_a else '<div class="card">当前没有满足「现价可买」条件的标的。</div>',
        CARDS_HK="\n".join(cards),
        W1=W["fund"], W2=W["pos"], W3=W["flat"], W4=W["vol"], W5=W["quality"],
        LIVEJS=LIVE_JS,
    )


def _clean(o):
    """NaN/Inf -> None：浏览器 JSON.parse 不接受 NaN。"""
    import math
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    try:
        import numpy as np
        if isinstance(o, np.generic):
            return _clean(o.item())
    except Exception:
        pass
    return o


def save(payload: dict):
    payload = _clean(payload)
    txt = json.dumps(payload, ensure_ascii=False, default=str)
    (OUT / "数据.json").write_text(txt, encoding="utf-8")
    (OUT / "data.json").write_text(txt, encoding="utf-8")   # ASCII 名：Pages 对中文文件名会间歇 404
    (OUT / "index.html").write_text(render(payload), encoding="utf-8")
    # 首页摘要条专用的小文件（822KB 全量 JSON 大、容易失败）
    keep = ("symbol", "name", "m", "price", "pct", "score", "industry")
    strip = {
        "生成时间": payload.get("生成时间"),
        "可买": payload.get("可买"),
        "港股可买": payload.get("港股可买"),
        "items": [{k: it.get(k) for k in keep} for it in (payload.get("items") or [])[:8]],
        "items_hk": [{k: it.get(k) for k in keep} for it in (payload.get("items_hk") or [])[:4]],
    }
    st = json.dumps(strip, ensure_ascii=False, default=str)
    (OUT / "strip.json").write_text(st, encoding="utf-8")
    print(f"[输出] {OUT/'index.html'}  {len(payload['items'])} 条 / {payload['耗时秒']}s  strip {len(st)}B")


def _token() -> str:
    import os
    for k in ("GH_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(k):
            return os.environ[k].strip()
    p = ROOT / "tools" / ".gh_token"
    return p.read_text().strip() if p.exists() else ""


def publish():
    """用 GitHub Git Data API 一次提交更新 live/ 四个文件（只要 1 个 commit，Pages 部署压力小）。"""
    tok = _token()
    if not tok:
        print("[push] 没有 GitHub 令牌，跳过")
        return
    repo = "mjxwx1986/stock-board"
    api = f"https://api.github.com/repos/{repo}"
    hdr = {"Authorization": f"token {tok}", "Accept": "application/vnd.github+json"}
    import base64
    files = (("index.html", OUT / "index.html"), ("data.json", OUT / "data.json"),
             ("数据.json", OUT / "数据.json"), ("strip.json", OUT / "strip.json"))
    msg = f"live: {datetime.now():%Y-%m-%d %H:%M:%S}"

    for attempt in range(3):
        try:
            r = requests.get(f"{api}/git/ref/heads/master", headers=hdr, timeout=15)
            head = r.json()["object"]["sha"]
            base = requests.get(f"{api}/git/commits/{head}", headers=hdr, timeout=15).json()["tree"]["sha"]
            entries = []
            for name, path in files:
                b = requests.post(f"{api}/git/blobs", headers=hdr, timeout=20,
                                  json={"content": base64.b64encode(path.read_bytes()).decode(),
                                        "encoding": "base64"})
                b.raise_for_status()
                entries.append({"path": f"live/{name}", "mode": "100644",
                                "type": "blob", "sha": b.json()["sha"]})
            t = requests.post(f"{api}/git/trees", headers=hdr, timeout=20,
                              json={"base_tree": base, "tree": entries})
            t.raise_for_status()
            c = requests.post(f"{api}/git/commits", headers=hdr, timeout=20,
                              json={"message": msg, "tree": t.json()["sha"], "parents": [head]})
            c.raise_for_status()
            u = requests.patch(f"{api}/git/refs/heads/master", headers=hdr, timeout=20,
                               json={"sha": c.json()["sha"], "force": False})
            if u.status_code < 300:
                print(f"[push] live/ 四文件 -> 1 个 commit {c.json()['sha'][:7]} (200)")
                return
            print(f"[push] ref 更新失败 {u.status_code}：{u.text[:100]}")
        except Exception as exc:  # noqa: BLE001
            print(f"[push] 第 {attempt + 1} 次失败：{type(exc).__name__} {exc}")
        time.sleep(2)

    # 兜底：退回逐文件 PUT
    print("[push] 改走逐文件上传")
    for name, path in files:
        url = f"{api}/contents/live/{name}"
        content = base64.b64encode(path.read_bytes()).decode()
        sha = None
        r = requests.get(url, headers=hdr, timeout=15, params={"ref": "master"})
        if r.status_code == 200:
            sha = r.json().get("sha")
        body = {"message": msg, "content": content, "branch": "master"}
        if sha:
            body["sha"] = sha
        r = requests.put(url, headers=hdr, json=body, timeout=20)
        print(f"[push] live/{name} -> {r.status_code}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", type=int, default=400)
    ap.add_argument("--top", type=int, default=60)
    ap.add_argument("--publish", action="store_true")
    a = ap.parse_args()
    p = run(a.pool, a.top)
    save(p)
    if a.publish:
        publish()


if __name__ == "__main__":
    main()
