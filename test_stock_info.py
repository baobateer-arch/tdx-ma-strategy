"""测试get_stock_info"""
import sys
sys.path.insert(0, 'D:/tdx/PYPlugins/user')
from tqcenter import tq

tq.initialize(__file__)

# 测试单个
for code in ['600000.SH', '000001.SZ', '600519.SH']:
    info = tq.get_stock_info(stock_code=code, field_list=['ActiveCapital', 'J_zgb', 'Name', 'IsSTGP'])
    err = info.get('ErrorId', '?')
    if err == '0':
        print(f'{code}: 名称={info.get("Name")}, '
              f'流通股本={info.get("ActiveCapital")}万股, '
              f'总股本={info.get("J_zgb")}万股, '
              f'ST={info.get("IsSTGP")}')
    else:
        print(f'{code}: 错误 ErrorId={err}, 内容={info}')

# 测试列表格式 (去掉后缀)
for code in ['600000', '000001', '600519']:
    for suffix in ['.SH', '.SZ']:
        full = code + suffix
        info = tq.get_stock_info(stock_code=full, field_list=['Name'])
        eid = info.get('ErrorId', '?')
        if eid == '0':
            print(f'{full}: 成功, 名称={info.get("Name")}')
            break
    else:
        print(f'{code}: 所有后缀均失败')

tq.close()
