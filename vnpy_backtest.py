"""
vnpy 回测主程序

架构:
  1. TDX 筛选管线 → 每日买入信号
  2. 为每个标的创建独立 vnpy BacktestingEngine
  3. 逐分钟线驱动策略买卖
  4. 汇总统计并输出报告
"""
import sys
import os
import time
from datetime import datetime, timedelta
from typing import List, Dict, Set
from collections import defaultdict

import pandas as pd
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from config import *
from data_fetcher import (
    init_tq, get_daily_kline, get_minute_kline,
    minute_kline_to_dataframe, get_stock_info_batch,
    get_index_minute_kline, get_trading_days
)
from intraday_analyzer import check_intraday_pattern
from vnpy_data_adapter import minute_df_to_bars, tdx_to_vt_symbol

# vnpy
from vnpy.trader.constant import Interval
from vnpy.trader.object import BarData
from vnpy_ctastrategy.backtesting import BacktestingEngine
import vnpy_strategy
from vnpy_strategy import TdxIntradayStrategy


# ============================================================
# 辅助函数
# ============================================================

def _is_main_board_code(code: str) -> bool:
    code_num = code.replace('.SH', '').replace('.SZ', '').replace('.BJ', '')
    try:
        num = int(code_num)
        if 300000 <= num <= 399999 or 688000 <= num <= 689999:
            return False
        if 800000 <= num <= 899999:
            return False
        return True
    except ValueError:
        return False


def _check_limit_up_20d(close_s: pd.Series, high_s: pd.Series) -> bool:
    if len(close_s) < 2:
        return False
    close_s = close_s.sort_index()
    high_s = high_s.sort_index()
    rc = close_s.tail(LIMIT_UP_DAYS + 1)
    rh = high_s.tail(LIMIT_UP_DAYS + 1)
    gains = rc.pct_change() * 100
    for i in range(1, len(rc)):
        if gains.iloc[i] >= 9.5 and rc.iloc[i] / rh.iloc[i] >= 0.998:
            return True
    return False


def _get_close_at_time(minute_df, check_time):
    hour, minute = map(int, check_time.split(':'))
    target = hour * 60 + minute
    for idx in minute_df.index:
        ts = str(idx)
        if len(ts) >= 4:
            try:
                h, m = int(ts[:2]), int(ts[2:4])
                if h * 60 + m >= target:
                    return float(minute_df.loc[idx, 'Close'])
            except (ValueError, KeyError):
                continue
    if not minute_df.empty:
        return float(minute_df['Close'].iloc[-1])
    return None


# ============================================================
# 回测主类
# ============================================================

class VnpyBacktestRunner:

    def __init__(self):
        self.tq = None
        self.trading_days: List[str] = []
        self.stock_universe: List[str] = []
        self.signals: Dict[str, List[dict]] = defaultdict(list)
        # 按标的存储 BarData
        self.bars_by_symbol: Dict[str, List[BarData]] = defaultdict(list)

    # ============================================================
    # Phase 1: 初始化
    # ============================================================

    def initialize(self):
        print("[Phase 1] 初始化...")
        self.tq = init_tq(os.path.abspath(__file__))

        self.trading_days = get_trading_days(self.tq, BACKTEST_START, BACKTEST_END)
        print(f"  交易日: {len(self.trading_days)} 天 "
              f"({self.trading_days[0]} ~ {self.trading_days[-1]})")

        if STOCK_UNIVERSE in ('5', '50', '25', '24', '26', '27'):
            raw = self.tq.get_stock_list(market=STOCK_UNIVERSE)
        else:
            try:
                raw = self.tq.get_stock_list_in_sector(
                    block_code=STOCK_UNIVERSE, list_type=0)
            except Exception:
                raw = self.tq.get_stock_list(market='50')
        self.stock_universe = [s for s in raw if _is_main_board_code(s)]
        print(f"  股票池: {len(self.stock_universe)} 只主板股")

    # ============================================================
    # Phase 2: 筛选
    # ============================================================

    def run_screening(self):
        print(f"\n[Phase 2] 逐日筛选 ({len(self.trading_days)} 天)...")

        for i, date_str in enumerate(self.trading_days):
            if i == 0:
                continue

            ext_start = (datetime.strptime(date_str, "%Y%m%d") -
                         timedelta(days=60)).strftime("%Y%m%d")

            raw = get_daily_kline(
                self.tq, self.stock_universe,
                start_time=ext_start, end_time=date_str,
                dividend_type='front'
            )
            if not raw or 'Close' not in raw:
                continue

            close_df = raw['Close'].astype(float)

            # --- 涨幅筛选 ---
            candidates, today_closes = [], {}
            for code in close_df.columns:
                if date_str not in close_df.index:
                    continue
                pos = close_df.index.get_loc(date_str)
                tc = float(close_df[code].iloc[pos])
                pc = float(close_df[code].iloc[pos - 1]) if pos > 0 else tc
                gain = (tc - pc) / pc * 100
                if GAIN_MIN <= gain <= GAIN_MAX:
                    candidates.append(code)
                    today_closes[code] = tc

            if not candidates:
                continue

            # --- 基础信息 ---
            stock_infos = get_stock_info_batch(
                self.tq, candidates,
                fields=['ActiveCapital', 'J_zgb', 'IsSTGP']
            )

            # --- 综合筛选 ---
            passed = []
            for code in candidates:
                if code not in stock_infos:
                    continue
                info = stock_infos[code]
                if info.get('IsSTGP') == '1':
                    continue
                close = today_closes[code]

                try:
                    zgb = float(info.get('J_zgb', 0))
                    if not (MARKET_CAP_MIN <= close * zgb / 10000 <= MARKET_CAP_MAX):
                        continue
                    fsh = float(info.get('ActiveCapital', 0))
                    if fsh <= 0:
                        continue
                    pos = close_df.index.get_loc(date_str)
                    vol = float(raw['Volume'][code].iloc[pos])
                    if not (TURNOVER_MIN <= vol / (fsh * 100) * 100 <= TURNOVER_MAX):
                        continue
                    vol_s = raw['Volume'][code].astype(float)
                    avg5 = vol_s.iloc[max(0, pos - 5):pos].mean() if pos > 0 else vol_s.iloc[pos]
                    if vol / avg5 <= VOLUME_RATIO_MIN:
                        continue
                    cs = raw['Close'][code].astype(float)
                    hs = raw['High'][code].astype(float) if (
                        'High' in raw and code in raw['High'].columns) else cs
                    if not _check_limit_up_20d(cs, hs):
                        continue
                except (ValueError, TypeError, KeyError):
                    continue

                passed.append(code)

            if not passed:
                continue

            # --- 分钟线 + 日内形态 ---
            self.tq.refresh_kline(stock_list=passed[:10], period='1m')
            minute_data = {}
            for bi in range(0, len(passed), 20):
                batch = passed[bi:bi + 20]
                try:
                    rm = get_minute_kline(self.tq, batch, date_str)
                    for code in batch:
                        df = minute_kline_to_dataframe(rm, code)
                        if not df.empty:
                            minute_data[code] = df
                except Exception:
                    continue
                time.sleep(0.03)

            idx_min = {}
            for mkt in ['SH', 'SZ']:
                try:
                    df = get_index_minute_kline(
                        self.tq, INDEX_MAP[mkt], date_str)
                    if not df.empty:
                        idx_min[mkt] = df
                except Exception:
                    pass

            day_sigs = []
            for code in passed:
                if code not in minute_data:
                    continue
                mkt = 'SH' if '.SH' in code else 'SZ'
                p1, _ = check_intraday_pattern(minute_data[code],
                                                idx_min.get(mkt), "14:30")
                if not p1:
                    continue
                p2, _ = check_intraday_pattern(minute_data[code],
                                                idx_min.get(mkt), "14:54")
                if not p2:
                    continue
                bp = _get_close_at_time(minute_data[code], "14:54")
                if bp is None:
                    continue
                day_sigs.append({
                    'tdx_code': code,
                    'vt_symbol': tdx_to_vt_symbol(code),
                    'buy_price': bp,
                })

            if day_sigs:
                self.signals[date_str] = day_sigs[:MAX_POSITIONS]

            if (i + 1) % 5 == 0:
                total = sum(len(v) for v in self.signals.values())
                print(f"  [{i+1}/{len(self.trading_days)}] "
                      f"累计信号: {total}")

        total = sum(len(v) for v in self.signals.values())
        print(f"\n[Phase 2] 完成: {total} 个信号, "
              f"{len(self.signals)} 个交易日有信号")

    # ============================================================
    # Phase 3: 收集 BarData
    # ============================================================

    def collect_bars(self):
        print(f"\n[Phase 3] 收集分钟线...")

        needed: Dict[str, Set[str]] = defaultdict(set)

        for ds, sigs in self.signals.items():
            for sig in sigs:
                code = sig['tdx_code']
                needed[code].add(ds)
                if ds in self.trading_days:
                    idx = self.trading_days.index(ds)
                    if idx + 1 < len(self.trading_days):
                        needed[code].add(self.trading_days[idx + 1])

        total_dates = sum(len(v) for v in needed.values())
        done = 0

        for code, dates in needed.items():
            vt = tdx_to_vt_symbol(code)
            for ds in sorted(dates):
                try:
                    rm = get_minute_kline(self.tq, [code], ds)
                    df = minute_kline_to_dataframe(rm, code)
                    if not df.empty:
                        bars = minute_df_to_bars(code, df)
                        self.bars_by_symbol[vt].extend(bars)
                except Exception:
                    continue
                done += 1
                time.sleep(0.02)
            # 按时间排序
            self.bars_by_symbol[vt].sort(key=lambda b: b.datetime)

        n_sym = len(self.bars_by_symbol)
        n_bars = sum(len(v) for v in self.bars_by_symbol.values())
        print(f"  完成: {n_sym} 个标的, {n_bars} 条 BarData")

    # ============================================================
    # Phase 4: vnpy 回测
    # ============================================================

    def run_vnpy_backtest(self):
        print(f"\n[Phase 4] vnpy 回测...")

        # 注入全局信号
        vnpy_strategy.SIGNAL_MAP = self.signals
        vnpy_strategy.SURGE_PCT = SURGE_PCT
        vnpy_strategy.PULLBACK_PCT = PULLBACK_PCT

        all_trade_records = []
        all_stats = []

        for vt_symbol, bars in sorted(self.bars_by_symbol.items()):
            if not bars:
                continue

            print(f"\n  [{vt_symbol}] {len(bars)} 条 BarData...")

            engine = BacktestingEngine()
            engine.set_parameters(
                vt_symbol=vt_symbol,
                interval=Interval.MINUTE,
                start=bars[0].datetime,
                rate=FEES,
                slippage=SLIPPAGE,
                size=100,
                pricetick=0.01,
                capital=INIT_CASH,
            )

            engine.add_strategy(TdxIntradayStrategy, {})

            for bar in bars:
                engine.new_bar(bar)

            try:
                engine.calculate_result()
                stats = engine.calculate_statistics()
            except Exception as e:
                print(f"    统计计算失败: {e}")
                continue

            if stats:
                all_stats.append((vt_symbol, stats))
                trades = stats.get('total_trades', 0)
                net_pnl = stats.get('total_net_pnl', 0)
                win_rate = stats.get('win_rate', 0)
                print(f"    交易{trades}笔, 净盈亏{net_pnl:.2f}, "
                      f"胜率{win_rate:.1%}")

        # 汇总
        self._print_aggregate(all_stats)

    def _print_aggregate(self, all_stats):
        print(f"\n{'='*60}")
        print(f"汇总统计报告")
        print(f"{'='*60}")
        print(f"回测区间: {BACKTEST_START} ~ {BACKTEST_END}")
        print(f"股票池: {len(self.stock_universe)} 只主板股")
        print(f"信号日: {len(self.signals)} 天")
        print(f"标的数: {len(all_stats)}")

        if not all_stats:
            print("\n无交易记录")
            return

        total_trades = sum(s.get('total_trades', 0) for _, s in all_stats)
        total_pnl = sum(s.get('total_net_pnl', 0) for _, s in all_stats)
        total_return = total_pnl / INIT_CASH * 100 if INIT_CASH > 0 else 0
        wins = sum(s.get('profit_trades', 0) for _, s in all_stats)
        losses = sum(s.get('loss_trades', 0) for _, s in all_stats)

        print(f"总交易: {total_trades} 笔")
        print(f"总净盈亏: {total_pnl:,.2f}")
        print(f"总收益率: {total_return:+.2f}%")
        print(f"盈利笔数: {wins}")
        print(f"亏损笔数: {losses}")
        if total_trades > 0:
            print(f"胜率: {wins/total_trades*100:.1f}%")

        # 按标的详情
        print(f"\n--- 按标的详情 ---")
        for vt, stats in sorted(all_stats, key=lambda x: -x[1].get('total_net_pnl', 0)):
            t = stats.get('total_trades', 0)
            pnl = stats.get('total_net_pnl', 0)
            wr = stats.get('win_rate', 0)
            if t > 0:
                print(f"  {vt}: {t}笔, PnL={pnl:.2f}, 胜率={wr:.1%}")

        # 记录
        self._aggregate_stats = {
            'total_trades': total_trades,
            'total_pnl': total_pnl,
            'total_return': total_return,
            'wins': wins,
            'losses': losses,
        }

        # 导出
        self._export_results(all_stats)

    def _export_results(self, all_stats):
        rows = []
        for vt, stats in all_stats:
            rows.append({
                'vt_symbol': vt,
                'total_trades': stats.get('total_trades', 0),
                'total_net_pnl': stats.get('total_net_pnl', 0),
                'win_rate': stats.get('win_rate', 0),
                'max_drawdown': stats.get('max_ddpercent', 0),
                'sharpe_ratio': stats.get('sharpe_ratio', 0),
                'profit_trades': stats.get('profit_trades', 0),
                'loss_trades': stats.get('loss_trades', 0),
            })
        if rows:
            out = os.path.join(os.path.dirname(__file__), 'vnpy_stats.csv')
            pd.DataFrame(rows).to_csv(out, index=False, encoding='utf-8-sig')
            print(f"\n统计已导出: vnpy_stats.csv")

    def close(self):
        if self.tq:
            try:
                self.tq.close()
            except Exception:
                pass


def main():
    runner = VnpyBacktestRunner()
    try:
        runner.initialize()
        runner.run_screening()

        if not runner.signals:
            print("\n无交易信号。可尝试:")
            print("  - 放宽 config.py 中的筛选条件")
            print("  - 增大 STOCK_UNIVERSE (如改用 '5'=全部A股)")
            return

        runner.collect_bars()
        runner.run_vnpy_backtest()
    finally:
        runner.close()


if __name__ == '__main__':
    main()
