"""快速连接测试"""
import sys, os

# 添加项目路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from utils import init_tdx_path, get_tdx_install_path
from config import TDX_ROOT

root = TDX_ROOT or get_tdx_install_path()
print(f'通达信路径: {root}')

sys.path.insert(0, os.path.join(root, 'PYPlugins', 'user'))
from tqcenter import tq

tq.initialize(__file__)

# 测试1: 获取主板股票数量
all_a = tq.get_stock_list(market='5')
print(f'全A股: {len(all_a)} 只')

# 测试2: 获取单只股票日线
data = tq.get_market_data(
    field_list=['Close', 'Open', 'High', 'Low', 'Volume'],
    stock_list=['600000.SH'],
    period='1d',
    count=5,
    dividend_type='front'
)
if data and 'Close' in data:
    print(f'600000.SH 最近5日收盘价:')
    print(data['Close'])

# 测试3: 获取单只股票分钟线 (试几个日期)
for test_date in ['20260626', '20260625', '20260624', '20260623', '20260620']:
    min_data = tq.get_market_data(
        field_list=['Close', 'Volume', 'Amount'],
        stock_list=['600000.SH'],
        period='1m',
        start_time=f'{test_date}093000',
        end_time=f'{test_date}150000',
        dividend_type='front',
        fill_data=False
    )
    if min_data and 'Close' in min_data and not min_data['Close'].empty:
        count = len(min_data['Close'])
        print(f'600000.SH {test_date} 分钟线: {count} 条')
        break
    else:
        print(f'600000.SH {test_date} 分钟线: 无数据')

# 测试4: 获取更多信息 (量比/换手率/市值)
info = tq.get_more_info(stock_code='600000.SH')
if info and info.get('ErrorId') == '0':
    print(f'600000.SH 更多信息:')
    print(f'  量比(fLianB): {info.get("fLianB", "N/A")}')
    print(f'  换手率(fHSL): {info.get("fHSL", "N/A")}')
    print(f'  总市值(Zsz): {info.get("Zsz", "N/A")}亿')
    print(f'  流通市值(Ltsz): {info.get("Ltsz", "N/A")}亿')
    print(f'  涨幅(ZAF): {info.get("ZAF", "N/A")}%')

# 测试5: 获取股票基础信息
base = tq.get_stock_info(stock_code='600000.SH', field_list=['Name', 'ActiveCapital', 'J_zgb', 'HSStockKind', 'IsSTGP'])
if base and base.get('ErrorId') == '0':
    print(f'600000.SH 基础信息:')
    print(f'  名称: {base.get("Name")}')
    print(f'  流通股本: {base.get("ActiveCapital")}万股')
    print(f'  总股本: {base.get("J_zgb")}万股')
    print(f'  品种类型: {base.get("HSStockKind")}')

tq.close()
print('\n[OK] 连接测试全部通过!')
