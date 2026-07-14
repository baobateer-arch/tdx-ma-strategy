"""
TDX A股日内选股策略 — 完整回测
=================================
策略: 14:30扫描主板股 → 多条件筛选 → 14:54买入 → 次日卖出
数据: 全部来自本地通达信客户端 (tqcenter)
"""
import sys, os, time
from datetime import datetime, timedelta
from collections import defaultdict
import pandas as pd
import numpy as np

# 项目根目录
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import (
    BACKTEST_START, BACKTEST_END, STOCK_UNIVERSE,
    GAIN_MIN, GAIN_MAX, LIMIT_UP_DAYS, VOLUME_RATIO_MIN,
    TURNOVER_MIN, TURNOVER_MAX, MARKET_CAP_MIN, MARKET_CAP_MAX,
    SURGE_PCT, PULLBACK_PCT, INDEX_MAP,
    INIT_CASH, MAX_POSITIONS, POSITION_SIZE, FEES
)
from data_fetcher import (
    init_tq, get_daily_kline, get_minute_kline,
    minute_kline_to_dataframe, get_stock_info_batch,
    get_index_minute_kline, get_trading_days
)
from intraday_analyzer import check_intraday_pattern


def is_main_board(code):
    """主板过滤: 排除创业板/科创板/北交所"""
    n = code.replace('.SH','').replace('.SZ','').replace('.BJ','')
    try:
        n = int(n)
        return not (300000 <= n <= 399999 or 688000 <= n <= 689999 or 800000 <= n <= 899999)
    except:
        return False


def check_limit_up_20d(close_s, high_s):
    """检查20日内是否有涨停 (涨幅>=9.5% 且 收盘≈最高)"""
    if len(close_s) < 2:
        return False
    close_s = close_s.sort_index()
    high_s = high_s.sort_index()
    rc = close_s.tail(LIMIT_UP_DAYS + 1)
    rh = high_s.tail(LIMIT_UP_DAYS + 1)
    gains = rc.pct_change() * 100
    for i in range(1, len(gains)):
        if gains.iloc[i] >= 9.5 and rc.iloc[i] / rh.iloc[i] >= 0.998:
            return True
    return False


def get_close_at_time(minute_df, check_time):
    """获取指定时刻的收盘价"""
    h, m = map(int, check_time.split(':'))
    target = h * 60 + m
    for idx in minute_df.index:
        ts = str(idx)
        if len(ts) >= 4:
            try:
                ih, im = int(ts[:2]), int(ts[2:4])
                if ih * 60 + im >= target:
                    return float(minute_df.loc[idx, 'Close'])
            except:
                continue
    return float(minute_df['Close'].iloc[-1]) if not minute_df.empty else None


def log(msg):
    """带时间戳的日志"""
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

def run():
    t_start = time.time()

    # ================================================================
    # 1. 初始化 TDX
    # ================================================================
    log("=" * 60)
    log("[1/5] 连接通达信...")
    tq = init_tq(os.path.abspath(__file__))
    log("  连接成功")

    # ================================================================
    # 2. 股票池 & 交易日历
    # ================================================================
    log("[2/5] 获取股票池和交易日历...")
    if STOCK_UNIVERSE in ('5','50','25','24','26','27'):
        raw = tq.get_stock_list(market=STOCK_UNIVERSE)
    else:
        try:
            raw = tq.get_stock_list_in_sector(block_code=STOCK_UNIVERSE, list_type=0)
        except:
            raw = tq.get_stock_list(market='50')
    universe = [s for s in raw if is_main_board(s)]
    log(f"  股票池: {len(universe)} 只主板股")

    trading_days = get_trading_days(tq, BACKTEST_START, BACKTEST_END)
    log(f"  交易日: {len(trading_days)} 天 ({trading_days[0]}~{trading_days[-1]})")

    # ================================================================
    # 3. 预加载全部日线数据（一次性，避免逐日请求3199只股票）
    # ================================================================
    log(f"[3/5] 预加载日线数据 ({len(universe)}只股票)...")
    t0 = time.time()
    ext_start = (datetime.strptime(BACKTEST_START, "%Y%m%d") -
                 timedelta(days=60)).strftime("%Y%m%d")
    raw_all = get_daily_kline(tq, universe,
                              start_time=ext_start, end_time=BACKTEST_END,
                              dividend_type='front')
    if not raw_all or 'Close' not in raw_all:
        log("日线数据加载失败！请检查通达信是否下载了日线数据")
        tq.close()
        return
    close_all = raw_all['Close'].astype(float)
    # TDX返回的索引是 Timestamp 格式，转为 YYYYMMDD 字符串做映射
    date_map = {str(d)[:10].replace('-', ''): d for d in close_all.index}
    vol_all = raw_all['Volume'].astype(float) if 'Volume' in raw_all else pd.DataFrame()
    high_all = raw_all['High'].astype(float) if 'High' in raw_all else pd.DataFrame()
    log(f"  日线加载完成，耗时{(time.time()-t0):.1f}s，覆盖{len(close_all)}个日期")
    # 调试：打印日期格式
    sample_dates = list(close_all.index[:3])
    log(f"  日线日期示例(原始): {sample_dates}")
    log(f"  交易日示例: {trading_days[1:4]}")
    matched = sum(1 for d in trading_days if date_map.get(d))
    log(f"  交易日匹配日线: {matched}/{len(trading_days)}")

    # ================================================================
    # 3.5 预加载全部股票基础信息（一次性，避免逐日逐只调用TDX）
    # ================================================================
    log(f"[3.5/5] 预加载股票基础信息 ({len(universe)}只)...")
    t0 = time.time()
    all_stock_infos = get_stock_info_batch(
        tq, universe,
        fields=['ActiveCapital', 'J_zgb', 'IsSTGP'])
    log(f"  基础信息加载完成，耗时{(time.time()-t0):.1f}s，获取{len(all_stock_infos)}只")

    # ================================================================
    # 4. 逐日筛选（纯内存操作）
    # ================================================================
    log(f"[4/5] 逐日筛选 ({len(trading_days)}天)...")
    signals = {}

    for i, date_str in enumerate(trading_days):
        if i == 0:
            continue
        td_date = date_map.get(date_str)
        if td_date is None:
            continue

        t_day = time.time()

        # -- 涨幅筛选（内存操作，极快）--
        candidates, today_closes = [], {}
        pos_date = close_all.index.get_loc(td_date)

        for code in close_all.columns:
            tc = float(close_all[code].iloc[pos_date])
            if pos_date > 0:
                pc = float(close_all[code].iloc[pos_date - 1])
            else:
                pc = tc
            gain = (tc - pc) / pc * 100 if pc > 0 else 0
            if GAIN_MIN <= gain <= GAIN_MAX:
                candidates.append(code)
                today_closes[code] = tc

        if not candidates:
            if (i + 1) % 10 == 0:
                log(f"  [{i}/{len(trading_days)}] {date_str} 无涨幅符合股票")
            continue

        # -- 综合筛选（从缓存读取基础信息），统计各层过滤量 --
        passed = []
        filter_stat = {'info_missing': 0, 'st': 0, 'mcap': 0, 'turnover': 0, 'vr': 0, 'limit_up': 0, 'except': 0, 'ok': 0}
        for code in candidates:
            info = all_stock_infos.get(code)
            if info is None:
                filter_stat['info_missing'] += 1; continue
            if info.get('IsSTGP') == '1':
                filter_stat['st'] += 1; continue
            close = today_closes[code]

            try:
                zgb = float(info.get('J_zgb', 0))
                if not (MARKET_CAP_MIN <= close * zgb / 10000 <= MARKET_CAP_MAX):
                    filter_stat['mcap'] += 1; continue
                fsh = float(info.get('ActiveCapital', 0))
                if fsh <= 0:
                    filter_stat['info_missing'] += 1; continue
                vol = float(vol_all[code].iloc[pos_date]) if code in vol_all.columns else 0
                if not (TURNOVER_MIN <= vol / (fsh * 100) * 100 <= TURNOVER_MAX):
                    filter_stat['turnover'] += 1; continue
                if code in vol_all.columns:
                    vs = vol_all[code].astype(float)
                    start_p = max(0, pos_date - 5)
                    avg5 = vs.iloc[start_p:pos_date].mean() if pos_date > 0 else vol
                else:
                    avg5 = vol
                if vol / avg5 <= VOLUME_RATIO_MIN:
                    filter_stat['vr'] += 1; continue
                cs = close_all[code].astype(float)
                hs = high_all[code].astype(float) if code in high_all.columns else cs
                if not check_limit_up_20d(cs, hs):
                    filter_stat['limit_up'] += 1; continue
            except (ValueError, TypeError, KeyError, IndexError):
                filter_stat['except'] += 1; continue

            filter_stat['ok'] += 1
            passed.append(code)

        if not passed:
            log(f"  [{i}/{len(trading_days)}] {date_str} "
                f"涨幅{len(candidates)}→市值{filter_stat['mcap']}换手{filter_stat['turnover']}"
                f"量比{filter_stat['vr']}涨停{filter_stat['limit_up']}"
                f"无信息{filter_stat['info_missing']}异常{filter_stat['except']}"
                f"OK{filter_stat['ok']} | sum={sum(filter_stat.values())}")
            continue

        # -- 分钟线 & 日内形态 --
        tq.refresh_kline(stock_list=passed[:10], period='1m')

        minute_data = {}
        for bi in range(0, len(passed), 20):
            batch = passed[bi:bi + 20]
            try:
                rm = get_minute_kline(tq, batch, date_str)
                for code in batch:
                    df = minute_kline_to_dataframe(rm, code)
                    if not df.empty:
                        minute_data[code] = df
            except:
                continue

        idx_min = {}
        for mkt in ['SH', 'SZ']:
            try:
                df = get_index_minute_kline(tq, INDEX_MAP[mkt], date_str)
                if not df.empty:
                    idx_min[mkt] = df
            except:
                pass

        day_sigs = []
        for code in passed:
            if code not in minute_data:
                continue
            mkt = 'SH' if '.SH' in code else 'SZ'
            p1, _ = check_intraday_pattern(minute_data[code],
                                            idx_min.get(mkt), "14:30")
            if not p1:
                continue
            p2, _ = check_intraday_pattern(minute_data[code],
                                            idx_min.get(mkt), "14:54")
            if not p2:
                continue
            bp = get_close_at_time(minute_data[code], "14:54")
            if bp is None:
                continue
            day_sigs.append({'tdx_code': code, 'buy_price': bp})

        if day_sigs:
            signals[date_str] = day_sigs[:MAX_POSITIONS]

        elapsed = time.time() - t_day
        total_sig = sum(len(v) for v in signals.values())
        log(f"  [{i}/{len(trading_days)}] {date_str} "
            f"涨幅{len(candidates)}→市值{filter_stat['mcap']}换手{filter_stat['turnover']}量比{filter_stat['vr']}涨停{filter_stat['limit_up']}异常{filter_stat['except']}OK{filter_stat['ok']}")
        # 首日详细debug
        if i == 1:
            for code in candidates[:5]:
                info = all_stock_infos.get(code)
                tc = today_closes.get(code, 0)
                if info:
                    zgb = float(info.get('J_zgb', 0))
                    fsh = float(info.get('ActiveCapital', 0))
                    vol_v = float(vol_all[code].iloc[pos_date]) if code in vol_all.columns else 0
                    to = vol_v / (fsh * 100) * 100 if fsh > 0 else 0
                    log(f"    {code}: 价{tc:.2f} 市值{tc*zgb/1e4:.0f}亿 换手{to:.1f}% 流通{fsh:.0f}万")
            # 检查涨停
            sample_ok = [c for c in candidates if (inf := all_stock_infos.get(c)) and float(inf.get('J_zgb', 0)) > 0][:3]
            for code in sample_ok:
                cs = close_all[code].astype(float)
                hs = high_all[code].astype(float) if code in high_all.columns else cs
                limit = check_limit_up_20d(cs, hs)
                log(f"    涨停检查 {code}: {limit}")

    total_sig = sum(len(v) for v in signals.values())
    log(f"  筛选完成: {total_sig} 个买入信号 ({len(signals)}个交易日) | 耗时{(time.time()-t_start)/60:.1f}分钟")

    if not signals:
        log("无交易信号，回测结束。建议放宽 config.py 筛选条件。")
        tq.close()
        return

    # ================================================================
    # 4. 模拟交易
    # ================================================================
    log(f"[4/5] 模拟交易...")
    cash = INIT_CASH
    positions = []
    trades = []

    for date_str in trading_days:
        # 卖出昨日持仓
        for pos in list(positions):
            # 获取次日分钟线
            try:
                rm = get_minute_kline(tq, [pos['tdx_code']], date_str)
                ndf = minute_kline_to_dataframe(rm, pos['tdx_code'])
            except:
                ndf = pd.DataFrame()

            if ndf.empty:
                sell_price = pos['buy_price']
                exit_type = 'no_data'
            else:
                sell_price, exit_type = simulate_exit(ndf, pos['buy_price'])

            ret = (sell_price - pos['buy_price']) / pos['buy_price'] * 100
            shares = pos['shares']
            cash += shares * sell_price * (1 - FEES)
            trades.append({
                'buy_date': pos['buy_date'], 'code': pos['tdx_code'],
                'buy_price': pos['buy_price'], 'sell_price': sell_price,
                'shares': shares, 'return_pct': ret, 'exit_type': exit_type
            })
            positions.remove(pos)

        # 买入今日信号
        if date_str in signals:
            for sig in signals[date_str]:
                shares = max(int(INIT_CASH * POSITION_SIZE / sig['buy_price'] / 100) * 100, 100)
                cost = shares * sig['buy_price'] * (1 + FEES)
                if cost <= cash:
                    cash -= cost
                    positions.append({
                        'tdx_code': sig['tdx_code'],
                        'buy_price': sig['buy_price'],
                        'buy_date': date_str,
                        'shares': shares
                    })

    # 清仓
    for pos in positions:
        sell_price = pos['buy_price']
        cash += pos['shares'] * sell_price * (1 - FEES)
        trades.append({
            'buy_date': pos['buy_date'], 'code': pos['tdx_code'],
            'buy_price': pos['buy_price'], 'sell_price': sell_price,
            'shares': pos['shares'], 'return_pct': 0.0, 'exit_type': 'force_close'
        })

    # ================================================================
    # 5. 统计
    # ================================================================
    log(f"[5/5] 统计报告")
    log("=" * 60)

    if not trades:
        log("无交易记录")
        tq.close()
        return

    returns = [t['return_pct'] for t in trades]
    wins = sum(1 for r in returns if r > 0)
    total_ret = (cash - INIT_CASH) / INIT_CASH * 100

    log(f"回测区间: {BACKTEST_START} ~ {BACKTEST_END}")
    log(f"交易日: {len(trading_days)}天")
    log(f"总交易: {len(trades)}笔")
    log(f"初始资金: {INIT_CASH:,.0f}")
    log(f"最终资金: {cash:,.0f}")
    log(f"总收益率: {total_ret:+.2f}%")
    log(f"胜率: {wins}/{len(trades)} = {wins/len(trades)*100:.1f}%")
    log(f"平均收益: {np.mean(returns):+.2f}%")
    log(f"最大盈利: {max(returns):+.2f}%")
    log(f"最大亏损: {min(returns):+.2f}%")

    et = defaultdict(list)
    for t in trades:
        et[t['exit_type']].append(t['return_pct'])
    log("卖出类型:")
    for k, v in et.items():
        log(f"  {k}: {len(v)}笔, 平均{np.mean(v):+.2f}%")

    monthly = defaultdict(list)
    for t in trades:
        monthly[t['buy_date'][:6]].append(t['return_pct'])
    log("月度:")
    for m in sorted(monthly):
        r = monthly[m]
        log(f"  {m[:4]}-{m[4:]}: {len(r)}笔, "
            f"胜率{sum(1 for x in r if x>0)/len(r)*100:.0f}%, "
            f"平均{np.mean(r):+.2f}%")

    eq = INIT_CASH
    peak = eq
    max_dd = 0
    for t in sorted(trades, key=lambda x: x['buy_date']):
        pnl = t['shares'] * (t['sell_price'] - t['buy_price'])
        eq += pnl
        peak = max(peak, eq)
        dd = (peak - eq) / peak * 100
        max_dd = max(max_dd, dd)
    log(f"最大回撤: {max_dd:.2f}%")
    log(f"总耗时: {(time.time()-t_start)/60:.1f}分钟")

    out = os.path.join(os.path.dirname(__file__), 'trades.csv')
    pd.DataFrame(trades).to_csv(out, index=False, encoding='utf-8-sig')
    log(f"交易明细已导出: {out}")

    tq.close()


def simulate_exit(minute_df, buy_price):
    """次日卖出模拟: 冲高>3%回落>1.5%卖, 否则开盘卖"""
    if minute_df.empty:
        return buy_price, 'no_data'

    open_price = float(minute_df['Open'].iloc[0])
    high_of_day = float(minute_df['High'].max())
    max_gain = (high_of_day - buy_price) / buy_price * 100

    if max_gain >= SURGE_PCT:
        # 冲高 → 找回落点
        high_idx = minute_df['High'].astype(float).idxmax()
        try:
            high_pos = minute_df.index.get_loc(high_idx)
        except KeyError:
            pos_list = list(minute_df.index)
            high_pos = pos_list.index(high_idx) if high_idx in pos_list else 0

        if high_pos < len(minute_df) - 1:
            post = minute_df.iloc[high_pos + 1:]
            for _, row in post.iterrows():
                drop = (high_of_day - float(row['Close'])) / high_of_day * 100
                if drop >= PULLBACK_PCT:
                    return float(row['Close']), 'surge_pullback'

        return float(minute_df['Close'].iloc[-1]), 'surge_hold'

    # 不冲高 → 开盘卖
    return open_price, 'open_sell'


if __name__ == '__main__':
    run()
