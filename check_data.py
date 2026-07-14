"""快速检查数据范围"""
import sys
sys.path.insert(0, 'D:/tdx/PYPlugins/user')
from tqcenter import tq
tq.initialize(__file__)

# 1. 分钟线范围
print("=== 分钟线（1m）数据范围 ===")
raw = tq.get_market_data(
    field_list=['Close'], stock_list=['600000.SH'],
    period='1m', count=24000, dividend_type='front'
)
if raw and 'Close' in raw:
    idx = raw['Close'].index
    print(f"  最早: {idx[0]}")
    print(f"  最晚: {idx[-1]}")
    print(f"  总数: {len(idx)} 条")
    # 按日期统计
    import pandas as pd
    dates = sorted(set(str(d)[:10] for d in idx))
    print(f"  覆盖日期: {len(dates)} 天 ({dates[0]} ~ {dates[-1]})")
else:
    print("  无数据！需要在通达信下载1分钟K线")

# 2. 日线范围
print("\n=== 日线数据范围 ===")
raw2 = tq.get_market_data(
    field_list=['Close'], stock_list=['600000.SH'],
    period='1d', count=500, dividend_type='front'
)
if raw2 and 'Close' in raw2:
    idx2 = raw2['Close'].index
    print(f"  最早: {idx2[0]}")
    print(f"  最晚: {idx2[-1]}")
    print(f"  总数: {len(idx2)} 条")
else:
    print("  无数据！")

# 3. 测试几只不同市场的股票
print("\n=== 多只股票分钟线测试 ===")
for code in ['000001.SZ', '600519.SH', '002230.SZ']:
    r = tq.get_market_data(
        field_list=['Close'], stock_list=[code],
        period='1m', count=10, dividend_type='front'
    )
    cnt = len(r['Close']) if r and 'Close' in r and not r['Close'].empty else 0
    print(f"  {code}: {cnt}条分钟线")

# 4. 交易日历
print("\n=== 交易日历 ===")
try:
    days = tq.get_trading_dates(market='SH', start_time='20260301', end_time='20260627', count=-1)
    print(f"  2026-03-01 ~ 2026-06-27: {len(days)} 天")
    print(f"  首5: {days[:5]}")
    print(f"  末5: {days[-5:]}")
except Exception as e:
    print(f"  交易日历获取失败: {e}")

tq.close()
