"""
vnpy CTA策略 —— TdxIntradayStrategy

基于预筛选信号的日内策略（单标的版本）：
  - 14:54 买入预筛选通过的股票
  - 次日：冲高(>3%)回落(>1.5%)卖出，否则开盘卖出

该策略设计为配合 vnpy_backtest.py 使用：
  1. 外部筛选管线预先计算每日买入信号 → SIGNAL_MAP
  2. 每个交易标的创建独立的 BacktestingEngine + 策略实例
  3. 逐分钟 K 线驱动，精确执行买卖
"""
from datetime import datetime
from typing import Dict, List

from vnpy_ctastrategy import CtaTemplate
from vnpy.trader.object import BarData, TradeData

# ============================================================
# 全局信号映射（由 backtest 主程序注入）
# ============================================================
SIGNAL_MAP: Dict[str, List[dict]] = {}

SURGE_PCT = 3.0
PULLBACK_PCT = 1.5


class TdxIntradayStrategy(CtaTemplate):
    """
    日内选股策略（单标的）

    由 vnpy_backtest.py 为每个 vt_symbol 创建独立实例，
    SIGNAL_MAP 和参数通过模块级变量注入。
    """

    author = "TDX Quant"

    # vnpy 可调参数
    surge_pct = SURGE_PCT
    pullback_pct = PULLBACK_PCT

    def __init__(self, cta_engine, strategy_name, vt_symbols, setting):
        super().__init__(cta_engine, strategy_name, vt_symbols, setting)

        # 本实例关注的标的
        if isinstance(vt_symbols, list) and vt_symbols:
            self.my_symbol = vt_symbols[0]
        elif isinstance(vt_symbols, str):
            self.my_symbol = vt_symbols
        else:
            self.my_symbol = ''

        # 持仓状态
        self.in_position = False
        self.buy_price = 0.0
        self.buy_date = ''

        # 次日卖出监控
        self.high_water = 0.0
        self.watch_triggered = False
        self.open_price = 0.0   # 次日开盘价

        # 统计
        self.trade_count = 0
        self.win_count = 0
        self.last_trade_day = ''

    def on_init(self):
        self.write_log(f"策略初始化: {self.my_symbol}")

    def on_start(self):
        self.write_log(f"策略启动: {self.my_symbol}")

    def on_stop(self):
        self.write_log(f"策略停止: 交易{self.trade_count}笔")

    def on_bar(self, bar: BarData):
        """处理每根分钟K线"""
        bar_date = bar.datetime.strftime('%Y%m%d')
        bar_hour = bar.datetime.hour
        bar_minute = bar.datetime.minute

        # 日期切换
        if bar_date != self.last_trade_day:
            self.last_trade_day = bar_date

        # ========== 次日卖出逻辑 ==========
        if self.in_position and bar_date > self.buy_date:
            self._handle_exit(bar)

        # ========== 14:54 买入逻辑 ==========
        if bar_hour == 14 and bar_minute == 54:
            if self.in_position:
                return  # 已有持仓

            # 查找今日是否有该标的的买入信号
            if bar_date in SIGNAL_MAP:
                for sig in SIGNAL_MAP[bar_date]:
                    if sig['vt_symbol'] == self.my_symbol:
                        self.buy_price = sig['buy_price']
                        # 以当前K线收盘价成交
                        self.buy(bar.close_price, 1)
                        self.in_position = True
                        self.buy_date = bar_date
                        self.trade_count += 1
                        self.write_log(
                            f"[买入] {self.my_symbol} @ "
                            f"{self.buy_price:.2f} ({bar_date})"
                        )
                        break

    def _handle_exit(self, bar: BarData):
        """处理次日卖出"""
        bar_time = bar.datetime.strftime('%H:%M')

        # 首根K线：记录开盘价
        if not self.watch_triggered and self.high_water == 0:
            self.open_price = bar.open_price

        # 更新当日最高点
        if bar.high_price > self.high_water:
            self.high_water = bar.high_price

        max_gain = (self.high_water - self.buy_price) / self.buy_price * 100

        # 冲高判断
        if max_gain >= self.surge_pct:
            self.watch_triggered = True

        should_sell = False
        sell_price = bar.close_price
        exit_type = ''

        if self.watch_triggered:
            # 已冲高 → 监控回落
            pullback = (self.high_water - bar.close_price) / self.high_water * 100
            if pullback >= self.pullback_pct:
                should_sell = True
                sell_price = bar.close_price
                exit_type = 'surge_pullback'

        # 未冲高 → 14:50 强制以开盘价卖出
        if not self.watch_triggered and bar_time >= '14:50':
            should_sell = True
            sell_price = self.open_price if self.open_price > 0 else bar.close_price
            exit_type = 'open_sell'

        # 收盘前强制清仓
        if bar_time >= '14:57' and not should_sell:
            should_sell = True
            sell_price = bar.close_price
            exit_type = 'force_close'

        if should_sell:
            self.sell(sell_price, 1)
            return_pct = (sell_price - self.buy_price) / self.buy_price * 100
            if return_pct > 0:
                self.win_count += 1
            self.write_log(
                f"[卖出] {self.my_symbol} {self.buy_price:.2f}→"
                f"{sell_price:.2f} ({return_pct:+.2f}%) [{exit_type}]"
            )
            # 重置
            self.in_position = False
            self.buy_price = 0.0
            self.buy_date = ''
            self.high_water = 0.0
            self.watch_triggered = False
            self.open_price = 0.0

    def on_trade(self, trade: TradeData):
        pass
