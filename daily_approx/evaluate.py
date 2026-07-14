"""
精度评估：分钟级 vs 日线近似
===============================
取分钟线已有的71天，同时用分钟线和日线近似两套方法筛选，
对比差异。
"""
import sys, os, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from collections import defaultdict

from data_fetcher import (
    init_tq, get_daily_kline, get_minute_kline,
    minute_kline_to_dataframe, get_trading_days
)
from config import (
    BACKTEST_START, BACKTEST_END, STOCK_UNIVERSE,
    GAIN_MIN, GAIN_MAX, SURGE_PCT, PULLBACK_PCT, INDEX_MAP
)
from intraday_analyzer import (
    compute_vwap_curve, check_above_vwap,
    check_new_high_pullback, check_intraday_pattern
)

def _simulate_exit_minute(minute_df, buy_price):
    """从main.py复制的次日卖出逻辑"""
    open_price = float(minute_df['Open'].iloc[0])
    high_of_day = float(minute_df['High'].max())
    max_gain = (high_of_day - buy_price) / buy_price * 100
    if max_gain >= SURGE_PCT:
        high_idx = minute_df['High'].astype(float).idxmax()
        try:
            high_pos = minute_df.index.get_loc(high_idx)
        except KeyError:
            pos_list = list(minute_df.index)
            high_pos = pos_list.index(high_idx) if high_idx in pos_list else 0
        if high_pos < len(minute_df) - 1:
            post = minute_df.iloc[high_pos + 1:]
            for _, row in post.iterrows():
                drop = (high_of_day - float(row['Close'])) / high_of_day * 100
                if drop >= PULLBACK_PCT:
                    return float(row['Close']), 'surge_pullback'
        return float(minute_df['Close'].iloc[-1]), 'surge_hold'
    return open_price, 'open_sell'


# ============================================
# 1. 数据
# ============================================
print("=" * 60)
print("精度评估：分钟线 vs 日线近似")
print("=" * 60)

tq = init_tq(os.path.abspath(__file__))

# 股票池：取100只样本防太慢
raw = tq.get_stock_list(market=STOCK_UNIVERSE)
def is_main(c):
    n = c.replace('.SH','').replace('.SZ','').replace('.BJ','')
    try:
        n = int(n)
        return not (300000 <= n <= 399999 or 688000 <= n <= 689999 or 800000 <= n <= 899999)
    except:
        return False
universe = [s for s in raw if is_main(s)]

# 随机采样（小样本快速评估）
np.random.seed(42)
sample = np.random.choice(universe, min(50, len(universe)), replace=False).tolist()
print(f"样本: {len(sample)} 只主板股")

trading_days = get_trading_days(tq, BACKTEST_START, BACKTEST_END)
# 取5天做评估
eval_days = trading_days[20:25]
print(f"评估区间: {eval_days[0]} ~ {eval_days[-1]} ({len(eval_days)}天)")

# ============================================
# 2. 评估函数
# ============================================
results = {
    'buy_price_diff_pct': [],
    'vwap_above_match': [],
    'nh_pullback_match': [],
    'exit_price_diff_pct': [],
    'exit_type_match': [],
    'sample_codes': [],
    'sample_dates': [],
}

def daily_above_vwap(row):
    """日线近似VWAP上方: (Close-Low)/(High-Low) 是否 > 0.5"""
    if row['High'] <= row['Low']:
        return False
    return (row['Close'] - row['Low']) / (row['High'] - row['Low']) > 0.5

def daily_newhigh_pullback(row):
    """日线近似新高回踩: 当日最高出现在午后?(无法判断)，用收盘/最高近似"""
    if row['High'] <= 0:
        return False
    return (row['Close'] / row['High']) >= 0.97  # 收盘接近最高

def daily_exit(next_day_row, buy_price):
    """日线近似次日卖出"""
    open_p = next_day_row['Open']
    high_p = next_day_row['High']
    close_p = next_day_row['Close']

    max_gain = (high_p - buy_price) / buy_price * 100
    if max_gain >= SURGE_PCT:
        # 冲高了，判断是否回落: 收盘是否低于 最高*(1-pullback%)
        if close_p < high_p * (1 - PULLBACK_PCT / 100):
            return close_p, 'surge_pullback'
        else:
            return close_p, 'surge_hold'
    else:
        return open_p, 'open_sell'

# ============================================
# 3. 逐日逐股对比
# ============================================
print("\n逐日对比...")
total_compared = 0

for date_str in eval_days:
    # 预加载这天+次日的日线和分钟线
    ext_start = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=5)).strftime("%Y%m%d")
    daily_raw = get_daily_kline(tq, sample, start_time=ext_start, end_time=date_str)
    if not daily_raw or 'Close' not in daily_raw:
        continue

    # 找次日
    date_idx = trading_days.index(date_str)
    if date_idx + 1 >= len(trading_days):
        continue
    next_date = trading_days[date_idx + 1]
    next_daily_raw = get_daily_kline(tq, sample, start_time=next_date, end_time=next_date,
                                     dividend_type='front')

    # 分钟线
    minute_raw = get_minute_kline(tq, sample, date_str)

    next_minute_raw = None
    try:
        next_minute_raw = get_minute_kline(tq, sample, next_date)
    except:
        pass

    # 逐只对比
    daily_close = daily_raw['Close'].astype(float)
    daily_high = daily_raw['High'].astype(float) if 'High' in daily_raw else daily_close
    daily_low = daily_raw['Low'].astype(float) if 'Low' in daily_raw else daily_close
    daily_open = daily_raw['Open'].astype(float) if 'Open' in daily_raw else daily_close

    for code in sample:
        if code not in daily_close.columns or date_str not in daily_close.index:
            continue

        # --- 分钟线版本 ---
        min_df = minute_kline_to_dataframe(minute_raw, code) if minute_raw else pd.DataFrame()
        if min_df.empty:
            continue

        # 14:54买入价 (分钟)
        buy_1454 = None
        for idx in min_df.index:
            ts = str(idx)
            if len(ts) >= 4:
                try:
                    h, m = int(ts[:2]), int(ts[2:4])
                    if h * 60 + m >= 14 * 60 + 54:
                        buy_1454 = float(min_df.loc[idx, 'Close'])
                        break
                except:
                    continue
        if buy_1454 is None and not min_df.empty:
            buy_1454 = float(min_df['Close'].iloc[-1])

        # VWAP检查 (分钟)
        try:
            above_vwap_min, _ = check_above_vwap(min_df)
        except:
            above_vwap_min = False
        try:
            nh_pullback_min, _ = check_new_high_pullback(min_df)
        except:
            nh_pullback_min = False

        # 次日卖出 (分钟)
        next_min_df = minute_kline_to_dataframe(next_minute_raw, code) if next_minute_raw else pd.DataFrame()
        if not next_min_df.empty and buy_1454 and buy_1454 > 0:
            exit_min_price, exit_min_type = _simulate_exit_minute(next_min_df, buy_1454)
        else:
            exit_min_price, exit_min_type = 0, 'no_data'

        # --- 日线近似版本 ---
        pos = daily_close.index.get_loc(date_str)
        row = {
            'Close': float(daily_close[code].iloc[pos]),
            'High': float(daily_high[code].iloc[pos]) if code in daily_high.columns else float(daily_close[code].iloc[pos]),
            'Low': float(daily_low[code].iloc[pos]) if code in daily_low.columns else float(daily_close[code].iloc[pos]),
            'Open': float(daily_open[code].iloc[pos]) if code in daily_open.columns else float(daily_close[code].iloc[pos]),
        }
        buy_daily = row['Close']  # 日线用收盘价
        above_vwap_daily = daily_above_vwap(row)
        nh_pullback_daily = daily_newhigh_pullback(row)

        # 次日
        exit_daily_price, exit_daily_type = 0, 'no_data'
        if (next_daily_raw and 'Close' in next_daily_raw and
            code in next_daily_raw['Close'].columns and
            next_date in next_daily_raw['Close'].index):
            npos = next_daily_raw['Close'].index.get_loc(next_date)
            nrow = {
                'Open': float(next_daily_raw['Open'][code].iloc[npos]) if 'Open' in next_daily_raw and code in next_daily_raw['Open'].columns else float(next_daily_raw['Close'][code].iloc[npos]),
                'High': float(next_daily_raw['High'][code].iloc[npos]) if 'High' in next_daily_raw and code in next_daily_raw['High'].columns else float(next_daily_raw['Close'][code].iloc[npos]),
                'Low': float(next_daily_raw['Low'][code].iloc[npos]) if 'Low' in next_daily_raw and code in next_daily_raw['Low'].columns else float(next_daily_raw['Close'][code].iloc[npos]),
                'Close': float(next_daily_raw['Close'][code].iloc[npos]),
            }
            exit_daily_price, exit_daily_type = daily_exit(nrow, buy_daily)

        # --- 记录差异 ---
        if buy_1454 and buy_1454 > 0:
            diff = abs(buy_1454 - buy_daily) / buy_1454 * 100
            results['buy_price_diff_pct'].append(diff)
        if exit_min_price > 0 and exit_daily_price > 0:
            diff = abs(exit_min_price - exit_daily_price) / exit_min_price * 100
            results['exit_price_diff_pct'].append(diff)
        results['vwap_above_match'].append(above_vwap_min == above_vwap_daily)
        results['nh_pullback_match'].append(nh_pullback_min == nh_pullback_daily)
        results['exit_type_match'].append(exit_min_type == exit_daily_type)
        results['sample_codes'].append(code)
        results['sample_dates'].append(date_str)
        total_compared += 1

    print(f"  {date_str}: 已完成, 累计对比{total_compared}样本")

# ============================================
# 4. 结果
# ============================================
print(f"\n{'='*60}")
print(f"评估结果 (总样本: {total_compared})")
print(f"{'='*60}")

if total_compared == 0:
    print("无样本，请检查分钟线数据")
    tq.close()
    sys.exit(0)

# 买入价差异
buy_diffs = results['buy_price_diff_pct']
print(f"\n--- 买入价: 14:54(分钟) vs 收盘(日线) ---")
print(f"  样本数: {len(buy_diffs)}")
print(f"  平均差异: {np.mean(buy_diffs):.3f}%")
print(f"  中位数差异: {np.median(buy_diffs):.3f}%")
print(f"  最大差异: {np.max(buy_diffs):.3f}%")
print(f"  差异<0.1%: {sum(1 for d in buy_diffs if d < 0.1)}/{len(buy_diffs)} ({sum(1 for d in buy_diffs if d < 0.1)/len(buy_diffs)*100:.1f}%)")
print(f"  差异<0.5%: {sum(1 for d in buy_diffs if d < 0.5)}/{len(buy_diffs)} ({sum(1 for d in buy_diffs if d < 0.5)/len(buy_diffs)*100:.1f}%)")

# 卖出价差异
exit_diffs = results['exit_price_diff_pct']
print(f"\n--- 卖出价: 分钟 vs 日线 ---")
print(f"  样本数: {len(exit_diffs)}")
print(f"  平均差异: {np.mean(exit_diffs):.3f}%")
print(f"  中位数差异: {np.median(exit_diffs):.3f}%")
print(f"  最大差异: {np.max(exit_diffs):.3f}%")
print(f"  差异<0.5%: {sum(1 for d in exit_diffs if d < 0.5)}/{len(exit_diffs)} ({sum(1 for d in exit_diffs if d < 0.5)/len(exit_diffs)*100:.1f}%)")

# VWAP一致性
vwap_match = results['vwap_above_match']
print(f"\n--- VWAP上方判断 ---")
print(f"  一致率: {sum(vwap_match)}/{len(vwap_match)} ({sum(vwap_match)/len(vwap_match)*100:.1f}%)")

# 新高回踩一致性
nh_match = results['nh_pullback_match']
print(f"\n--- 新高回踩判断 ---")
print(f"  一致率: {sum(nh_match)}/{len(nh_match)} ({sum(nh_match)/len(nh_match)*100:.1f}%)")

# 卖出类型一致性
et_match = results['exit_type_match']
print(f"\n--- 卖出类型判断 ---")
print(f"  一致率: {sum(et_match)}/{len(et_match)} ({sum(et_match)/len(et_match)*100:.1f}%)")

# ============================================
# 5. 综合评估
# ============================================
print(f"\n{'='*60}")
print(f"综合结论")
print(f"{'='*60}")

# 计算如果改用日线，最终收益率会偏差多少
buy_impact = np.median(buy_diffs) if buy_diffs else 0
exit_impact = np.median(exit_diffs) if exit_diffs else 0
total_impact = buy_impact + exit_impact

print(f"买入价中位偏差: {buy_impact:.3f}%")
print(f"卖出价中位偏差: {exit_impact:.3f}%")
print(f"单笔交易综合偏差: ~{total_impact:.3f}%")
print(f"VWAP判断一致性: {sum(vwap_match)/len(vwap_match)*100:.1f}%")
print(f"卖出类型一致性: {sum(et_match)/len(et_match)*100:.1f}%")

tq.close()
