"""
回测引擎 —— 逐日模拟，杜绝未来数据

优化流程（全市场可运行）：
  对每个交易日 T:
    1. 获取股票池日线数据 → 快速过滤涨幅 3-5%
    2. 对涨幅通过的股票获取基础信息 → 过滤市值/换手率
    3. 检查 20 日涨停 + 量比
    4. 对通过的股票获取当日分钟线
    5. 14:30 检查日内形态 → 14:54 最终确认
    6. 次日模拟卖出（冲高回落 or 开盘卖出）
"""
import sys
import os
import time
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from typing import List, Dict, Tuple, Optional, Set
from collections import defaultdict

from config import (
    BACKTEST_START, BACKTEST_END, STOCK_UNIVERSE,
    GAIN_MIN, GAIN_MAX, LIMIT_UP_DAYS, VOLUME_RATIO_MIN,
    TURNOVER_MIN, TURNOVER_MAX, MARKET_CAP_MIN, MARKET_CAP_MAX,
    SCAN_HOUR, SCAN_MINUTE, BUY_HOUR, BUY_MINUTE,
    SURGE_PCT, PULLBACK_PCT, TDX_ROOT, INDEX_MAP,
    INIT_CASH, MAX_POSITIONS, POSITION_SIZE, FEES, SLIPPAGE
)
from data_fetcher import (
    init_tq, get_daily_kline, get_minute_kline,
    minute_kline_to_dataframe, get_stock_info_batch,
    get_index_minute_kline, get_trading_days
)
from intraday_analyzer import (
    check_intraday_pattern, simulate_next_day_exit
)


def _is_main_board_code(code: str) -> bool:
    """快速判断主板股（排除创业板/科创板/北交所）"""
    code_num = code.replace('.SH', '').replace('.SZ', '').replace('.BJ', '')
    try:
        num = int(code_num)
        if 300000 <= num <= 399999:
            return False
        if 688000 <= num <= 689999:
            return False
        if 800000 <= num <= 899999:
            return False
        return True
    except ValueError:
        return False


def _check_limit_up_20d(close_s: pd.Series, high_s: pd.Series) -> bool:
    """检查最近20个交易日内是否有涨停"""
    if len(close_s) < 2:
        return False
    # 确保按时间升序
    close_s = close_s.sort_index()
    high_s = high_s.sort_index()
    # 取最近 LIMIT_UP_DAYS+1 天
    recent_close = close_s.tail(LIMIT_UP_DAYS + 1)
    recent_high = high_s.tail(LIMIT_UP_DAYS + 1)
    # 每日涨幅
    gains = recent_close.pct_change() * 100
    # 涨停条件：涨幅>=9.5% 且 收盘接近最高价
    for i in range(1, len(recent_close)):
        if gains.iloc[i] >= 9.5:
            if recent_close.iloc[i] / recent_high.iloc[i] >= 0.998:
                return True
    return False


# ============================================================
# 回测引擎
# ============================================================

class BacktestEngine:
    def __init__(self, start_date: str, end_date: str):
        self.start_date = start_date
        self.end_date = end_date
        self.tq = None
        self.trading_days: List[str] = []
        self.stock_universe: List[str] = []
        self.trades: List[Dict] = []
        self.daily_equity: List[Dict] = []

    def initialize(self):
        """初始化"""
        print("[初始化] 连接通达信...")
        self.tq = init_tq()
        self.tq.initialize(__file__)

        print("[初始化] 获取交易日历...")
        self.trading_days = get_trading_days(self.tq, self.start_date, self.end_date)
        print(f"  共 {len(self.trading_days)} 个交易日")
        print(f"  首日: {self.trading_days[0]}, 末日: {self.trading_days[-1]}")

        # 股票池
        print(f"[初始化] 股票池参数: STOCK_UNIVERSE='{STOCK_UNIVERSE}'")
        if STOCK_UNIVERSE in ('5', '50', '25', '24', '26', '27'):
            # market 编号
            raw_stocks = self.tq.get_stock_list(market=STOCK_UNIVERSE)
        else:
            # 板块名称
            try:
                raw_stocks = self.tq.get_stock_list_in_sector(
                    block_code=STOCK_UNIVERSE, list_type=0
                )
            except Exception:
                print(f"  板块'{STOCK_UNIVERSE}'无效，回退到沪深A股")
                raw_stocks = self.tq.get_stock_list(market='50')
        self.stock_universe = [s for s in raw_stocks if _is_main_board_code(s)]
        print(f"  股票池: {len(self.stock_universe)} 只主板股")

    # ============================================================
    # 单日筛选
    # ============================================================

    def screen_for_day(self, date_str: str) -> List[Dict]:
        """
        对单个交易日执行完整筛选

        返回: [{'code':..., 'buy_price':..., ...}, ...]
        """
        print(f"\n  [{date_str}] 开始筛选...")

        # 需要足够长的历史日线用于涨停回溯
        ext_start = (datetime.strptime(date_str, "%Y%m%d") -
                     timedelta(days=60)).strftime("%Y%m%d")

        # Step 1: 获取日线数据
        print(f"    获取日线数据 ({len(self.stock_universe)} 只)...")
        raw = get_daily_kline(
            self.tq, self.stock_universe,
            start_time=ext_start, end_time=date_str,
            dividend_type='front'
        )

        if not raw or 'Close' not in raw:
            print(f"    [无日线数据]")
            return []

        close_df = raw['Close'].astype(float)
        n_stocks = len(close_df.columns)
        print(f"    日线: {n_stocks} 只有效股票")

        # Step 2: 快速涨幅过滤 (只需日线收盘价)
        candidates = []
        today_closes = {}
        prev_closes = {}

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
                prev_closes[code] = pc

        print(f"    涨幅 {GAIN_MIN}%-{GAIN_MAX}%: {len(candidates)} 只")

        if not candidates:
            return []

        # Step 3: 获取业务信息 (仅对涨幅通过的股票)
        stock_infos = get_stock_info_batch(
            self.tq, candidates,
            fields=['ActiveCapital', 'J_zgb', 'Name', 'IsSTGP']
        )
        print(f"    基础信息: {len(stock_infos)} 只")

        # Step 4: 市值 + 换手率 + 量比 + 涨停检查
        passed = []
        for code in candidates:
            if code not in stock_infos:
                continue
            info = stock_infos[code]
            close = today_closes[code]

            # ST 过滤
            if info.get('IsSTGP') == '1':
                continue

            # 市值过滤
            try:
                zgb = float(info.get('J_zgb', 0))
                mcap = close * zgb / 10000  # 亿元
                if not (MARKET_CAP_MIN <= mcap <= MARKET_CAP_MAX):
                    continue
            except (ValueError, TypeError):
                continue

            # 换手率过滤
            try:
                float_shares = float(info.get('ActiveCapital', 0))
                if float_shares <= 0:
                    continue
                pos = close_df.index.get_loc(date_str)
                vol = float(raw['Volume'][code].iloc[pos]) if (
                    'Volume' in raw and code in raw['Volume'].columns
                ) else 0
                turnover = vol / (float_shares * 100) * 100
                if not (TURNOVER_MIN <= turnover <= TURNOVER_MAX):
                    continue
            except (ValueError, TypeError, KeyError):
                continue

            # 量比过滤
            try:
                pos = close_df.index.get_loc(date_str)
                vol_s = raw['Volume'][code].astype(float)
                if pos > 0:
                    avg_5d = vol_s.iloc[max(0, pos - 5):pos].mean()
                else:
                    avg_5d = vol_s.iloc[pos]
                today_vol = float(vol_s.iloc[pos])
                vr = today_vol / avg_5d if avg_5d > 0 else 1.0
                if vr <= VOLUME_RATIO_MIN:
                    continue
            except (ValueError, TypeError, KeyError):
                continue

            # 20日涨停检查
            try:
                close_s = raw['Close'][code].astype(float)
                high_s = raw['High'][code].astype(float) if (
                    'High' in raw and code in raw['High'].columns
                ) else close_s
                if not _check_limit_up_20d(close_s, high_s):
                    continue
            except Exception:
                continue

            passed.append(code)

        print(f"    综合筛选后: {len(passed)} 只")

        if not passed:
            return []

        # Step 5: 获取分钟线 + 日内形态检查
        print(f"    获取分钟线 ({len(passed)} 只)...")

        # 刷新分钟线缓存
        self.tq.refresh_kline(stock_list=passed[:10], period='1m')
        time.sleep(0.5)

        # 获取当日分钟线
        minute_data = {}
        batch_size = 20
        for i in range(0, len(passed), batch_size):
            batch = passed[i:i + batch_size]
            try:
                raw_min = get_minute_kline(self.tq, batch, date_str)
                for code in batch:
                    df = minute_kline_to_dataframe(raw_min, code)
                    if not df.empty:
                        minute_data[code] = df
            except Exception:
                continue
            time.sleep(0.1)

        print(f"    分钟线获取: {len(minute_data)} 只")

        # 获取大盘指数分钟线
        index_minute = {}
        for mkt in ['SH', 'SZ']:
            idx_code = INDEX_MAP.get(mkt, '000001.SH')
            try:
                idx_df = get_index_minute_kline(self.tq, idx_code, date_str)
                if not idx_df.empty:
                    index_minute[mkt] = idx_df
            except Exception:
                continue

        # Step 6: 日内形态确认
        confirmed = []

        for code in passed:
            if code not in minute_data:
                continue

            min_df = minute_data[code]
            mkt = 'SH' if '.SH' in code else 'SZ'
            idx_df = index_minute.get(mkt)

            # 14:30 预检
            passed_1430, _ = check_intraday_pattern(min_df, idx_df, "14:30")
            if not passed_1430:
                continue

            # 14:54 最终确认
            passed_1454, _ = check_intraday_pattern(min_df, idx_df, "14:54")
            if not passed_1454:
                continue

            # 获取买入价
            buy_price = self._get_close_at_time(min_df, "14:54")
            if buy_price is None or buy_price <= 0:
                continue

            confirmed.append({
                'code': code,
                'buy_price': buy_price,
                'buy_date': date_str,
            })

        print(f"    日内形态确认: {len(confirmed)} 只")
        return confirmed

    def _get_close_at_time(self, minute_df: pd.DataFrame, check_time: str) -> Optional[float]:
        """获取指定时刻的收盘价"""
        hour, minute = map(int, check_time.split(':'))
        target_mins = hour * 60 + minute

        for idx in minute_df.index:
            time_str = str(idx)
            if len(time_str) >= 4:
                try:
                    t_h = int(time_str[:2])
                    t_m = int(time_str[2:4])
                    if t_h * 60 + t_m >= target_mins:
                        return float(minute_df.loc[idx, 'Close'])
                except (ValueError, KeyError):
                    continue
        if not minute_df.empty:
            return float(minute_df['Close'].iloc[-1])
        return None

    # ============================================================
    # 次日卖出
    # ============================================================

    def execute_exit(self, signal: Dict, next_date: str) -> Dict:
        """执行次日卖出"""
        code = signal['code']
        buy_price = signal['buy_price']

        try:
            raw = get_minute_kline(self.tq, [code], next_date)
            next_df = minute_kline_to_dataframe(raw, code)
        except Exception:
            signal['exit_price'] = buy_price
            signal['exit_type'] = 'data_error'
            signal['return_pct'] = 0.0
            return signal

        if next_df.empty:
            signal['exit_price'] = buy_price
            signal['exit_type'] = 'no_next_day_data'
            signal['return_pct'] = 0.0
            return signal

        exit_price, exit_type, exit_info = simulate_next_day_exit(next_df, buy_price)

        signal['exit_price'] = exit_price
        signal['exit_type'] = exit_type
        signal['return_pct'] = exit_info['return_pct']
        signal['exit_date'] = next_date
        signal['exit_info'] = exit_info

        return signal

    # ============================================================
    # 主循环
    # ============================================================

    def run(self):
        self.initialize()

        print(f"\n{'='*60}")
        print(f"回测: {self.start_date} -> {self.end_date}")
        print(f"交易日: {len(self.trading_days)} 天, 股票池: {len(self.stock_universe)} 只")
        print(f"{'='*60}")

        all_signals = []
        cash = INIT_CASH
        positions = []

        for i, date_str in enumerate(self.trading_days):
            # 跳过第一天
            if i == 0:
                continue

            # 卖出昨日持仓
            if positions:
                for sig in positions:
                    sig = self.execute_exit(sig, date_str)
                    all_signals.append(sig)
                    proceeds = sig['exit_price'] * sig.get('shares', 100) * (1 - FEES)
                    cash += proceeds
                    print(f"  [卖出] {sig['code']} "
                          f"{sig['buy_price']:.2f}->{sig['exit_price']:.2f} "
                          f"({sig['return_pct']:+.2f}%) [{sig['exit_type']}]")
                positions = []

            # 选股
            confirmed = self.screen_for_day(date_str)

            # 限仓
            confirmed = confirmed[:MAX_POSITIONS]

            if confirmed:
                per_cash = cash * POSITION_SIZE
                for sig in confirmed:
                    shares = max(
                        int(per_cash / sig['buy_price'] / 100) * 100, 100
                    )
                    cost = shares * sig['buy_price'] * (1 + FEES)
                    if cost <= cash:
                        sig['shares'] = shares
                        sig['cost'] = cost
                        cash -= cost
                        positions.append(sig)
                        print(f"  [买入] {sig['code']} @ {sig['buy_price']:.2f} "
                              f"x{shares}股 = {cost:.2f}")

            # 每日权益
            holdings_value = sum(
                s.get('shares', 100) * s['buy_price'] for s in positions
            )
            self.daily_equity.append({
                'date': date_str,
                'equity': cash + holdings_value,
                'positions': len(positions)
            })

            # 进度
            if (i + 1) % 5 == 0:
                print(f"\n--- 进度 {i+1}/{len(self.trading_days)} | "
                      f"交易 {len(all_signals)} 笔 ---")

        # 清仓
        if positions:
            for sig in positions:
                sig['exit_price'] = sig['buy_price']
                sig['exit_type'] = 'force_close'
                sig['return_pct'] = 0.0
                sig['exit_date'] = self.trading_days[-1]
                all_signals.append(sig)
                cash += sig['exit_price'] * sig.get('shares', 100) * (1 - FEES)

        self.trades = all_signals
        self._print_summary(cash)

    # ============================================================
    # 统计
    # ============================================================

    def _print_summary(self, final_cash: float):
        trades = self.trades
        print(f"\n{'='*60}")
        print(f"回测统计报告")
        print(f"{'='*60}")

        if not trades:
            print("无交易信号")
            return

        returns = [t['return_pct'] for t in trades]
        wins = [r for r in returns if r > 0]
        losses = [r for r in returns if r <= 0]

        total_return = (final_cash - INIT_CASH) / INIT_CASH * 100

        print(f"区间: {self.start_date} ~ {self.end_date}")
        print(f"交易日: {len(self.trading_days)}")
        print(f"总交易: {len(trades)} 笔")
        print(f"初始资金: {INIT_CASH:,.0f}")
        print(f"最终资金: {final_cash:,.0f}")
        print(f"总收益率: {total_return:+.2f}%")
        print(f"胜率: {len(wins)/len(trades)*100:.1f}% ({len(wins)}/{len(trades)})")
        print(f"平均收益: {np.mean(returns):+.2f}%")
        print(f"最大盈利: {max(returns):+.2f}%")
        print(f"最大亏损: {min(returns):+.2f}%")
        if wins:
            print(f"平均盈利: {np.mean(wins):+.2f}%")
        if losses:
            print(f"平均亏损: {np.mean(losses):+.2f}%")

        # 卖出类型
        exit_types = defaultdict(list)
        for t in trades:
            exit_types[t.get('exit_type', 'unknown')].append(t['return_pct'])
        print(f"\n卖出类型:")
        for et, rets in sorted(exit_types.items()):
            print(f"  {et}: {len(rets)}笔, 平均{np.mean(rets):+.2f}%")

        # 月度
        print(f"\n月度:")
        monthly = defaultdict(list)
        for t in trades:
            monthly[t['buy_date'][:6]].append(t['return_pct'])
        for m in sorted(monthly):
            rets = monthly[m]
            print(f"  {m[:4]}-{m[4:]}: {len(rets)}笔, "
                  f"胜率{len([r for r in rets if r>0])/len(rets)*100:.0f}%, "
                  f"平均{np.mean(rets):+.2f}%")

        # 最大回撤
        equities = [e['equity'] for e in self.daily_equity]
        if equities:
            peak = equities[0]
            max_dd = 0.0
            for eq in equities:
                if eq > peak:
                    peak = eq
                dd = (peak - eq) / peak * 100
                max_dd = max(max_dd, dd)
            print(f"\n最大回撤: {max_dd:.2f}%")
            print(f"最高权益: {max(equities):,.0f}")

    def export_results(self, output_dir: str = None):
        """导出CSV"""
        if output_dir is None:
            output_dir = os.path.dirname(os.path.abspath(__file__))

        if self.trades:
            pd.DataFrame(self.trades).to_csv(
                os.path.join(output_dir, 'trades_detail.csv'),
                index=False, encoding='utf-8-sig'
            )
            print(f"\n交易明细已导出: trades_detail.csv")

        if self.daily_equity:
            pd.DataFrame(self.daily_equity).to_csv(
                os.path.join(output_dir, 'equity_curve.csv'),
                index=False, encoding='utf-8-sig'
            )
            print(f"资金曲线已导出: equity_curve.csv")

    def close(self):
        if self.tq:
            try:
                self.tq.close()
            except Exception:
                pass


def main():
    engine = BacktestEngine(BACKTEST_START, BACKTEST_END)
    try:
        engine.run()
        engine.export_results()
    finally:
        engine.close()


if __name__ == '__main__':
    main()
