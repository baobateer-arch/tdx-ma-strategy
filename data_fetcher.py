"""
数据获取封装 —— 封装所有 tqcenter 接口调用

重要：回测时 get_market_snapshot/get_more_info 无法返回历史数据，
      回测筛选指标全部从日线/分钟线K线数据计算。
"""
import sys
import os
import time
import pandas as pd
import numpy as np
from typing import List, Dict, Optional, Tuple
from functools import lru_cache

from utils import init_tdx_path, get_tdx_install_path
import config


# ============================================================
# 初始化 tqcenter 连接
# ============================================================

def init_tq(caller_file: str = None):
    """初始化通达信连接，返回 tq 模块"""
    tdx_root = config.TDX_ROOT or get_tdx_install_path()
    if tdx_root is None:
        raise RuntimeError("未找到通达信安装路径")
    user_path = os.path.join(tdx_root, 'PYPlugins', 'user')
    if user_path not in sys.path:
        sys.path.insert(0, user_path)
    from tqcenter import tq
    if caller_file:
        tq.initialize(caller_file)
    return tq


# ============================================================
# 股票列表
# ============================================================

def get_all_a_stocks(tq) -> List[str]:
    """获取全A股列表"""
    return tq.get_stock_list(market='5')


def get_main_board_stocks(tq) -> List[str]:
    """获取主板股列表（过滤创业板/科创板/北交所）"""
    all_stocks = get_all_a_stocks(tq)
    return [s for s in all_stocks if _is_main_board_code(s)]


def _is_main_board_code(code: str) -> bool:
    """快速判断代码是否为主板"""
    code_num = code.replace('.SH', '').replace('.SZ', '').replace('.BJ', '')
    try:
        num = int(code_num)
        if 300000 <= num <= 399999:    # 创业板
            return False
        if 688000 <= num <= 689999:     # 科创板
            return False
        if 800000 <= num <= 899999:     # 北交所
            return False
        # 上证主板 600xxx-605xxx, 深证主板 000xxx-004xxx
        return True
    except ValueError:
        return False


# ============================================================
# 日线数据
# ============================================================

def get_daily_kline(
    tq,
    stock_list: List[str],
    start_time: str,
    end_time: str = "",
    dividend_type: str = 'front',
    count: int = -1,
    fields: List[str] = None
) -> Dict:
    """
    获取日线K线数据

    返回: Dict，键为字段名(Close/Open/High/Low/Volume/Amount)，
          值为 pd.DataFrame (行=日期, 列=股票代码)
    """
    if fields is None:
        fields = ['Open', 'Close', 'High', 'Low', 'Volume', 'Amount']

    kwargs = dict(
        field_list=fields,
        stock_list=stock_list,
        period='1d',
        dividend_type=dividend_type,
        fill_data=True,
    )
    if count > 0:
        kwargs['count'] = count
        kwargs['end_time'] = end_time if end_time else ''
    else:
        kwargs['start_time'] = start_time
        kwargs['end_time'] = end_time if end_time else ''

    return tq.get_market_data(**kwargs)


def get_daily_bars(
    tq,
    stock_list: List[str],
    start_time: str,
    end_time: str = "",
    count: int = -1
) -> pd.DataFrame:
    """
    获取日线数据并整合为 MultiIndex DataFrame
    返回: 列=股票代码, 行索引=日期, 列为 (Open,High,Low,Close,Volume,Amount)

    如果返回为空或无效，返回空DataFrame
    """
    raw = get_daily_kline(tq, stock_list, start_time, end_time,
                          count=count, dividend_type='front')
    if not raw or 'Close' not in raw:
        return pd.DataFrame()

    close_df = raw['Close']
    if close_df.empty:
        return pd.DataFrame()

    # 组合各字段
    result = pd.DataFrame(index=close_df.index)
    for field in ['Close', 'Open', 'High', 'Low', 'Volume', 'Amount']:
        if field in raw:
            df = raw[field]
            for col in df.columns:
                result[(col, field)] = df[col]
    # MultiIndex columns: (code, field)
    result.columns = pd.MultiIndex.from_tuples(result.columns, names=['code', 'field'])
    return result


# ============================================================
# 分钟线数据
# ============================================================

def get_minute_kline(
    tq,
    stock_list: List[str],
    date_str: str,
    dividend_type: str = 'front'
) -> Dict:
    """
    获取某日的分钟线数据（1分钟周期）

    参数:
        date_str: 日期 YYYYMMDD
    返回: 同 get_market_data 格式，但 period='1m'
         Time 列为 HHMMSS 格式

    注意: 单次最多24000条，对分钟线来说单日约240条，
          一次可获取约100只股票的单日分钟线
    """
    start_time = f"{date_str}093000"
    end_time = f"{date_str}150000"

    return tq.get_market_data(
        field_list=['Open', 'Close', 'High', 'Low', 'Volume', 'Amount', 'Time'],
        stock_list=stock_list,
        period='1m',
        start_time=start_time,
        end_time=end_time,
        dividend_type=dividend_type,
        fill_data=True
    )


def minute_kline_to_dataframe(raw: Dict, stock_code: str) -> pd.DataFrame:
    """
    将某只股票的分钟线原始数据转为 DataFrame

    返回列: Time, Open, High, Low, Close, Volume, Amount
    索引为时间字符串 (HHMMSS)
    """
    if not raw or 'Close' not in raw:
        return pd.DataFrame()

    close_df = raw['Close']
    if stock_code not in close_df.columns:
        return pd.DataFrame()

    df = pd.DataFrame(index=close_df.index)
    df['Close'] = close_df[stock_code].astype(float)

    for field in ['Open', 'High', 'Low', 'Volume', 'Amount']:
        if field in raw and stock_code in raw[field].columns:
            df[field] = raw[field][stock_code].astype(float)

    if 'Time' in raw and stock_code in raw['Time'].columns:
        df['Time'] = raw['Time'][stock_code]
    else:
        df['Time'] = df.index

    return df


# ============================================================
# 日内分析所需的指标计算 (从分钟线/日线推导，替代实时API)
# ============================================================

def compute_intraday_gain(close: float, pre_close: float) -> float:
    """计算当前涨幅(%)"""
    if pre_close <= 0:
        return 0
    return (close - pre_close) / pre_close * 100


def compute_volume_ratio(today_volume: float, avg_5d_volume: float) -> float:
    """
    估算量比 = 当日成交量 / 前5日均量
    注意：真实量比是截至当前时刻的对比，此处用全天量做近似
    """
    if avg_5d_volume <= 0:
        return 1.0
    return today_volume / avg_5d_volume


def compute_turnover_rate(volume: float, float_shares: float) -> float:
    """
    估算换手率(%) = 成交量(手) / 流通股本(手) * 100
    float_shares: 流通股本（万股）
    """
    if float_shares <= 0:
        return 0
    # volume 是手，float_shares 是万股 = 10000股/万股 / 100股/手 = 100手/万股
    # 换手率 = 成交量(手) / (流通股本(万股) * 100)
    float_shares_hands = float_shares * 100  # 万股 → 手
    return volume / float_shares_hands * 100


def compute_market_cap(close: float, total_shares: float) -> float:
    """
    计算总市值（亿元）
    total_shares: 总股本（万股）
    """
    return close * total_shares / 10000  # 万元 → 亿元


# ============================================================
# 股票基础信息 (批量获取)
# ============================================================

def get_stock_info_batch(
    tq,
    stock_list: List[str],
    fields: List[str] = None
) -> Dict[str, Dict]:
    """
    批量获取股票基础信息

    返回: {股票代码: {字段: 值}, ...}
    """
    if fields is None:
        fields = ['ActiveCapital', 'J_zgb', 'Name']

    result = {}
    # 逐个获取 (tqcenter 不支持批量 get_stock_info)
    for code in stock_list:
        try:
            info = tq.get_stock_info(stock_code=code, field_list=fields)
            # 用 J_zgb 字段判断是否成功（而非 Name，因为 fields 可能不包含 Name）
            if info and info.get('J_zgb') is not None:
                result[code] = info
        except Exception:
            continue
    return result


# ============================================================
# 实时数据 (仅用于 live_strategy.py)
# ============================================================

def get_realtime_snapshot(tq, stock_code: str) -> Optional[Dict]:
    """获取单只股票实时快照"""
    try:
        snap = tq.get_market_snapshot(stock_code=stock_code)
        if snap and snap.get('ErrorId') == '0':
            return snap
    except Exception:
        pass
    return None


def get_realtime_more_info(tq, stock_code: str) -> Optional[Dict]:
    """获取单只股票扩展信息（量比/换手率/市值等）"""
    try:
        info = tq.get_more_info(stock_code=stock_code)
        if info and info.get('ErrorId') == '0':
            return info
    except Exception:
        pass
    return None


def get_realtime_snapshots_batch(tq, stock_list: List[str]) -> Dict[str, Dict]:
    """批量获取实时快照"""
    result = {}
    for code in stock_list:
        snap = get_realtime_snapshot(tq, code)
        if snap:
            result[code] = snap
        time.sleep(0.02)
    return result


def get_realtime_more_infos_batch(tq, stock_list: List[str]) -> Dict[str, Dict]:
    """批量获取扩展信息"""
    result = {}
    for code in stock_list:
        info = get_realtime_more_info(tq, code)
        if info:
            result[code] = info
        time.sleep(0.02)
    return result


# ============================================================
# 指数数据
# ============================================================

def get_index_minute_kline(
    tq,
    index_code: str,
    date_str: str
) -> pd.DataFrame:
    """获取指数分钟线数据"""
    raw = get_minute_kline(tq, [index_code], date_str)
    return minute_kline_to_dataframe(raw, index_code)


# ============================================================
# 交易日历
# ============================================================

def get_trading_days(
    tq,
    start_date: str,
    end_date: str,
    market: str = 'SH'
) -> List[str]:
    """获取区间内交易日列表"""
    try:
        days = tq.get_trading_dates(
            market=market,
            start_time=start_date,
            end_time=end_date,
            count=-1
        )
        return days if days else []
    except Exception:
        # 回退方案：用 pandas 生成工作日近似
        dates = pd.date_range(start_date, end_date, freq='B')
        return [d.strftime('%Y%m%d') for d in dates]
