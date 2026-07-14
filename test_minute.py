"""测试分钟线数据获取"""
import sys
sys.path.insert(0, 'D:/tdx/PYPlugins/user')
from tqcenter import tq

tq.initialize(__file__)

# 测试不同周期的分钟线数据覆盖范围
for period, label in [('1m', '1分钟'), ('5m', '5分钟'), ('15m', '15分钟')]:
    print(f'\n=== {label}线 ===')
    raw = tq.get_market_data(
        field_list=['Close'],
        stock_list=['600000.SH'],
        period=period,
        count=24000,
        dividend_type='front'
    )
    if raw and 'Close' in raw and not raw['Close'].empty:
        idx = raw['Close'].index
        print(f'  最早: {idx[0]}')
        print(f'  最晚: {idx[-1]}')
        print(f'  总数: {len(idx)}')
    else:
        print(f'  无数据')

tq.close()
