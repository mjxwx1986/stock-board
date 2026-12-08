# -*- coding: utf-8 -*-
"""GitHub Actions 入口：在云端（GitHub 托管 runner）跑一轮盘中「启动潜力榜」并推送 live/。

与容器内 tools/live_loop.sh 的口径完全一致（同一份 src/live_rank.py）：
- 股票池：新浪实时列表（不可用时退回随仓提交的预测 CSV，池子≈昨收活跃池）
- 行情：腾讯 qt.gtimg.cn 批量快照（现价/五档/量比/换手）
- 资金流：同花顺即时主力净额（不可用时回退上一交易日收盘口径）
- 位置/动量/量能：_live/数据/live_stats.csv（容器每日 17:xx 生成后随仓提交）

只在北京时间 09:25–15:05（工作日）真的计算，其余时间直接退出，避免开盘前
「涨幅 0%」把未启动分刷满。
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent          # _live/
sys.path.insert(0, str(HERE / "src"))
os.chdir(HERE)

CST = timezone8 = timedelta(hours=8)


def now_cst() -> datetime:
    return datetime.utcnow() + CST


def in_window(t: datetime) -> bool:
    if t.weekday() >= 5:
        return False
    hm = t.hour * 60 + t.minute
    return (9 * 60 + 25 <= hm <= 11 * 60 + 35) or (12 * 60 + 55 <= hm <= 15 * 60 + 5)


def main() -> int:
    t = now_cst()
    stamp = t.strftime("%Y-%m-%d %H:%M:%S")
    if not os.environ.get("FORCE") and not in_window(t):
        print(f"[{stamp}] 不在盘中窗口（09:25–11:35 / 12:55–15:05），跳过")
        return 0
    print(f"[{stamp}] 开始一轮")

    import live_rank

    t0 = time.time()
    payload = live_rank.run(400, 60)
    live_rank.save(payload)
    if os.environ.get("DRY"):
        print("[DRY] 跳过推送")
    else:
        live_rank.publish()
    print(f"[{stamp}] 完成，耗时 {time.time() - t0:.0f}s，"
          f"A股可买 {payload['可买']} / 港股可买 {payload['港股可买']} / "
          f"资金流口径 {payload['资金流口径']} / 池子 {payload['池子']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
