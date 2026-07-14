"""
日内形态分析 —— 分时均线、创新高回踩、大盘对比

核心原则：所有检查必须基于截止到特定时刻的数据，严禁使用未来数据。
"""
import pandas as pd
import numpy as np
from typing import Dict, List, Tuple, Optional

import config


# ============================================================
# 分时均线 (VWAP)
# ============================================================

def compute_vwap_curve(minute_df: pd.DataFrame) -> pd.Series:
    """
    计算分时均线（累计成交额 / 累计成交量）

    参数:
        minute_df: 分钟线数据，列需包含 Close, Volume, Amount
                   Amount 单位为万元

    返回: Series (index=时间, 值=VWAP)
    """
    if minute_df.empty or 'Close' not in minute_df.columns:
        return pd.Series(dtype=float)

    df = minute_df.copy()

    # Amount 为万元，转为元
    amount = df['Amount'].fillna(0) * 10000
    volume = df['Volume'].fillna(0) * 100   # 手 → 股 (1手=100股)

    cum_amount = amount.cumsum()
    cum_volume = volume.cumsum()

    vwap = pd.Series(index=df.index, dtype=float)
    mask = cum_volume > 0
    vwap[mask] = cum_amount[mask] / cum_volume[mask]

    return vwap


# ============================================================
# 价格在分时均线上方
# ============================================================

def check_above_vwap(
    minute_df: pd.DataFrame,
    up_to_idx: Optional[int] = None
) -> Tuple[bool, float]:
    """
    检查从开盘到 up_to_idx 时刻，价格是否稳定在分时均线上方

    参数:
        minute_df: 分钟线 (Close, Volume, Amount列)
        up_to_idx: 截止的索引位置 (None=全部)

    返回: (是否在均线上方, 在线上方的比例)
    """
    if minute_df.empty:
        return False, 0.0

    if up_to_idx is not None:
        df = minute_df.iloc[:up_to_idx + 1].copy()
    else:
        df = minute_df.copy()

    if len(df) < 5:  # 至少需要5分钟数据
        return False, 0.0

    vwap = compute_vwap_curve(df)
    if vwap.empty:
        return False, 0.0

    close = df['Close'].astype(float)

    # 逐分钟比较
    above_count = (close > vwap).sum()
    total = len(close)

    # 要求至少 80% 的时间在均线上方
    ratio = above_count / total if total > 0 else 0
    return ratio >= 0.80, ratio


# ============================================================
# 创当日新高后回踩不破均线
# ============================================================

def check_new_high_pullback(
    minute_df: pd.DataFrame,
    up_to_idx: Optional[int] = None
) -> Tuple[bool, Dict]:
    """
    检查：创当日新高后，回踩是否跌破分时均线

    逻辑：
    1. 找到截至 up_to_idx 的当日最高价位置
    2. 从最高价位置之后，寻找价格回落的低点
    3. 判断回落低点是否仍 VWAP 之上（即"回踩不破"）

    参数:
        minute_df: 分钟线数据
        up_to_idx: 截止索引 (None=全部)

    返回: (是否通过检查, 详情字典)
    """
    info = {
        'passed': False,
        'has_new_high': False,
        'high_time': None,
        'high_price': 0,
        'pullback_low': None,
        'vwap_at_low': None,
        'reason': ''
    }

    if minute_df.empty:
        info['reason'] = 'no_data'
        return False, info

    if up_to_idx is not None:
        df = minute_df.iloc[:up_to_idx + 1].copy()
    else:
        df = minute_df.copy()

    if len(df) < 10:
        info['reason'] = 'too_few_bars'
        return False, info

    # 计算 VWAP 曲线
    vwap = compute_vwap_curve(df)

    high_prices = df['High'].astype(float)

    # 1. 找当日最高价 (截至当前时刻)
    high_idx = high_prices.idxmax()
    high_pos = df.index.get_loc(high_idx)

    info['high_time'] = str(high_idx)
    info['high_price'] = float(high_prices[high_idx])

    # 2. 最高价出现得太早（如前5分钟）或太晚（最后1分钟），不算有效新高
    if high_pos < 5:
        info['reason'] = 'high_too_early'
        return False, info
    if up_to_idx is not None and high_pos >= up_to_idx - 1:
        info['reason'] = 'high_at_check_time'
        return False, info

    info['has_new_high'] = True

    # 3. 从最高价之后，找回落的最低点
    post_high_df = df.iloc[high_pos + 1:]
    if post_high_df.empty:
        info['reason'] = 'no_data_after_high'
        return False, info

    post_low = post_high_df['Low'].astype(float).min()
    low_idx = post_high_df['Low'].astype(float).idxmin()
    info['pullback_low'] = float(post_low)

    # 回落幅度（从最高点到回落最低点）
    pullback_pct = (info['high_price'] - post_low) / info['high_price'] * 100

    # 4. 检查回落最低点是否在 VWAP 之上
    if low_idx in vwap.index:
        vwap_at_low = float(vwap[low_idx])
        info['vwap_at_low'] = vwap_at_low

        if post_low >= vwap_at_low:
            info['passed'] = True
            info['reason'] = f'pullback_above_vwap ({pullback_pct:.1f}% pullback)'
        else:
            info['reason'] = f'broke_vwap (pullback {pullback_pct:.1f}%, low {post_low:.2f} < vwap {vwap_at_low:.2f})'
    else:
        info['reason'] = 'vwap_not_available'

    return info['passed'], info


# ============================================================
# 走势强于大盘
# ============================================================

def check_stronger_than_index(
    stock_minute_df: pd.DataFrame,
    index_minute_df: pd.DataFrame,
    up_to_idx: Optional[int] = None
) -> Tuple[bool, float, Dict]:
    """
    检查个股走势是否强于大盘（逆势上涨更好）

    比较方式：开盘到指定时刻的累计涨跌幅

    参数:
        stock_minute_df: 个股分钟线
        index_minute_df: 大盘指数分钟线
        up_to_idx: 截止索引

    返回: (是否强于大盘, 相对强度, 详情)
    """
    info = {
        'stock_return': 0.0,
        'index_return': 0.0,
        'relative_strength': 0.0,
        'is_counter_trend': False,
        'passed': False
    }

    if stock_minute_df.empty or index_minute_df.empty:
        info['reason'] = 'missing_data'
        return False, 0.0, info

    if up_to_idx is not None:
        s_df = stock_minute_df.iloc[:up_to_idx + 1]
        i_df = index_minute_df.iloc[:up_to_idx + 1]
    else:
        s_df = stock_minute_df
        i_df = index_minute_df

    if s_df.empty or i_df.empty:
        return False, 0.0, info

    # 以开盘价为基准计算涨跌幅
    s_open = float(s_df['Open'].iloc[0])
    s_close = float(s_df['Close'].iloc[-1])

    i_open = float(i_df['Open'].iloc[0])
    i_close = float(i_df['Close'].iloc[-1])

    if s_open <= 0 or i_open <= 0:
        return False, 0.0, info

    stock_return = (s_close - s_open) / s_open * 100
    index_return = (i_close - i_open) / i_open * 100

    info['stock_return'] = round(stock_return, 3)
    info['index_return'] = round(index_return, 3)

    relative_strength = stock_return - index_return
    info['relative_strength'] = round(relative_strength, 3)

    # 逆势上涨：大盘跌但个股涨
    info['is_counter_trend'] = (index_return < 0 and stock_return > 0)

    # 通过条件：相对强度 > 0（个股涨得比大盘多，或跌得比大盘少）
    # 逆势上涨直接通过
    if info['is_counter_trend']:
        info['passed'] = True
    elif relative_strength > 0:
        info['passed'] = True
    else:
        info['reason'] = f'weaker than index (stock {stock_return:.2f}% vs idx {index_return:.2f}%)'

    return info['passed'], relative_strength, info


# ============================================================
# 综合日内形态检查
# ============================================================

def check_intraday_pattern(
    stock_minute_df: pd.DataFrame,
    index_minute_df: Optional[pd.DataFrame] = None,
    check_time: str = "14:54"
) -> Tuple[bool, Dict]:
    """
    综合检查所有日内形态条件

    参数:
        stock_minute_df: 个股分钟线
        index_minute_df: 大盘指数分钟线 (可选)
        check_time: 检查时刻 ("14:30" 或 "14:54")

    返回: (是否通过所有检查, 详细结果字典)
    """
    hour, minute = map(int, check_time.split(':'))

    # 确定截止位置
    # 分钟线数据索引为时间字符串，如 "093000", "143000"
    # 我们需要找到 <= check_time 的最后一条数据
    target_time_minutes = hour * 60 + minute  # 转为分钟数

    up_to_idx = None
    for i, idx in enumerate(stock_minute_df.index):
        time_str = str(idx)
        if len(time_str) >= 4:
            try:
                t_hour = int(time_str[:2])
                t_min = int(time_str[2:4])
                t_mins = t_hour * 60 + t_min
                if t_mins <= target_time_minutes:
                    up_to_idx = i
                else:
                    break
            except ValueError:
                continue

    result = {
        'check_time': check_time,
        'above_vwap': False,
        'new_high_pullback': False,
        'stronger_index': False,
        'passed': False,
        'details': {}
    }

    # 1. 价格在均线上方
    above_vwap, above_ratio = check_above_vwap(
        stock_minute_df, up_to_idx
    )
    result['above_vwap'] = above_vwap
    result['details']['above_vwap_ratio'] = round(above_ratio, 2)

    if not above_vwap:
        result['details']['fail_reason'] = 'price_below_vwap'
        return False, result

    # 2. 创新高回踩不破均线
    nh_passed, nh_info = check_new_high_pullback(
        stock_minute_df, up_to_idx
    )
    result['new_high_pullback'] = nh_passed
    result['details']['new_high_info'] = nh_info

    if not nh_passed:
        result['details']['fail_reason'] = f'new_high_pullback_fail: {nh_info.get("reason", "")}'
        return False, result

    # 3. 强于大盘
    if index_minute_df is not None and not index_minute_df.empty:
        si_passed, rs, si_info = check_stronger_than_index(
            stock_minute_df, index_minute_df, up_to_idx
        )
        result['stronger_index'] = si_passed
        result['details']['strength_info'] = si_info

        if not si_passed:
            result['details']['fail_reason'] = 'weaker_than_index'
            return False, result

    result['passed'] = True
    return True, result


# ============================================================
# 次日卖出逻辑
# ============================================================

def simulate_next_day_exit(
    next_day_minute_df: pd.DataFrame,
    buy_price: float,
    surge_pct: float = None,
    pullback_pct: float = None
) -> Tuple[float, str, Dict]:
    """
    模拟次日卖出

    逻辑：
    1. 开盘后如果冲高(>surge_pct%) → 监控回落
       - 从最高点回落 > pullback_pct% → 以回落价卖出
    2. 不冲高 → 以开盘价卖出

    参数:
        next_day_minute_df: 次日分钟线
        buy_price: 买入价
        surge_pct: 冲高阈值 (默认取 config)
        pullback_pct: 回落阈值

    返回: (卖出价, 卖出类型, 详情)
    """
    if surge_pct is None:
        surge_pct = config.SURGE_PCT
    if pullback_pct is None:
        pullback_pct = config.PULLBACK_PCT

    info = {
        'exit_type': 'unknown',
        'open_price': 0.0,
        'high_price': 0.0,
        'exit_price': 0.0,
        'return_pct': 0.0,
        'surged': False,
        'pullback_triggered': False,
    }

    if next_day_minute_df.empty:
        info['exit_type'] = 'no_data'
        info['exit_price'] = buy_price
        return buy_price, 'no_data', info

    open_price = float(next_day_minute_df['Open'].iloc[0])
    high_of_day = float(next_day_minute_df['High'].max())
    info['open_price'] = open_price
    info['high_price'] = high_of_day

    # 计算开盘后涨幅（相对于买入价）
    open_gain = (open_price - buy_price) / buy_price * 100
    max_gain = (high_of_day - buy_price) / buy_price * 100

    if max_gain >= surge_pct:
        # 冲高了 → 找回落点卖出
        info['surged'] = True

        # 从最高点时刻开始，找回落超过 pullback_pct 的点
        high_idx = next_day_minute_df['High'].astype(float).idxmax()
        high_pos = next_day_minute_df.index.get_loc(high_idx)

        exit_price = high_of_day
        exit_type = 'surge_no_pullback'  # 默认：冲高后没触发回落，收在高点

        if high_pos < len(next_day_minute_df) - 1:
            post_high = next_day_minute_df.iloc[high_pos + 1:]
            for i, (idx, row) in enumerate(post_high.iterrows()):
                row_close = float(row['Close'])
                drop = (high_of_day - row_close) / high_of_day * 100
                if drop >= pullback_pct:
                    exit_price = row_close
                    exit_type = 'surge_pullback'
                    info['pullback_triggered'] = True
                    info['pullback_time'] = str(idx)
                    break

        info['exit_price'] = exit_price
        info['exit_type'] = exit_type
        info['return_pct'] = (exit_price - buy_price) / buy_price * 100
        return exit_price, exit_type, info
    else:
        # 不冲高 → 开盘卖出
        info['surged'] = False
        info['exit_price'] = open_price
        info['exit_type'] = 'open_sell'
        info['return_pct'] = (open_price - buy_price) / buy_price * 100
        return open_price, 'open_sell', info
