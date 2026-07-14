"""
TDX 数据 → vnpy BarData 格式适配器

将通达信分钟线数据转换为 vnpy BacktestingEngine 可用的 BarData 序列
"""
import sys
import os
from datetime import datetime, timedelta
from typing import List, Dict, Optional
import pandas as pd

from vnpy.trader.constant import Exchange, Interval
from vnpy.trader.object import BarData

# TDX 市场后缀 → vnpy Exchange
TDX_TO_VNPY_EXCHANGE = {
    'SH': Exchange.SSE,
    'SZ': Exchange.SZSE,
    'BJ': Exchange.BSE,
}

# vnpy vt_symbol 格式: "600000.SSE"
def tdx_to_vt_symbol(tdx_code: str) -> str:
    """'600000.SH' → '600000.SSE'"""
    code, suffix = tdx_code.rsplit('.', 1)
    exchange = TDX_TO_VNPY_EXCHANGE.get(suffix)
    if exchange is None:
        raise ValueError(f"未知市场后缀: {suffix}")
    return f"{code}.{exchange.value}"


def tdx_to_vnpy_exchange(tdx_code: str) -> Exchange:
    """获取 vnpy Exchange 枚举值"""
    suffix = tdx_code.rsplit('.', 1)[-1]
    return TDX_TO_VNPY_EXCHANGE.get(suffix, Exchange.SSE)


def minute_df_to_bars(
    tdx_code: str,
    minute_df: pd.DataFrame,
    interval: Interval = Interval.MINUTE
) -> List[BarData]:
    """
    将单只股票的分钟线 DataFrame 转换为 vnpy BarData 列表

    参数:
        tdx_code: TDX格式代码如 '600000.SH'
        minute_df: 列包含 Open, High, Low, Close, Volume, Amount
                   索引为 datetime 字符串或 Timestamp
        interval: vnpy K线周期

    返回: BarData 列表，按时间升序排列
    """
    if minute_df.empty:
        return []

    vt_symbol = tdx_to_vt_symbol(tdx_code)
    exchange = tdx_to_vnpy_exchange(tdx_code)
    bars: List[BarData] = []

    for idx, row in minute_df.iterrows():
        # 解析时间索引
        if isinstance(idx, str):
            # TDX 返回的索引可能是 '2026-03-27 09:31:00' 或 '093100'
            dt = _parse_tdx_datetime(idx, row)
        elif isinstance(idx, (datetime, pd.Timestamp)):
            dt = idx.to_pydatetime() if hasattr(idx, 'to_pydatetime') else idx
        else:
            continue

        if dt is None:
            continue

        # 时间过滤：只在 9:30-15:00 内
        hour = dt.hour
        if hour < 9 or (hour == 9 and dt.minute < 30):
            continue
        if hour >= 15 and dt.minute > 0:
            continue
        if hour == 12:  # 午休
            continue

        bar = BarData(
            gateway_name='TDX',
            symbol=vt_symbol,
            exchange=exchange,
            datetime=dt,
            interval=interval,
            open_price=float(row.get('Open', 0)),
            high_price=float(row.get('High', 0)),
            low_price=float(row.get('Low', 0)),
            close_price=float(row.get('Close', 0)),
            volume=float(row.get('Volume', 0)),
            turnover=float(row.get('Amount', 0)) * 10000,  # 万元→元
            open_interest=0.0,
        )
        bars.append(bar)

    return bars


def _parse_tdx_datetime(idx: str, row) -> Optional[datetime]:
    """解析 TDX 返回的日期时间字符串"""
    try:
        # 尝试完整格式: '2026-03-27 09:31:00'
        if ' ' in idx:
            return datetime.strptime(idx, '%Y-%m-%d %H:%M:%S')
        # 尝试 YYYYMMDDHHMMSS
        if len(idx) >= 14:
            return datetime.strptime(idx[:14], '%Y%m%d%H%M%S')
        # 尝试只有时间 HHMMSS（配合 row 中的日期）
        if len(idx) == 6 and 'Time' in row:
            time_str = str(row['Time'])
            return datetime.strptime(time_str[:14], '%Y%m%d%H%M%S')
    except (ValueError, AttributeError):
        pass
    return None


def load_bars_for_vnpy(
    tdx_data: Dict[str, pd.DataFrame],
    interval: Interval = Interval.MINUTE
) -> Dict[str, List[BarData]]:
    """
    批量转换多只股票的分钟线数据

    参数:
        tdx_data: {tdx_code: minute_df, ...}
        interval: K线周期

    返回: {vt_symbol: [BarData, ...], ...}
    """
    result = {}
    for tdx_code, minute_df in tdx_data.items():
        bars = minute_df_to_bars(tdx_code, minute_df, interval)
        if bars:
            vt_symbol = tdx_to_vt_symbol(tdx_code)
            result[vt_symbol] = bars
    return result


def merge_bars_by_time(all_bars: Dict[str, List[BarData]]) -> List[BarData]:
    """
    将多只股票的 BarData 按时间排序合并，用于 vnpy BacktestingEngine

    vnpy 的 load_data 接受按时间排序的 BarData 列表（支持多合约）
    """
    merged = []
    for bars in all_bars.values():
        merged.extend(bars)
    merged.sort(key=lambda b: b.datetime)
    return merged
