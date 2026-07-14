"""
选股筛选器 —— 纯函数，无副作用

筛选管线：主板 → 涨幅 → 市值 → 量比 → 换手率 → 涨停历史 → 日内形态
"""
import pandas as pd
import numpy as np
from typing import List, Dict, Set, Tuple, Optional
from datetime import datetime

import config


# ============================================================
# 主板过滤
# ============================================================

def filter_main_board(stock_list: List[str]) -> List[str]:
    """过滤出主板股（排除创业板/科创板/北交所）"""
    result = []
    for code in stock_list:
        code_num = code.replace('.SH', '').replace('.SZ', '').replace('.BJ', '')
        try:
            num = int(code_num)
            if 300000 <= num <= 399999:      # 创业板
                continue
            if 688000 <= num <= 689999:      # 科创板
                continue
            if 800000 <= num <= 899999:      # 北交所
                continue
            # ST 股也排除（但不能只靠代码判断，后续可通过 get_stock_info 的 IsSTGP 过滤）
            result.append(code)
        except ValueError:
            continue
    return result


# ============================================================
# 涨幅过滤 (回测用 — 从日线数据推导)
# ============================================================

def compute_gain_from_daily(
    close_df: pd.DataFrame,
    pre_close_df: pd.DataFrame
) -> pd.Series:
    """
    从日线数据计算当日涨幅(%)
    close_df: 当日收盘价 Series (index=股票代码)
    pre_close_df: 前日收盘价 Series
    """
    gain = (close_df - pre_close_df) / pre_close_df * 100
    return gain


def filter_by_gain_backtest(
    stock_list: List[str],
    today_close: pd.Series,
    prev_close: pd.Series
) -> Set[str]:
    """
    回测用：过滤涨幅在 3%-5% 之间的股票

    today_close: 当日收盘价 (模拟14:30时用当日最新价，此处简化用Close)
    prev_close: 前日收盘价
    """
    gain = (today_close - prev_close) / prev_close * 100
    passed = set()
    for code in stock_list:
        if code not in gain.index:
            continue
        g = gain[code]
        if pd.notna(g) and config.GAIN_MIN <= g <= config.GAIN_MAX:
            passed.add(code)
    return passed


# ============================================================
# 市值过滤
# ============================================================

def filter_by_market_cap(
    stock_infos: Dict[str, Dict],
    close_prices: Dict[str, float]
) -> Set[str]:
    """
    过滤市值在 50-200亿 之间的股票

    stock_infos: {code: {'J_zgb': 'xxx', 'ActiveCapital': 'xxx'}, ...}
    close_prices: {code: float} 当日价格
    """
    passed = set()
    for code, info in stock_infos.items():
        if code not in close_prices:
            continue
        try:
            total_shares = float(info.get('J_zgb', 0))    # 总股本(万股)
            close = close_prices[code]
            market_cap = close * total_shares / 10000      # 亿元
            if config.MARKET_CAP_MIN <= market_cap <= config.MARKET_CAP_MAX:
                passed.add(code)
        except (ValueError, TypeError):
            continue
    return passed


# ============================================================
# 量比过滤
# ============================================================

def compute_volume_ratio_from_daily(
    volumes: pd.DataFrame,
    window: int = 5
) -> pd.Series:
    """
    从日线成交量估算量比
    量比 ≈ 当日成交量 / 前5日均量

    volumes: DataFrame (行=日期, 列=股票)
    返回: Series (index=股票代码, 值=量比)
    """
    if volumes.empty:
        return pd.Series(dtype=float)

    today_vol = volumes.iloc[-1] if len(volumes) > 0 else None
    if today_vol is None:
        return pd.Series(dtype=float)

    # 前5日均量（排除当日）
    if len(volumes) >= window + 1:
        avg_5d = volumes.iloc[-(window + 1):-1].mean()
    elif len(volumes) >= 2:
        avg_5d = volumes.iloc[:-1].mean()
    else:
        return pd.Series(1.0, index=volumes.columns)

    ratio = today_vol / avg_5d
    ratio[avg_5d <= 0] = 1.0
    return ratio


def filter_by_volume_ratio(volume_ratios: pd.Series) -> Set[str]:
    """过滤量比 > 1"""
    passed = set()
    for code in volume_ratios.index:
        vr = volume_ratios[code]
        if pd.notna(vr) and vr > config.VOLUME_RATIO_MIN:
            passed.add(code)
    return passed


# ============================================================
# 换手率过滤
# ============================================================

def filter_by_turnover(
    stock_infos: Dict[str, Dict],
    today_volumes: Dict[str, float]
) -> Set[str]:
    """
    过滤换手率在 5%-10% 之间

    today_volumes: {code: float} 当日成交量(手)
    stock_infos: {code: {'ActiveCapital': 'xxx'}}
    """
    passed = set()
    for code, info in stock_infos.items():
        if code not in today_volumes:
            continue
        try:
            float_shares = float(info.get('ActiveCapital', 0))  # 流通股本(万股)
            if float_shares <= 0:
                continue
            volume = today_volumes[code]
            # 换手率 = 成交量(手) / (流通股本(万股) * 100手/万股) * 100
            turnover = volume / (float_shares * 100) * 100
            if config.TURNOVER_MIN <= turnover <= config.TURNOVER_MAX:
                passed.add(code)
        except (ValueError, TypeError):
            continue
    return passed


# ============================================================
# 20日涨停检查
# ============================================================

def check_limit_up_20d(
    daily_data: pd.DataFrame,
    stock_code: str
) -> bool:
    """
    检查过去20个交易日内是否出现过涨停

    daily_data: 日线 DataFrame，列至少包含 Close, High, PreClose
                索引为日期
    涨停标准 A股主板: 涨幅 >= 9.5% 且 收盘/最高 >= 0.998
    """
    if 'Close' not in daily_data.columns or 'High' not in daily_data.columns:
        return False

    df = daily_data.tail(config.LIMIT_UP_DAYS).copy()
    if df.empty:
        return False

    # 计算涨幅 - 需要前收盘价
    # 如果数据中有 pre_close，直接用；否则从前一行推算
    if 'PreClose' in df.columns:
        gain = (df['Close'] - df['PreClose']) / df['PreClose'] * 100
    else:
        gain = df['Close'].pct_change() * 100

    # 涨停条件
    is_limit_up = (gain >= 9.5) & ((df['Close'] / df['High']) >= 0.998)

    return is_limit_up.any()


def batch_check_limit_up(
    daily_data_dict: Dict[str, pd.DataFrame]
) -> Set[str]:
    """批量检查20日涨停"""
    passed = set()
    for code, df in daily_data_dict.items():
        if check_limit_up_20d(df, code):
            passed.add(code)
    return passed


# ============================================================
# 完整筛选管线 (回测版本)
# ============================================================

def run_backtest_pipeline(
    stock_list: List[str],
    today_close: pd.Series,
    prev_close: pd.Series,
    today_volumes: pd.Series,
    volume_ratios: pd.Series,
    stock_infos: Dict[str, Dict],
    daily_data_dict: Dict[str, pd.DataFrame],
) -> Tuple[Set[str], Dict]:
    """
    运行完整筛选管线，返回 (通过筛选的股票集合, 筛选日志)

    筛选顺序（由快到慢）：
    1. 主板过滤
    2. 涨幅 3%-5%
    3. 市值 50-200亿
    4. 量比 > 1
    5. 换手率 5%-10%
    6. 20日涨停
    """
    log = {}

    # 1. 主板过滤
    main_board = filter_main_board(stock_list)
    candidates = set(main_board)
    log['main_board'] = len(candidates)

    # 2. 涨幅过滤
    gain_pass = filter_by_gain_backtest(list(candidates), today_close, prev_close)
    candidates = candidates & gain_pass
    log['gain_3_5'] = len(candidates)

    # 3. 市值过滤
    close_dict = {c: today_close[c] for c in candidates if c in today_close.index}
    mcap_pass = filter_by_market_cap(stock_infos, close_dict)
    candidates = candidates & mcap_pass
    log['market_cap'] = len(candidates)

    # 4. 量比过滤
    vr_pass = filter_by_volume_ratio(volume_ratios)
    candidates = candidates & vr_pass
    log['volume_ratio'] = len(candidates)

    # 5. 换手率过滤
    vol_dict = {c: today_volumes[c] for c in candidates if c in today_volumes.index}
    turnover_pass = filter_by_turnover(stock_infos, vol_dict)
    candidates = candidates & turnover_pass
    log['turnover'] = len(candidates)

    # 6. 20日涨停
    relevant_daily = {c: df for c, df in daily_data_dict.items() if c in candidates}
    limit_up_pass = batch_check_limit_up(relevant_daily)
    candidates = candidates & limit_up_pass
    log['limit_up_20d'] = len(candidates)

    log['final'] = len(candidates)
    return candidates, log


# ============================================================
# 完整筛选管线 (实时版本)
# ============================================================

def run_live_pipeline(
    stock_list: List[str],
    snapshots: Dict[str, Dict],
    more_infos: Dict[str, Dict],
) -> Tuple[List[str], Dict]:
    """
    实时筛选管线，使用实时快照和扩展信息

    snapshots: {code: snapshot_dict}
    more_infos: {code: more_info_dict}
    """
    log = {}

    # 1. 主板过滤
    main_board = filter_main_board(stock_list)
    candidates = [c for c in main_board if c in snapshots and c in more_infos]
    log['main_board'] = len(candidates)

    # 2. 涨幅 3%-5%
    gain_pass = []
    for code in candidates:
        snap = snapshots[code]
        try:
            now = float(snap.get('Now', 0))
            last_close = float(snap.get('LastClose', 0))
            if last_close > 0:
                gain = (now - last_close) / last_close * 100
                if config.GAIN_MIN <= gain <= config.GAIN_MAX:
                    gain_pass.append(code)
        except (ValueError, TypeError):
            continue
    candidates = gain_pass
    log['gain_3_5'] = len(candidates)

    # 3. 市值 50-200亿
    mcap_pass = []
    for code in candidates:
        info = more_infos[code]
        try:
            zsz = float(info.get('Zsz', 0))  # 总市值(亿)
            if config.MARKET_CAP_MIN <= zsz <= config.MARKET_CAP_MAX:
                mcap_pass.append(code)
        except (ValueError, TypeError):
            continue
    candidates = mcap_pass
    log['market_cap'] = len(candidates)

    # 4. 量比 > 1
    vr_pass = []
    for code in candidates:
        info = more_infos[code]
        try:
            lb = float(info.get('fLianB', 0))
            if lb > config.VOLUME_RATIO_MIN:
                vr_pass.append(code)
        except (ValueError, TypeError):
            continue
    candidates = vr_pass
    log['volume_ratio'] = len(candidates)

    # 5. 换手率 5%-10%
    to_pass = []
    for code in candidates:
        info = more_infos[code]
        try:
            hsl = float(info.get('fHSL', 0))
            if config.TURNOVER_MIN <= hsl <= config.TURNOVER_MAX:
                to_pass.append(code)
        except (ValueError, TypeError):
            continue
    candidates = to_pass
    log['turnover'] = len(candidates)

    # 6. 20日涨停 (需要额外获取日线数据，在调用方处理)
    # 此处留空，由调用方在筛选后补充检查

    log['final'] = len(candidates)
    return candidates, log
