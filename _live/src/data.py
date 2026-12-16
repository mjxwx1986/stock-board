# -*- coding: utf-8 -*-
"""数据层：股票池筛选 + 前复权日线抓取 + 本地缓存（支持增量刷新）。

数据源使用新浪接口（akshare），与东方财富接口相互独立，避免 push2 限流。
"""
from __future__ import annotations

import json
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import akshare as ak
import pandas as pd

from config import A_UNIVERSE, HK_UNIVERSE, START_DATE, cache_path

MAX_RETRY = 3
SLEEP_BETWEEN = 0.25


def _retry(fn, n: int = MAX_RETRY, desc: str = ""):
    last = None
    for i in range(n):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"{desc} 连续失败: {last}")


def _num(series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce")


SINA_REFERER = "https://finance.sina.com.cn"
SINA_HQ_NODE = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                "Market_Center.getHQNodeData?page={page}&num=100&sort=amount&asc=0&node=hs_a")
SINA_HK_NODE = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                "Market_Center.getHKStockData?page={page}&num=100&sort=amount&asc=0&node=qbgg_hk")


def _sina_json(url: str):
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers={"Referer": SINA_REFERER,
                                                       "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2.0 * (i + 1))
    raise RuntimeError(f"新浪列表连续失败: {last}")


def _universe_panel(market: str, n: int) -> pd.DataFrame:
    """最后兜底：用本地行情面板（昨日收盘）按成交额取池，完全离线可用。"""
    from config import ROOT  # 局部导入，避免循环依赖
    panel = pd.read_pickle(ROOT / "数据" / "行情面板.pkl")
    panel = panel[panel["market"] == market]
    last = panel["date"].max()
    day = panel[panel["date"] == last].copy()
    day["amount"] = _num(day["amount"])
    day["price"] = _num(day["close"])
    day["name"] = day["name"].astype(str)
    day = day[(day["price"] > 0) & (~day["name"].str.contains("ST|退|停", na=False))]
    day = day.sort_values("amount", ascending=False).head(n)
    day["ak_symbol"] = day.apply(
        lambda r: r["symbol"] if market == "HK"
        else ("sh" if str(r["symbol"]).startswith(("6", "9")) else
              "bj" if str(r["symbol"]).startswith(("4", "8")) else "sz") + str(r["symbol"]),
        axis=1)
    return day[["market", "symbol", "ak_symbol", "name", "amount", "price"]].reset_index(drop=True)


def _universe_sina(market: str, n: int) -> pd.DataFrame:
    """东财 push2 被拦时的兜底：直接走新浪行情中心列表（与东财相互独立）。"""
    if market == "A":
        rows, page = [], 1
        while len(rows) < int(n * 1.8) + 100 and page <= 30:
            batch = _sina_json(SINA_HQ_NODE.format(page=page))
            if not isinstance(batch, list) or not batch:
                break
            rows.extend(batch)
            page += 1
        df = pd.DataFrame(rows)
        df["price"] = _num(df["trade"])
        df["amount"] = _num(df["amount"])
        df = df[df["symbol"].astype(str).str.match(r"^(sh|sz|bj)")]
        df["name"] = df["name"].astype(str)
        df = df[~df["name"].str.contains("ST|退|停", na=False)]
        df = df[df["price"] > 0].sort_values("amount", ascending=False).head(n)
        df["symbol"] = df["symbol"].str[2:]
        df["market"] = "A"
        df["ak_symbol"] = df["symbol"].map(
            lambda s: ("sh" if s.startswith(("6", "9")) else
                       "bj" if s.startswith(("4", "8")) else "sz") + s)
        return df[["market", "symbol", "ak_symbol", "name", "amount", "price"]].reset_index(drop=True)

    rows, page = [], 1
    while len(rows) < int(n * 1.8) + 100 and page <= 30:
        batch = _sina_json(SINA_HK_NODE.format(page=page))
        if not isinstance(batch, list) or not batch:
            break
        rows.extend(batch)
        page += 1
    df = pd.DataFrame(rows)
    df["price"] = _num(df["lasttrade"])
    df["amount"] = _num(df["amount"])
    df["name"] = df["name"].astype(str)
    df = df[df["price"] > 0]
    df = df[~df["name"].str.contains("ST|停", na=False)]
    df = df.sort_values("amount", ascending=False).head(n)
    df["symbol"] = df["symbol"].astype(str).str.zfill(5)
    df["ak_symbol"] = df["symbol"]
    df["market"] = "HK"
    return df[["market", "symbol", "ak_symbol", "name", "amount", "price"]].reset_index(drop=True)


def get_universe(market: str, n: int | None = None) -> pd.DataFrame:
    """返回股票池：列 [market, symbol, name, amount(成交额), price]

    三级来源：东财 push2 → 新浪行情中心 → 本地行情面板（离线兜底），任一可用即可。
    """
    n = n or (A_UNIVERSE if market == "A" else HK_UNIVERSE)
    try:
        return _get_universe_em(market, n)
    except Exception as e:  # noqa: BLE001
        print(f"[{market}] 东财列表不可用（{str(e)[:60]}），改用新浪行情中心列表兜底", flush=True)
    try:
        return _universe_sina(market, n)
    except Exception as e:  # noqa: BLE001
        print(f"[{market}] 新浪列表也不可用（{str(e)[:60]}），改用本地行情面板兜底", flush=True)
    return _universe_panel(market, n)


def _get_universe_em(market: str, n: int | None = None) -> pd.DataFrame:
    if market == "A":
        n = n or A_UNIVERSE
        df = _retry(ak.stock_zh_a_spot, desc="A股列表")
        df = df.rename(columns={
            "代码": "ak_symbol", "名称": "name", "最新价": "price",
            "成交额": "amount", "成交量": "volume",
        })
        df["amount"] = _num(df["amount"])
        df["price"] = _num(df["price"])
        df = df[df["ak_symbol"].astype(str).str.match(r"^(sh|sz)")]
        df = df[~df["name"].astype(str).str.contains("ST|退|停", na=False)]
        df = df[df["price"] > 0]
        df = df.sort_values("amount", ascending=False).head(n)
        df["symbol"] = df["ak_symbol"].str[2:]
        df["market"] = "A"
        return df[["market", "symbol", "ak_symbol", "name", "amount", "price"]].reset_index(drop=True)

    n = n or HK_UNIVERSE
    df = _retry(ak.stock_hk_spot, desc="港股列表")
    df = df.rename(columns={"代码": "symbol", "中文名称": "name",
                            "最新价": "price", "成交额": "amount"})
    df["amount"] = _num(df["amount"])
    df["price"] = _num(df["price"])
    df = df[df["price"] > 0]
    df = df[~df["name"].astype(str).str.contains("ST|停", na=False)]
    df = df.sort_values("amount", ascending=False).head(n)
    df["symbol"] = df["symbol"].astype(str).str.zfill(5)
    df["ak_symbol"] = df["symbol"]
    df["market"] = "HK"
    return df[["market", "symbol", "ak_symbol", "name", "amount", "price"]].reset_index(drop=True)


def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    for col in ["open", "high", "low", "close", "volume", "amount", "turnover"]:
        if col in df.columns:
            df[col] = _num(df[col])
    if "turnover" not in df.columns:
        df["turnover"] = float("nan")
    if "amount" not in df.columns:
        df["amount"] = df["close"] * df["volume"]
    df = df[["date", "open", "high", "low", "close", "volume", "amount", "turnover"]]
    df = df.dropna(subset=["close"]).drop_duplicates(subset=["date"]).sort_values("date")
    return df.reset_index(drop=True)


def _fetch_one(market: str, ak_symbol: str, start: str, end: str) -> pd.DataFrame:
    if market == "A":
        raw = ak.stock_zh_a_daily(
            symbol=ak_symbol, start_date=start.replace("-", ""),
            end_date=end.replace("-", ""), adjust="qfq",
        )
    else:
        raw = ak.stock_hk_daily(symbol=ak_symbol, adjust="qfq")
        raw = raw[raw["date"].astype(str) >= start]
    df = _normalize(raw)
    if market == "HK":
        df = _append_tx_tail(df, ak_symbol)
    return df


_TX_HK_URL = ("https://web.ifzq.gtimg.cn/appstock/app/hkfqkline/get"
              "?param=hk{sym},day,,,{n},qfq")


def _fetch_tx_hk(ak_symbol: str, n: int = 40) -> pd.DataFrame | None:
    """腾讯港股前复权日线（最近 n 根）。

    与 akshare 的 qfq 序列逐点一致（2026-11-18 抽查 5 只、重叠 59 天收盘差 0.0000），
    但 akshare 的港股日线常滞后一个交易日，腾讯当天收盘后就有。
    """
    try:
        url = _TX_HK_URL.format(sym=ak_symbol, n=n)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
        data = json.loads(raw).get("data")
        if not isinstance(data, dict):
            return None
        node = data.get(f"hk{ak_symbol}") or {}
        rows = node.get("qfqday") or node.get("day") or []
        if not rows:
            return None
        df = pd.DataFrame([r[:6] for r in rows],
                          columns=["date", "open", "close", "high", "low", "volume"])
        df["date"] = pd.to_datetime(df["date"])
        for c in ["open", "close", "high", "low", "volume"]:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df["amount"] = df["close"] * df["volume"]
        df["turnover"] = float("nan")
        df = df[["date", "open", "high", "low", "close", "volume", "amount", "turnover"]]
        return _normalize(df)
    except Exception:  # noqa: BLE001
        return None


def _append_tx_tail(df: pd.DataFrame, ak_symbol: str) -> pd.DataFrame:
    """用腾讯补 akshare 还没落地的最近几根（含当日）。

    重叠段先校验复权口径，差得太多说明基准不一致，宁可只用 akshare 也不混两种价格。
    """
    tx = _fetch_tx_hk(ak_symbol)
    if tx is None or tx.empty or df.empty:
        return df
    now = datetime.now()
    # 港股 16:00 收盘：收盘前腾讯会给一根没走完的 K，丢掉，别把半根当收盘价
    if (tx["date"].iloc[-1].date() == now.date()) and (now.hour, now.minute) < (16, 5):
        tx = tx.iloc[:-1]
    if tx.empty:
        return df
    ov = df.merge(tx, on="date", suffixes=("_a", "_t"))
    if len(ov) >= 3:
        base = ov["close_a"].abs().clip(lower=1e-9)
        rel = ((ov["close_a"] - ov["close_t"]).abs() / base).max()
        if rel > 0.005:
            print(f"  [腾讯尾部跳过] {ak_symbol}: 与缓存复权口径差 {rel:.2%}")
            return df
    new = tx[tx["date"] > df["date"].max()]
    if new.empty:
        return df
    return (pd.concat([df, new], ignore_index=True)
            .drop_duplicates(subset=["date"], keep="last")
            .sort_values("date").reset_index(drop=True))


def _is_fresh(path: Path, min_date=None) -> bool:
    """缓存新鲜度：给了 min_date 就要求缓存不早于它，否则沿用"4 个自然日内"的宽松判断。"""
    if not path.exists():
        return False
    try:
        last = pd.read_csv(path, usecols=["date"])["date"].iloc[-1]
        last = pd.to_datetime(last)
        if min_date is not None:
            return last >= pd.to_datetime(min_date)
        return last >= pd.Timestamp.today().normalize() - timedelta(days=4)
    except Exception:  # noqa: BLE001
        return False


_REF_CACHE: dict[str, pd.Timestamp | None] = {}
_REF_PROBE = {"A": ("000001", "sz000001"), "HK": ("00700", "00700")}


def market_ref_date(market: str, verbose: bool = False) -> pd.Timestamp | None:
    """实时探一只龙头股，拿到该市场"数据源现在能提供的最新交易日"。

    只靠"缓存距今 ≤4 天"会出错：周五的缓存到周一/周二都算"新鲜"，
    于是今天的收盘价永远抓不下来。用这个真实基准日期来判断才准。
    """
    if market in _REF_CACHE:
        return _REF_CACHE[market]
    sym, ak_sym = _REF_PROBE.get(market, ("", ""))

    def _probe() -> pd.Timestamp | None:
        df = _fetch_one(market, ak_sym, START_DATE, datetime.today().strftime("%Y-%m-%d"))
        return df["date"].max() if not df.empty else None

    d = None
    for attempt in range(3):
        try:
            d = _probe()
            break
        except Exception as e:  # noqa: BLE001
            if verbose:
                print(f"  [基准日探测重试 {attempt + 1}] {market}: {e}")
            time.sleep(1.5 * (attempt + 1))

    # A股收盘后（15:10 之后的工作日）如果源头还停在前一日，说明当日收盘数据尚未落地：
    # 再等几轮，避免"缓存看起来新鲜"导致全池沿用昨天的价格（2026-11-17 就是这么翻车的）。
    now = datetime.now()
    if market == "A" and now.weekday() < 5 and (now.hour, now.minute) >= (15, 10):
        for wait_i in range(6):
            if d is not None and d >= pd.Timestamp(now.date()):
                break
            if verbose:
                print(f"  [A股基准仍为 {d.date() if d is not None else '未知'}，等 20s 再探 {wait_i + 1}/6]")
            time.sleep(20)
            try:
                nd = _probe()
                if nd is not None and (d is None or nd > d):
                    d = nd
            except Exception:  # noqa: BLE001
                pass

    _REF_CACHE[market] = d
    if verbose:
        print(f"  最新交易日基准（{market}）：{d.date() if d is not None else '未知'}")
    return d


def load_history(market: str, symbol: str, ak_symbol: str, refresh: bool = False,
                 verbose: bool = False, min_date=None) -> pd.DataFrame | None:
    """带缓存的历史日线；缓存新鲜则直接复用，否则整段重取（0.5s/只，成本很低）。
    min_date：要求缓存至少覆盖到该日期（跨市场对齐/市场最新交易日）。"""
    path = cache_path(market, symbol)
    today = datetime.today().strftime("%Y-%m-%d")
    if not refresh and _is_fresh(path, min_date):
        try:
            return pd.read_csv(path, parse_dates=["date"])
        except Exception:  # noqa: BLE001
            pass
    try:
        df = _fetch_one(market, ak_symbol, START_DATE, today)
        if len(df) < 300:
            if verbose:
                print(f"  [跳过] {symbol} 历史不足 300 条")
            return None
        df.to_csv(path, index=False, encoding="utf-8")
        return df
    except Exception as e:  # noqa: BLE001
        if path.exists():
            if verbose:
                print(f"  [缓存兜底] {symbol}: {e}")
            df = pd.read_csv(path, parse_dates=["date"])
            if market == "HK":
                # akshare 港股日线经常抽风/滞后，兜底时也补一次腾讯的最近几根
                df = _append_tx_tail(df, ak_symbol)
                try:
                    df.to_csv(path, index=False, encoding="utf-8")
                except Exception:  # noqa: BLE001
                    pass
            return df
        if verbose:
            print(f"  [失败] {symbol}: {e}")
        return None


def build_panel(markets=("A", "HK"), refresh: bool = False, verbose: bool = True) -> pd.DataFrame:
    """构建全池长表：date, market, symbol, name, open/high/low/close/volume/amount/turnover

    刷新门槛不再用"缓存距今 ≤4 天"（那样周五的缓存在周一/周二都算新鲜，今天的收盘价永远抓不下来），
    而是实时探一只龙头股拿到该市场源头的最新交易日；港股再抬到两市场里较晚的那个，
    避免港股源慢一天时整段港股停在旧日期。
    """
    frames = []
    ref_last = None
    for market in markets:
        uni = get_universe(market)
        if verbose:
            print(f"[{market}] 股票池 {len(uni)} 只，开始抓取日线 ...")
        # 基准：本市场源头最新交易日；港股再取两市场里较晚的那个（港股源常慢一天）
        base = market_ref_date(market, verbose=verbose)
        if ref_last is not None and (base is None or ref_last > base):
            base = ref_last
        if base is None:
            # 探不到基准时宁可全量重抓，也不要拿"看起来新鲜"的旧缓存糊弄过去
            base = pd.Timestamp(datetime.today().strftime("%Y-%m-%d"))
            if verbose:
                print(f"[{market}] 基准日未知，本次按 {base.date()} 全量校验缓存")
        for i, row in enumerate(uni.itertuples(index=False), 1):
            df = load_history(market, row.symbol, row.ak_symbol, refresh=refresh,
                              verbose=verbose, min_date=base)
            if df is None or df.empty:
                continue
            df = df[df["date"] >= pd.Timestamp(START_DATE)]
            df["market"] = market
            df["symbol"] = row.symbol
            df["name"] = row.name
            frames.append(df)
            if verbose and i % 50 == 0:
                print(f"  ... {i}/{len(uni)}")
            time.sleep(SLEEP_BETWEEN)
        if frames:
            ref_last = max(f["date"].max() for f in frames)
        if verbose:
            print(f"[{market}] 完成，累计 {sum(len(f) for f in frames)} 行")
    panel = pd.concat(frames, ignore_index=True)
    panel = panel.sort_values(["market", "symbol", "date"]).reset_index(drop=True)
    return panel


if __name__ == "__main__":
    p = build_panel(refresh=True)
    print(p.shape, p["date"].min(), p["date"].max())
    print(p.groupby("market")["symbol"].nunique())
