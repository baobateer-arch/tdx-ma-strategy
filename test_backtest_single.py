"""单日回测快速验证"""
import sys, os, time
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from config import *
from data_fetcher import (
    init_tq, get_daily_kline, get_minute_kline,
    minute_kline_to_dataframe, get_stock_info_batch,
    get_index_minute_kline, get_trading_days
)
from screener import run_backtest_pipeline
from intraday_analyzer import check_intraday_pattern

# 初始化
tq = init_tq()
tq.initialize(__file__)

# 获取测试范围
print(f"配置: 快速模式={QUICK_MODE}, 选股池={QUICK_SECTOR}")
print(f"回测区间: {BACKTEST_START} -> {BACKTEST_END}")

# 获取交易日
trading_days = get_trading_days(tq, BACKTEST_START, BACKTEST_END)
print(f"交易日数: {len(trading_days)}")
print(f"首5日: {trading_days[:5]}")
print(f"末5日: {trading_days[-5:]}")

# 获取股票池
if QUICK_MODE:
    stocks = tq.get_stock_list_in_sector(block_code=QUICK_SECTOR, list_type=0)
    stocks = [s for s in stocks if not (
        '.BJ' in s or
        any(s.replace('.SH','').replace('.SZ','').startswith(p)
            for p in ['300','301','688']))
    ]
    print(f"\n{QUICK_SECTOR} 主板成分股: {len(stocks)} 只")
else:
    stocks = tq.get_stock_list(market='5')
    print(f"\n全A股: {len(stocks)} 只")

# 测试单日 (选第一个交易日)
test_date = trading_days[1]  # 第二天才有前收
print(f"\n=== 测试日期: {test_date} ===")

# 获取日线数据
print("获取日线数据...")
# 获取近30天+当天
ext_start = (pd.to_datetime(test_date) - pd.Timedelta(days=60)).strftime('%Y%m%d')

raw = get_daily_kline(
    tq, stocks[:50],  # 限制50只测试
    start_time=ext_start,
    end_time=test_date,
    dividend_type='front'
)

if raw and 'Close' in raw:
    close_df = raw['Close']
    n_stocks = len(close_df.columns)
    n_days = len(close_df)
    print(f"  获取到 {n_stocks} 只股票, {n_days} 天数据")
    print(f"  日期范围: {close_df.index[0]} -> {close_df.index[-1]}")

    # 提取当日和前日数据
    today_closes = {}
    prev_closes = {}
    today_volumes = {}

    for code in close_df.columns:
        if test_date in close_df.index:
            pos = close_df.index.get_loc(test_date)
            today_closes[code] = float(close_df[code].iloc[pos])
            if 'Volume' in raw and code in raw['Volume'].columns:
                today_volumes[code] = float(raw['Volume'][code].iloc[pos])
            if pos > 0:
                prev_closes[code] = float(close_df[code].iloc[pos - 1])
            else:
                prev_closes[code] = today_closes[code]

    today_close_s = pd.Series(today_closes)
    prev_close_s = pd.Series(prev_closes)
    today_vol_s = pd.Series(today_volumes)

    # 量比
    volume_ratios = {}
    for code in close_df.columns:
        if code in today_volumes:
            pos = close_df.index.get_loc(test_date)
            vol_data = raw['Volume'][code].astype(float)
            if pos > 0:
                avg_5d = vol_data.iloc[max(0, pos-5):pos].mean()
            else:
                avg_5d = vol_data.iloc[pos]
            vr = today_volumes[code] / avg_5d if avg_5d > 0 else 1.0
            volume_ratios[code] = vr
    volume_ratios_s = pd.Series(volume_ratios)

    # 获取股票基础信息
    print("获取股票基础信息...")
    batch = list(close_df.columns)
    stock_infos = get_stock_info_batch(
        tq, batch,
        fields=['ActiveCapital', 'J_zgb', 'Name', 'IsSTGP']
    )
    print(f"  获取到 {len(stock_infos)} 只股票基础信息")

    # 准备日线字典
    daily_dict = {}
    for code in close_df.columns:
        pos = close_df.index.get_loc(test_date)
        start_pos = max(0, pos - LIMIT_UP_DAYS)
        df = pd.DataFrame(index=close_df.index[start_pos:pos+1])
        df['Close'] = raw['Close'][code].astype(float)
        if 'High' in raw and code in raw['High'].columns:
            df['High'] = raw['High'][code].astype(float)
        if 'Volume' in raw and code in raw['Volume'].columns:
            df['Volume'] = raw['Volume'][code].astype(float)
        daily_dict[code] = df

    # 运行筛选管线
    print("\n运行筛选管线...")
    passed, log = run_backtest_pipeline(
        list(close_df.columns),
        today_close_s,
        prev_close_s,
        today_vol_s,
        volume_ratios_s,
        stock_infos,
        daily_dict
    )

    print(f"筛选日志: {log}")

    # 调试: 打印每个筛选阶段的结果
    print("\n[调试] 各阶段详情:")
    for code in list(close_df.columns)[:10]:
        g = (today_close_s[code] - prev_close_s[code]) / prev_close_s[code] * 100 if code in prev_close_s else 0
        mc = 'N/A'
        if code in stock_infos:
            info = stock_infos[code]
            zgb = float(info.get('J_zgb', 0))
            close_val = today_close_s.get(code, 0)
            mc = close_val * zgb / 10000
        vr = volume_ratios.get(code, 'N/A')
        tv = today_vol_s.get(code, 'N/A')
        print(f"  {code}: 涨幅={g:.1f}%, 市值={mc}亿, 量比={vr}, "
              f"成交量={tv}, 名称={stock_infos.get(code,{}).get('Name','?' )}")

    print(f"\n预筛选通过: {len(passed)} 只")
    if passed:
        print(f"候选股: {list(passed)[:10]}")

    # 如果有候选股，检查日内形态
    if passed:
        print(f"\n检查日内形态 (日期={test_date})...")
        candidates = list(passed)

        # 刷新分钟线缓存
        print("  刷新分钟线缓存...")
        tq.refresh_kline(stock_list=candidates[:5], period='1m')

        # 获取分钟线
        print("  获取分钟线...")
        raw_min = get_minute_kline(tq, candidates[:5], test_date)

        for code in candidates[:5]:
            min_df = minute_kline_to_dataframe(raw_min, code)
            if min_df.empty:
                print(f"    {code}: 无分钟线数据")
                continue

            # 获取对应大盘指数分钟线
            mkt = 'SH' if '.SH' in code else 'SZ'
            idx_code = INDEX_MAP.get(mkt, '000001.SH')
            idx_df = get_index_minute_kline(tq, idx_code, test_date)

            # 14:30 检查
            passed_1430, details_1430 = check_intraday_pattern(
                min_df, idx_df, check_time="14:30"
            )

            # 14:54 检查
            passed_1454, details_1454 = check_intraday_pattern(
                min_df, idx_df, check_time="14:54"
            )

            print(f"    {code}: 14:30={passed_1430}, 14:54={passed_1454}")
            if not passed_1430:
                print(f"      14:30失败原因: {details_1430.get('details',{}).get('fail_reason','?')}")
            if not passed_1454:
                print(f"      14:54失败原因: {details_1454.get('details',{}).get('fail_reason','?')}")

tq.close()
print("\n[OK] 单日测试完成!")
