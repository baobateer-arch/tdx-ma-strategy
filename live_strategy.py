"""
实时交易策略 —— 盘中运行，14:30扫描选股，14:54买入，次日卖出

运行方式: python live_strategy.py
退出: Ctrl+C

注意:
  1. 需要通达信客户端已登录并运行
  2. 实时快照和扩展信息需要盘后数据已下载
  3. 买入信号通过 send_warn 发送到客户端 (warn_type='1'支持双击闪电买卖)
"""
import sys
import os
import time
import json
import signal
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Set
from collections import defaultdict

# 添加当前目录到 sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from config import *
from utils import is_trading_time, today_str, now_str
from data_fetcher import (
    init_tq, get_all_a_stocks, get_main_board_stocks,
    get_minute_kline, minute_kline_to_dataframe,
    get_realtime_snapshot, get_realtime_more_info,
    get_realtime_snapshots_batch, get_realtime_more_infos_batch,
    get_index_minute_kline
)
from screener import filter_main_board, run_live_pipeline
from intraday_analyzer import check_intraday_pattern

# ============================================================
# 全局状态
# ============================================================
EXIT_FLAG = False
TODAY_BUYS: List[Dict] = []          # 今日买入记录
YESTERDAY_BUYS: List[Dict] = []      # 昨日买入（今日需卖出）


def signal_handler(signum, frame):
    global EXIT_FLAG
    print("\n[信号] 收到退出信号，正在关闭...")
    EXIT_FLAG = True


# ============================================================
# 主策略类
# ============================================================

class LiveStrategy:
    def __init__(self):
        self.tq = None
        self.main_board_stocks: List[str] = []
        self.yesterday_signals: List[Dict] = []
        self.today_signals: List[Dict] = []

        # 自选板块名（用于发送结果到客户端）
        self.block_code = 'TDX_MA_STRAT'

    def initialize(self):
        """初始化连接"""
        print("[初始化] 连接通达信...")
        self.tq = init_tq()
        self.tq.initialize(__file__)

        print("[初始化] 获取主板股列表...")
        self.main_board_stocks = get_main_board_stocks(self.tq)
        print(f"[初始化] 主板股共 {len(self.main_board_stocks)} 只")

        # 创建自选板块
        try:
            self.tq.create_sector(block_code=self.block_code, block_name='TQ日内选股')
        except Exception:
            pass  # 板块可能已存在

    # ============================================================
    # 次日卖出监控 (09:30 - 10:00)
    # ============================================================

    def monitor_exit(self):
        """
        监控昨日买入的持仓股，在次日开盘后执行卖出

        在09:30-10:00之间运行，监控冲高回落信号
        """
        if not self.yesterday_signals:
            print("[卖出] 无昨日持仓，跳过")
            return

        print(f"[卖出] 监控 {len(self.yesterday_signals)} 只持仓股...")

        for sig in self.yesterday_signals:
            if EXIT_FLAG:
                break

            code = sig['code']
            buy_price = sig['buy_price']

            # 获取实时快照
            snap = get_realtime_snapshot(self.tq, code)
            if not snap:
                print(f"  {code}: 无法获取实时行情，跳过")
                continue

            try:
                now_price = float(snap.get('Now', 0))
                open_price = float(snap.get('Open', 0))
                high = float(snap.get('Max', 0))
            except (ValueError, TypeError):
                continue

            # 判断卖出逻辑
            if now_price <= 0:
                continue

            open_gain = (open_price - buy_price) / buy_price * 100
            max_gain = (high - buy_price) / buy_price * 100

            exit_price = now_price
            exit_type = 'monitor'

            if max_gain >= SURGE_PCT:
                # 冲高了 → 检查是否已回落
                pullback = (high - now_price) / high * 100
                if pullback >= PULLBACK_PCT:
                    exit_price = now_price
                    exit_type = 'surge_pullback'
                    print(f"  {code}: 冲高回落! 高{high:.2f} → 现{now_price:.2f} (回落{pullback:.1f}%)")
                else:
                    # 还在高位，继续持有等待
                    print(f"  {code}: 冲高{max_gain:.1f}%，回落仅{pullback:.1f}%，继续等待")
                    continue
            else:
                # 不冲高 → 开盘卖出
                exit_price = open_price
                exit_type = 'open_sell'
                print(f"  {code}: 未冲高(最高{max_gain:.1f}%)，开盘卖出 @ {open_price:.2f}")

            return_pct = (exit_price - buy_price) / buy_price * 100

            # 发送卖出预警
            try:
                self.tq.send_warn(
                    stock_list=[code],
                    time_list=[now_str()],
                    price_list=[f"{exit_price:.2f}"],
                    close_list=[f"{buy_price:.2f}"],
                    volum_list=['0'],
                    bs_flag_list=['1'],       # 卖出
                    warn_type_list=['1'],     # 支持双击闪电买卖
                    reason_list=[f"TQ策略卖出({exit_type}) 收益{return_pct:+.1f}%"],
                    count=1
                )
            except Exception as e:
                print(f"  {code}: 发送卖出信号失败: {e}")

            # 记录
            sig['exit_price'] = exit_price
            sig['exit_type'] = exit_type
            sig['return_pct'] = return_pct
            sig['exit_time'] = now_str()

            time.sleep(0.2)

    # ============================================================
    # 14:30 选股扫描
    # ============================================================

    def scan_at_1430(self):
        """14:30 开始选股扫描"""
        print(f"\n{'='*60}")
        print(f"[{now_str()}] 14:30 开始选股扫描")
        print(f"{'='*60}")

        # 刷新行情缓存
        print("[扫描] 刷新行情缓存...")
        try:
            self.tq.refresh_cache(market='AG', force=True)
        except Exception as e:
            print(f"  [警告] 刷新缓存失败: {e}")
        time.sleep(2)  # 等缓存刷新完成

        # 批量获取快照和扩展信息
        print(f"[扫描] 获取 {len(self.main_board_stocks)} 只主板股实时数据...")
        snapshots = get_realtime_snapshots_batch(self.tq, self.main_board_stocks)
        more_infos = get_realtime_more_infos_batch(self.tq, self.main_board_stocks)
        print(f"  快照: {len(snapshots)} 只, 扩展信息: {len(more_infos)} 只")

        # 运行实时筛选管线
        candidates, log = run_live_pipeline(
            self.main_board_stocks, snapshots, more_infos
        )
        print(f"  [筛选日志] 主板:{log.get('main_board','?')} → "
              f"涨幅:{log.get('gain_3_5','?')} → "
              f"市值:{log.get('market_cap','?')} → "
              f"量比:{log.get('volume_ratio','?')} → "
              f"换手:{log.get('turnover','?')}")

        if not candidates:
            print(f"[扫描] 无候选股票")
            return

        print(f"[扫描] {len(candidates)} 只通过预筛选，检查20日涨停+日内形态...")

        # 检查20日涨停（需要获取日线数据）
        today = today_str()
        # 获取候选股的日线数据
        limit_up_passed = []
        for code in candidates:
            try:
                raw = self.tq.get_market_data(
                    field_list=['Close', 'High'],
                    stock_list=[code],
                    period='1d',
                    count=LIMIT_UP_DAYS + 1,
                    dividend_type='front'
                )
                if raw and 'Close' in raw and code in raw['Close'].columns:
                    close_s = raw['Close'][code].astype(float)
                    high_s = raw['High'][code].astype(float)
                    # 计算每日涨幅
                    gains = close_s.pct_change() * 100
                    # 检查是否有涨停
                    for i in range(1, len(gains)):
                        if (gains.iloc[i] >= 9.5 and
                            close_s.iloc[i] / high_s.iloc[i] >= 0.998):
                            limit_up_passed.append(code)
                            break
            except Exception:
                continue
            time.sleep(0.05)

        print(f"  20日涨停: {len(limit_up_passed)} 只通过")

        if not limit_up_passed:
            return

        # 获取分钟线做日内形态检查
        today_str_val = today
        minute_data = {}
        for code in limit_up_passed:
            try:
                raw = get_minute_kline(self.tq, [code], today_str_val)
                df = minute_kline_to_dataframe(raw, code)
                if not df.empty:
                    minute_data[code] = df
            except Exception:
                continue
            time.sleep(0.05)

        # 获取大盘指数分钟线
        index_minute = {}
        try:
            idx_sh = get_index_minute_kline(self.tq, '000001.SH', today_str_val)
            if not idx_sh.empty:
                index_minute['SH'] = idx_sh
            idx_sz = get_index_minute_kline(self.tq, '399001.SZ', today_str_val)
            if not idx_sz.empty:
                index_minute['SZ'] = idx_sz
        except Exception:
            pass

        # 14:30 预检
        pre_passed = []
        for code in limit_up_passed:
            if code not in minute_data:
                continue
            mkt = 'SH' if '.SH' in code else 'SZ'
            idx_df = index_minute.get(mkt)
            passed, details = check_intraday_pattern(
                minute_data[code], idx_df, check_time="14:30"
            )
            if passed:
                pre_passed.append({'code': code, 'details': details})

        print(f"  14:30预检通过: {len(pre_passed)} 只")
        self.today_signals = pre_passed

        # 发送预选结果到客户端
        if pre_passed:
            codes = [s['code'] for s in pre_passed]
            self.tq.send_user_block(block_code='', stocks=codes)  # 临时条件股
            self.tq.send_message(
                f"MSG,TQ选股14:30预选|候选{len(pre_passed)}只|"
                + "|".join(codes[:10])
            )

    # ============================================================
    # 14:54 最终确认买入
    # ============================================================

    def confirm_at_1454(self):
        """14:54 最终确认并发送买入信号"""
        if not self.today_signals:
            print(f"[1454] 无候选信号，跳过")
            return

        print(f"\n[1454] 最终确认 {len(self.today_signals)} 只候选股...")

        today_str_val = today_str()

        # 重新获取分钟线（最新的14:54数据）
        confirmed = []
        for sig in self.today_signals:
            code = sig['code']
            try:
                raw = get_minute_kline(self.tq, [code], today_str_val)
                min_df = minute_kline_to_dataframe(raw, code)
                if min_df.empty:
                    continue

                mkt = 'SH' if '.SH' in code else 'SZ'
                # 获取指数数据
                try:
                    idx_code = INDEX_MAP.get(mkt, '000001.SH')
                    idx_raw = get_minute_kline(self.tq, [idx_code], today_str_val)
                    idx_df = minute_kline_to_dataframe(idx_raw, idx_code)
                except Exception:
                    idx_df = None

                passed, details = check_intraday_pattern(min_df, idx_df, check_time="14:54")
                if passed:
                    # 获取14:54价格
                    buy_price = None
                    for idx in min_df.index:
                        time_str = str(idx)
                        if len(time_str) >= 4:
                            try:
                                t_h = int(time_str[:2])
                                t_m = int(time_str[2:4])
                                if t_h * 60 + t_m >= 14 * 60 + 54:
                                    buy_price = float(min_df.loc[idx, 'Close'])
                                    break
                            except (ValueError, KeyError):
                                continue
                    if buy_price is None:
                        buy_price = float(min_df['Close'].iloc[-1])

                    confirmed.append({
                        'code': code,
                        'buy_price': buy_price,
                        'buy_date': today_str_val,
                        'details': details
                    })
            except Exception as e:
                print(f"  {code}: 确认失败 - {e}")
                continue
            time.sleep(0.05)

        # 限仓
        confirmed = confirmed[:MAX_POSITIONS]

        print(f"  [1454] 最终确认买入: {len(confirmed)} 只")

        if confirmed:
            # 发送买入信号
            try:
                self.tq.send_warn(
                    stock_list=[s['code'] for s in confirmed],
                    time_list=[now_str()] * len(confirmed),
                    price_list=[f"{s['buy_price']:.2f}" for s in confirmed],
                    close_list=[f"{s['buy_price']:.2f}" for s in confirmed],
                    volum_list=['0'] * len(confirmed),
                    bs_flag_list=['0'] * len(confirmed),      # 买入
                    warn_type_list=['1'] * len(confirmed),    # 双击闪电买卖
                    reason_list=[
                        f"TQ策略买入 涨幅{(s['buy_price']/s.get('prev_close', s['buy_price'])-1)*100:.1f}%"
                        for s in confirmed
                    ],
                    count=len(confirmed)
                )
                print(f"  [1454] 已发送 {len(confirmed)} 个买入预警到客户端")
            except Exception as e:
                print(f"  [1454] 发送预警失败: {e}")

            # 发送到自定义板块
            try:
                self.tq.send_user_block(
                    block_code=self.block_code,
                    stocks=[s['code'] for s in confirmed],
                    show=True
                )
            except Exception:
                pass

            # 记录本次买入
            self.yesterday_signals = confirmed

            # 打印详情
            for s in confirmed:
                print(f"    买入: {s['code']} @ {s['buy_price']:.2f}")

    # ============================================================
    # 主循环
    # ============================================================

    def run(self):
        """主循环：等待交易时段，在14:30触发扫描"""
        self.initialize()

        print(f"\n{'='*60}")
        print(f"TQ日内选股策略 - 实时模式")
        print(f"扫描时间: {SCAN_HOUR:02d}:{SCAN_MINUTE:02d}")
        print(f"买入时间: {BUY_HOUR:02d}:{BUY_MINUTE:02d}")
        print(f"按 Ctrl+C 退出")
        print(f"{'='*60}")

        scan_done_today = False
        confirm_done_today = False
        exit_done_today = False

        while not EXIT_FLAG:
            now = datetime.now()
            current_time = now.strftime("%H:%M")

            # 只在交易日运行
            if now.weekday() >= 5:  # 周六日
                print(f"[{current_time}] 非交易日(周末)，等待...", end='\r')
                time.sleep(60)
                continue

            # 09:30-10:00: 处理昨日持仓卖出
            if "09:30" <= current_time <= "10:10" and not exit_done_today and self.yesterday_signals:
                print(f"\n[{current_time}] 开盘卖出监控...")
                self.monitor_exit()
                exit_done_today = True

            # 14:30: 开始选股扫描
            if current_time >= f"{SCAN_HOUR:02d}:{SCAN_MINUTE:02d}" and not scan_done_today:
                # 确保不在休市时间
                if "11:30" < current_time < "13:00":
                    time.sleep(30)
                    continue
                self.scan_at_1430()
                scan_done_today = True

            # 14:54: 最终确认买入
            if current_time >= f"{BUY_HOUR:02d}:{BUY_MINUTE:02d}" and not confirm_done_today:
                self.confirm_at_1454()
                confirm_done_today = True

            # 15:10 后重置状态
            if current_time >= "15:10":
                if scan_done_today or confirm_done_today:
                    print(f"\n[{current_time}] 收盘，已重置状态")
                scan_done_today = False
                confirm_done_today = False
                exit_done_today = False
                # 等次日
                time.sleep(60)

            # 非关键时间，休眠
            time.sleep(5)

        self.tq.close()
        print("\n策略已退出。")


# ============================================================
# 入口
# ============================================================

def main():
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    strategy = LiveStrategy()
    strategy.run()


if __name__ == '__main__':
    main()
