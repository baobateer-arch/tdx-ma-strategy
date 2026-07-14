"""
export_for_server.py - 从本地TDX(tqcenter)导出日线数据为CSV，上传到阿里云服务器
格式对齐: date,open,close,high,low,volume,amount,turnover
"""
import sys
import os
import time
import pandas as pd
import numpy as np
from pathlib import Path

# ---- 初始化 tqcenter ----
from utils import get_tdx_install_path
tdx_root = get_tdx_install_path()
if not tdx_root:
    tdx_root = r"D:\tdx"
user_path = os.path.join(tdx_root, 'PYPlugins', 'user')
if user_path not in sys.path:
    sys.path.insert(0, user_path)
from tqcenter import tq
tq.initialize(__file__)

# ---- 配置 ----
OUTPUT_DIR = Path(r"C:\Users\希石\Desktop\tdx-ma-strategy\export_csvs")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

START_DATE = "20240101"
BATCH_SIZE = 80  # 每批股票数，tqcenter单次有限制

# ---- 获取全A股列表 ----
print("获取全A股股票列表...")
all_stocks = tq.get_stock_list(market='5')  # 全A股
print(f"共 {len(all_stocks)} 只股票")

# 代码格式转换: 000001.SZ -> 000001
def strip_exchange(code):
    return code.replace('.SH', '').replace('.SZ', '').replace('.BJ', '')

# 服务器需要的列名
COLUMN_MAP = {
    'Open': 'open',
    'Close': 'close',
    'High': 'high',
    'Low': 'low',
    'Volume': 'volume',
    'Amount': 'amount',
}

def fetch_and_save_batch(stocks_batch, batch_idx, total_batches):
    """抓取一批股票并保存为独立CSV"""
    print(f"[{batch_idx}/{total_batches}] 抓取 {len(stocks_batch)} 只...", end=" ", flush=True)

    try:
        raw = tq.get_market_data(
            field_list=['Open', 'Close', 'High', 'Low', 'Volume', 'Amount'],
            stock_list=stocks_batch,
            period='1d',
            dividend_type='front',  # 前复权
            start_time=START_DATE,
            fill_data=True,
        )
    except Exception as e:
        print(f"批次失败: {e}")
        return 0

    if not raw or 'Close' not in raw:
        print("无数据返回")
        return 0

    close_df = raw['Close']
    if close_df.empty:
        print("Close为空")
        return 0

    saved = 0
    for tdx_code in close_df.columns:
        short_code = strip_exchange(tdx_code)
        csv_path = OUTPUT_DIR / f"{short_code}.csv"

        # 检查是否已存在
        if csv_path.exists():
            saved += 1
            continue

        # 构建 DataFrame
        df = pd.DataFrame(index=close_df.index)
        df['date'] = pd.to_datetime(df.index).strftime('%Y-%m-%d')

        for tdx_field, csv_field in COLUMN_MAP.items():
            if tdx_field in raw and tdx_code in raw[tdx_field].columns:
                df[csv_field] = raw[tdx_field][tdx_code].astype(float)

        # turnover: tqcenter不直接提供，填0占位（服务器代码会处理）
        df['turnover'] = 0.0

        # 列顺序对齐服务器
        df = df[['date', 'open', 'close', 'high', 'low', 'volume', 'amount', 'turnover']]

        # 去除非交易日
        df = df.dropna(subset=['open', 'close', 'high', 'low'])
        df = df[df['volume'] > 0]

        if df.empty:
            continue

        df.to_csv(csv_path, index=False)
        saved += 1

    print(f"保存 {saved} 只")
    return saved


# ---- 分批执行 ----
total = len(all_stocks)
batches = [all_stocks[i:i+BATCH_SIZE] for i in range(0, total, BATCH_SIZE)]
total_batches = len(batches)

print(f"分 {total_batches} 批，每批 {BATCH_SIZE} 只")
print(f"日期范围: {START_DATE} ~ 今天")
print(f"输出目录: {OUTPUT_DIR}")
print()

total_saved = 0
for i, batch in enumerate(batches, 1):
    n = fetch_and_save_batch(batch, i, total_batches)
    total_saved += n
    time.sleep(0.3)  # 批次间隔

print(f"\n完成! 共保存 {total_saved} 只股票到 {OUTPUT_DIR}")
print(f"文件数: {len(list(OUTPUT_DIR.glob('*.csv')))}")
