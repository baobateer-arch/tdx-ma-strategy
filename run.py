"""
完整回测 — akshare数据 + vnpy引擎
策略: 14:30选股, 14:54买入, 次日卖出(冲高>3%回落>1.5%卖, 否则开盘卖)
"""
import sys, os, time
from datetime import datetime, timedelta
from collections import defaultdict
import pandas as pd
import numpy as np
import akshare as ak

# ========== 参数 ==========
GAIN_MIN, GAIN_MAX = 3.0, 5.0
LIMIT_UP_DAYS = 20
VR_MIN = 1.0
TURNOVER_MIN, TURNOVER_MAX = 5.0, 10.0
MCAP_MIN, MCAP_MAX = 50, 200
MAX_POSITIONS = 5
SURGE_PCT, PULLBACK_PCT = 3.0, 1.5
INIT_CASH = 100000
FEES, SLIPPAGE = 0.0003, 0.001

# ========== 1. 数据 ==========
print("=" * 60)
print("[1/4] 获取数据...")

# 股票列表
all_stocks = ak.stock_info_a_code_name()
all_stocks.columns = ['code', 'name']

# 主板过滤
def is_main_board(c):
    try:
        n = int(c)
        return not (300000 <= n <= 399999 or 688000 <= n <= 689999 or
                    800000 <= n <= 899999 or n >= 400000)
    except:
        return False

main_stocks = all_stocks[all_stocks['code'].apply(is_main_board)]
codes = main_stocks['code'].tolist()[:200]  # 先取前200只测试
print(f"主板股: {len(main_stocks)}只, 测试: {len(codes)}只")

# 日线
print("获取日线...")
daily_all = {}
for i, c in enumerate(codes):
    try:
        d = ak.stock_zh_a_hist(symbol=c, period='daily',
                               start_date='20260601', end_date='20260626',
                               adjust='qfq')
        if len(d) >= 25:
            # 统一列名
            d = d.rename(columns={'日期': 'date', '开盘': 'open', '收盘': 'close',
                                  '最高': 'high', '最低': 'low', '成交量': 'volume',
                                  '成交额': 'amount', '换手率': 'turnover'})
            d['date'] = pd.to_datetime(d['date'])
            d = d.set_index('date').sort_index()
            daily_all[c] = d
    except:
        pass
    if (i + 1) % 50 == 0:
        print(f"  {i + 1}/{len(codes)}")
print(f"日线获取: {len(daily_all)}只")

# 分钟线
print("获取分钟线...")
minute_all = {}
for c in codes:
    try:
        m = ak.stock_zh_a_minute(symbol=f'sh{c}' if int(c) >= 600000 else f'sz{c}',
                                 period='1', adjust='qfq')
        m['datetime'] = pd.to_datetime(m['day'])
        m['date'] = m['datetime'].dt.date
        m = m.rename(columns={'open': 'open', 'high': 'high', 'low': 'low',
                              'close': 'close', 'volume': 'volume', 'amount': 'amount'})
        m = m.set_index('datetime').sort_index()
        minute_all[c] = m
    except:
        pass
print(f"分钟线获取: {len(minute_all)}只")

# 日期范围
minute_dates = set()
for m in minute_all.values():
    minute_dates.update(m['date'].unique())
trading_dates = sorted([str(d) for d in minute_dates if d])
print(f"分钟线日期: {trading_dates[0]} ~ {trading_dates[-1]}, 共{len(trading_dates)}天")

# ========== 2. 选股 ==========
print("\n[2/4] 选股...")

def get_gain(code, date_str):
    """当日涨幅"""
    d = daily_all.get(code)
    if d is None:
        return None
    date = pd.Timestamp(date_str)
    if date not in d.index:
        return None
    pos = d.index.get_loc(date)
    if pos == 0:
        return None
    prev_c = d['close'].iloc[pos - 1]
    today_c = d['close'].iloc[pos]
    return (today_c - prev_c) / prev_c * 100

def has_limit_up(code, date_str, lookback=20):
    """回溯期内有涨停"""
    d = daily_all.get(code)
    if d is None:
        return False
    date = pd.Timestamp(date_str)
    if date not in d.index:
        return False
    pos = d.index.get_loc(date)
    start = max(0, pos - lookback)
    sub = d.iloc[start:pos + 1]
    if len(sub) < 2:
        return False
    close_s = sub['close'].astype(float)
    high_s = sub['high'].astype(float)
    gains = close_s.pct_change() * 100
    for i in range(1, len(gains)):
        if gains.iloc[i] >= 9.5:
            try:
                if close_s.iloc[i] / high_s.iloc[i] >= 0.998:
                    return True
            except:
                pass
    return False

def get_volume_ratio(code, date_str):
    """量比"""
    d = daily_all.get(code)
    if d is None:
        return None
    date = pd.Timestamp(date_str)
    if date not in d.index:
        return None
    pos = d.index.get_loc(date)
    today_v = float(d['volume'].iloc[pos])
    start = max(0, pos - 5)
    avg5 = d['volume'].iloc[start:pos].astype(float).mean() if pos > 0 else today_v
    return today_v / avg5 if avg5 > 0 else 1.0

def get_turnover(code, date_str):
    """换手率"""
    d = daily_all.get(code)
    if d is None:
        return None
    date = pd.Timestamp(date_str)
    if date not in d.index:
        return None
    pos = d.index.get_loc(date)
    return float(d['turnover'].iloc[pos]) if 'turnover' in d.columns else None

def get_mcap(code, date_str):
    """估算市值(亿)"""
    d = daily_all.get(code)
    if d is None:
        return None
    date = pd.Timestamp(date_str)
    if date not in d.index:
        return None
    pos = d.index.get_loc(date)
    close = float(d['close'].iloc[pos])
    amt = float(d['amount'].iloc[pos]) if 'amount' in d.columns else 0
    vol = float(d['volume'].iloc[pos])
    if vol > 0:
        avg_price = amt / vol
    else:
        avg_price = close
    # turnover = vol / float_shares * 100, float_shares = vol / turnover * 100
    turnover = float(d['turnover'].iloc[pos]) if 'turnover' in d.columns else 1
    if turnover > 0:
        float_shares = vol * 100 / turnover  # 流通股本(手)
        return close * float_shares / 1e8  # 亿元(近似)
    return None

def check_intraday(minute_df, date_str, check_time):
    """日内形态检查: VWAP上方 + 创新高回踩不破"""
    date = pd.Timestamp(date_str)
    m = minute_df[minute_df['date'] == date].copy()
    if m.empty:
        return False

    # 截取到检查时间
    h, mm = map(int, check_time.split(':'))
    cutoff = pd.Timestamp(f"{date_str} {h:02d}:{mm:02d}:00")
    m = m[m.index <= cutoff]
    if len(m) < 10:
        return False

    # VWAP
    cum_amt = m['amount'].astype(float).cumsum()
    cum_vol = m['volume'].astype(float).cumsum()
    vwap = cum_amt / cum_vol.replace(0, np.nan)
    vwap = vwap.fillna(m['close'].astype(float))

    close = m['close'].astype(float)
    above = (close > vwap).sum() / len(close)
    if above < 0.8:
        return False

    # 新高回踩
    high = m['high'].astype(float)
    low = m['low'].astype(float)
    high_idx = high.idxmax()
    high_pos = m.index.get_loc(high_idx)
    if high_pos < 5 or high_pos >= len(m) - 2:
        return True  # 没有有效新高，放行

    post_low = low.iloc[high_pos + 1:].min()
    post_low_idx = low.iloc[high_pos + 1:].idxmin()
    if post_low_idx in vwap.index:
        if post_low < vwap[post_low_idx]:
            return False
    return True

# 逐日选股
buy_signals = []
for i, ds in enumerate(trading_dates):
    if i == 0:
        continue
    print(f"  {ds}:", end=" ")

    passed = []
    for c in codes:
        # 涨幅
        gain = get_gain(c, ds)
        if gain is None or not (GAIN_MIN <= gain <= GAIN_MAX):
            continue
        # 涨停
        if not has_limit_up(c, ds, LIMIT_UP_DAYS):
            continue
        # 量比
        vr = get_volume_ratio(c, ds)
        if vr is None or vr <= VR_MIN:
            continue
        # 换手率
        to = get_turnover(c, ds)
        if to is None or not (TURNOVER_MIN <= to <= TURNOVER_MAX):
            continue
        # 市值
        mc = get_mcap(c, ds)
        if mc is None or not (MCAP_MIN <= mc <= MCAP_MAX):
            continue
        # 分钟线
        mf = minute_all.get(c)
        if mf is None:
            continue
        # 日内形态
        if not check_intraday(mf, ds, "14:30"):
            continue
        if not check_intraday(mf, ds, "14:54"):
            continue
        # 买入价
        cutoff = pd.Timestamp(f"{ds} 14:54:00")
        day_m = mf[(mf['date'] == pd.Timestamp(ds).date()) & (mf.index <= cutoff)]
        if day_m.empty:
            continue
        buy_price = float(day_m['close'].iloc[-1])
        passed.append((c, buy_price))

    passed = passed[:MAX_POSITIONS]
    if passed:
        for c, bp in passed:
            buy_signals.append({'code': c, 'buy_date': ds, 'buy_price': bp})
    print(f"{len(passed)}个信号")

print(f"\n总信号: {len(buy_signals)}个")

# ========== 3. vnpy 回测 ==========
print("\n[3/4] vnpy回测...")

from vnpy.trader.constant import Exchange, Interval
from vnpy.trader.object import BarData
from vnpy_ctastrategy.backtesting import BacktestingEngine

# 准备 BarData
all_bars = []
symbol_bars = defaultdict(list)
for sig in buy_signals:
    c = sig['code']
    buy_date = sig['buy_date']
    mf = minute_all.get(c)
    if mf is None:
        continue
    # 买日+次日
    next_date = trading_dates[trading_dates.index(buy_date) + 1] if buy_date in trading_dates and trading_dates.index(buy_date) + 1 < len(trading_dates) else None
    if next_date is None:
        continue
    for target_date in [buy_date, next_date]:
        day_m = mf[mf['date'] == pd.Timestamp(target_date).date()]
        for idx, row in day_m.iterrows():
            # 确定 exchange
            code_int = int(c)
            exch = Exchange.SSE if 600000 <= code_int <= 609999 else Exchange.SZSE
            vt_sym = f"{c}.{exch.value}"
            bar = BarData(
                gateway_name='AK',
                symbol=vt_sym,
                exchange=exch,
                datetime=idx.to_pydatetime() if hasattr(idx, 'to_pydatetime') else idx,
                interval=Interval.MINUTE,
                open_price=float(row['open']),
                high_price=float(row['high']),
                low_price=float(row['low']),
                close_price=float(row['close']),
                volume=float(row['volume']),
                turnover=float(row.get('amount', 0)),
                open_interest=0.0,
            )
            symbol_bars[vt_sym].append(bar)

for vt_sym in symbol_bars:
    symbol_bars[vt_sym].sort(key=lambda b: b.datetime)
    all_bars.extend(symbol_bars[vt_sym])
all_bars.sort(key=lambda b: b.datetime)

print(f"BarData: {len(all_bars)}条, {len(symbol_bars)}个标的")

# 策略
SIGNALS_BY_DATE = defaultdict(list)
for sig in buy_signals:
    c = sig['code']
    code_int = int(c)
    exch = Exchange.SSE if 600000 <= code_int <= 609999 else Exchange.SZSE
    vt = f"{c}.{exch.value}"
    SIGNALS_BY_DATE[sig['buy_date']].append({'vt_symbol': vt, 'buy_price': sig['buy_price']})

class IntradayStrategy:
    """自定义策略（不用CtaTemplate避免vt_symbols限制）"""
    def __init__(self, engine, vt_symbols):
        self.engine = engine
        self.vt_symbols = vt_symbols
        self.my_symbol = vt_symbols[0] if isinstance(vt_symbols, list) else vt_symbols
        self.in_position = False
        self.buy_price = 0.0
        self.buy_date = ''
        self.high_water = 0.0
        self.watch_triggered = False
        self.open_price = 0.0

    def on_bar(self, bar):
        bar_date = bar.datetime.strftime('%Y-%m-%d')
        bar_time = bar.datetime.strftime('%H:%M')

        # 次日卖出
        if self.in_position and bar_date > self.buy_date:
            if self.high_water == 0:
                self.open_price = bar.open_price
            if bar.high_price > self.high_water:
                self.high_water = bar.high_price

            max_gain = (self.high_water - self.buy_price) / self.buy_price * 100
            if max_gain >= SURGE_PCT:
                self.watch_triggered = True

            should_sell, sell_price, exit_type = False, bar.close_price, ''
            if self.watch_triggered:
                pb = (self.high_water - bar.close_price) / self.high_water * 100
                if pb >= PULLBACK_PCT:
                    should_sell, sell_price, exit_type = True, bar.close_price, 'surge_pullback'
            if not self.watch_triggered and bar_time >= '14:50':
                should_sell, sell_price, exit_type = True, self.open_price or bar.close_price, 'open_sell'
            if bar_time >= '14:57' and not should_sell:
                should_sell, sell_price, exit_type = True, bar.close_price, 'force_close'

            if should_sell:
                ret = (sell_price - self.buy_price) / self.buy_price * 100
                self.in_position = False
                self.buy_price = 0.0
                self.buy_date = ''
                self.high_water = 0.0
                self.watch_triggered = False
                self.open_price = 0.0
                return {'action': 'sell', 'price': sell_price, 'return': ret, 'type': exit_type}

        # 14:54 买入
        if bar_time == '14:54' and not self.in_position:
            sigs = SIGNALS_BY_DATE.get(bar_date, [])
            for s in sigs:
                if s['vt_symbol'] == self.my_symbol:
                    self.buy_price = s['buy_price']
                    self.in_position = True
                    self.buy_date = bar_date
                    return {'action': 'buy', 'price': bar.close_price}

        return None

# 手动回测循环
print("运行回测...")
trades = []
cash = INIT_CASH
positions = {}  # {vt_symbol: strategy_instance}
# 按时间排序去重日期
unique_syms = set()
for bar in all_bars:
    unique_syms.add(bar.vt_symbol)
    sym = bar.vt_symbol

    # 买入检查
    if sym not in positions:
        bar_date = bar.datetime.strftime('%Y-%m-%d')
        bar_time = bar.datetime.strftime('%H:%M')
        if bar_time == '14:54':
            sigs = SIGNALS_BY_DATE.get(bar_date, [])
            for s in sigs:
                if s['vt_symbol'] == sym:
                    strat = IntradayStrategy(None, [sym])
                    result = strat.on_bar(bar)
                    if result and result['action'] == 'buy':
                        positions[sym] = {
                            'strat': strat,
                            'buy_price': result['price'],
                            'buy_date': bar_date,
                            'shares': max(int(INIT_CASH * 0.2 / result['price'] / 100) * 100, 100)
                        }
                        cost = positions[sym]['shares'] * result['price'] * (1 + FEES)
                        cash -= cost

    # 卖出检查
    if sym in positions:
        result = positions[sym]['strat'].on_bar(bar)
        if result and result['action'] == 'sell':
            proceeds = positions[sym]['shares'] * result['price'] * (1 - FEES)
            cash += proceeds
            trades.append({
                'symbol': sym,
                'buy_date': positions[sym]['buy_date'],
                'buy_price': positions[sym]['buy_price'],
                'sell_price': result['price'],
                'return_pct': result['return'],
                'exit_type': result['type'],
                'shares': positions[sym]['shares'],
            })
            del positions[sym]

# 清仓
for sym, pos in list(positions.items()):
    # 以最后已知价格卖出
    last_bar = symbol_bars[sym][-1]
    sell_price = last_bar.close_price
    proceeds = pos['shares'] * sell_price * (1 - FEES)
    cash += proceeds
    trades.append({
        'symbol': sym,
        'buy_date': pos['buy_date'],
        'buy_price': pos['buy_price'],
        'sell_price': sell_price,
        'return_pct': (sell_price - pos['buy_price']) / pos['buy_price'] * 100,
        'exit_type': 'force_close',
        'shares': pos['shares'],
    })

# ========== 4. 统计 ==========
print(f"\n[4/4] 统计报告")
print("=" * 60)

if not trades:
    print("无交易记录")
    sys.exit(0)

print(f"总交易: {len(trades)}笔")
returns = [t['return_pct'] for t in trades]
wins = sum(1 for r in returns if r > 0)
total_ret = (cash - INIT_CASH) / INIT_CASH * 100
print(f"初始资金: {INIT_CASH:,.0f}")
print(f"最终资金: {cash:,.0f}")
print(f"总收益率: {total_ret:+.2f}%")
print(f"胜率: {wins}/{len(trades)} = {wins/len(trades)*100:.1f}%")
print(f"平均收益: {np.mean(returns):+.2f}%")
print(f"最大盈利: {max(returns):+.2f}%")
print(f"最大亏损: {min(returns):+.2f}%")

exit_types = defaultdict(list)
for t in trades:
    exit_types[t['exit_type']].append(t['return_pct'])
print("卖出类型:")
for et, rets in exit_types.items():
    print(f"  {et}: {len(rets)}笔, 平均{np.mean(rets):+.2f}%")

# 资金曲线
daily_vals = []
equity = INIT_CASH
for t in sorted(trades, key=lambda x: x['buy_date']):
    pnl = t['shares'] * t['sell_price'] - t['shares'] * t['buy_price']
    equity += pnl
    daily_vals.append(equity)

if daily_vals:
    peak = INIT_CASH
    max_dd = 0
    for v in daily_vals:
        peak = max(peak, v)
        dd = (peak - v) / peak * 100
        max_dd = max(max_dd, dd)
    print(f"最大回撤: {max_dd:.2f}%")

# 导出
pd.DataFrame(trades).to_csv(os.path.join(os.path.dirname(__file__), 'trades.csv'),
                             index=False, encoding='utf-8-sig')
print(f"\n交易明细已导出: trades.csv")
