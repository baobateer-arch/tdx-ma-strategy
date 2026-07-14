"""
trading_engine.py - PaperAccount 高仿真模拟交易引擎 v2.0
严格A股规则:
  - T+1: 当日买入次日才能卖出 (按批次FIFO)
  - 100股整数倍 (1手)
  - 万2.5佣金, 最低5元
  - 千0.5印花税 (仅卖出)
  - 涨跌停价格校验: 主板±10%, 创业板/科创板±20%, 北交所±30%
"""
import json
import sys
from pathlib import Path
from datetime import datetime, date, timedelta
from typing import Dict, List, Optional, Tuple
from loguru import logger

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import settings


def _get_price_limit_pct(symbol: str) -> float:
    """
    返回涨跌停幅度

    规则:
      - 上证/深证主板 (000~004, 600~605): ±10%
      - 创业板 (300~301): ±20%
      - 科创板 (688~689): ±20%
      - 北交所 (8xx, 4xx, 920): ±30%
      - ST/*ST 暂不区分, 统一按 ±5% (简化: 按主板处理)
    """
    code = symbol.replace('.SH', '').replace('.SZ', '').replace('.BJ', '')
    try:
        num = int(code)
    except ValueError:
        return 0.10  # 默认主板

    if 300000 <= num <= 301999:
        return 0.20  # 创业板
    if 688000 <= num <= 689999:
        return 0.20  # 科创板
    if (800000 <= num <= 899999) or (400000 <= num <= 499999) or (920000 <= num <= 929999):
        return 0.30  # 北交所
    return 0.10  # 主板


class PaperAccount:
    """
    模拟账户 v2.0 - 严格模拟A股实盘交易规则

    持仓结构 (按批次追踪):
      positions = {
          "000001": {
              "lots": [
                  {"volume": 1000, "cost": 10.50, "buy_date": "2026-07-01"},
                  {"volume":  500, "cost": 10.80, "buy_date": "2026-07-02"},
              ]
          }
      }
    """

    def __init__(self):
        self.cash: float = settings.INITIAL_CAPITAL
        self.positions: Dict[str, Dict] = {}  # {symbol: {lots: [...]}}
        self.orders: List[Dict] = []
        self.total_commission: float = 0.0
        self.total_stamp_tax: float = 0.0
        self._state_file = settings.DATA_DIR / "paper_account.json"

    # ============================================================
    # 持仓查询
    # ============================================================
    def get_position(self, symbol: str) -> int:
        """获取某股票当前总持仓股数 (所有批次)"""
        pos = self.positions.get(symbol, {})
        lots = pos.get("lots", [])
        return sum(lt["volume"] for lt in lots)

    def get_available(self, symbol: str, today: str = None) -> int:
        """
        获取可卖出的股数 (T+1: 买入日期 < 今天)

        参数:
            symbol: 股票代码
            today:  日期字符串 YYYY-MM-DD, 默认今天

        返回:
            可卖出股数
        """
        if today is None:
            today = datetime.now().strftime("%Y-%m-%d")
        today_dt = datetime.strptime(today, "%Y-%m-%d").date()

        pos = self.positions.get(symbol, {})
        lots = pos.get("lots", [])
        available = 0
        for lt in lots:
            buy_dt = datetime.strptime(lt["buy_date"], "%Y-%m-%d").date()
            if buy_dt < today_dt:
                available += lt["volume"]
        return available

    def get_total_equity(self, prices: Dict[str, float] = None) -> float:
        """计算总资产 (现金 + 持仓市值)"""
        equity = self.cash
        if prices:
            for symbol in self.positions:
                if symbol in prices:
                    equity += self.get_position(symbol) * prices[symbol]
        return equity

    def get_avg_cost(self, symbol: str) -> float:
        """获取持仓加权平均成本"""
        pos = self.positions.get(symbol, {})
        lots = pos.get("lots", [])
        total_vol = sum(lt["volume"] for lt in lots)
        if total_vol == 0:
            return 0.0
        total_cost = sum(lt["volume"] * lt["cost"] for lt in lots)
        return total_cost / total_vol

    def get_total_volume(self) -> int:
        """获取持仓总股数"""
        return sum(self.get_position(s) for s in self.positions)

    # ============================================================
    # 交易费用
    # ============================================================
    def _calc_commission(self, amount: float, is_sell: bool = False) -> Tuple[float, float]:
        """
        计算交易费用
        - 佣金: 万2.5, 最低5元
        - 印花税: 千0.5, 仅卖出
        返回: (commission, stamp_tax)
        """
        commission = max(amount * settings.COMMISSION_RATE, settings.MIN_COMMISSION)
        stamp_tax = amount * settings.STAMP_TAX_RATE if is_sell else 0.0
        return commission, stamp_tax

    def _round_lot(self, volume: int) -> int:
        """向下取整到100股 (1手)"""
        return max(0, (volume // 100) * 100)

    # ============================================================
    # 涨跌停校验
    # ============================================================
    def _check_price_limit(
        self,
        symbol: str,
        price: float,
        prev_close: float = None,
    ) -> Tuple[bool, str]:
        """
        检查价格是否在涨跌停范围内

        参数:
            symbol:     股票代码
            price:      委托价格
            prev_close: 前收盘价 (None 则跳过检查)

        返回:
            (是否合规, 原因说明)
        """
        if prev_close is None or prev_close <= 0:
            return True, "无前收盘价, 跳过检查"

        limit_pct = _get_price_limit_pct(symbol)
        upper = prev_close * (1 + limit_pct)
        lower = prev_close * (1 - limit_pct)

        # 涨停价四舍五入到分
        upper = round(upper, 2)
        lower = round(lower, 2)

        if price > upper:
            return False, f"超过涨停价 {upper:.2f} (前收{prev_close:.2f}, ±{limit_pct:.0%})"
        if price < lower:
            return False, f"低于跌停价 {lower:.2f} (前收{prev_close:.2f}, ±{limit_pct:.0%})"
        return True, "OK"

    # ============================================================
    # 提交订单 (核心)
    # ============================================================
    def submit_order(
        self,
        symbol: str,
        direction: str,
        volume: int,
        price: float,
        today: str = None,
        prev_close: float = None,
    ) -> Optional[Dict]:
        """
        提交订单并立即成交

        参数:
            symbol:     股票代码
            direction:  'BUY' 或 'SELL'
            volume:     委托股数 (自动取整到100股)
            price:      成交价格
            today:      交易日期 YYYY-MM-DD, 默认今天 (用于T+1判断)
            prev_close: 前收盘价 (用于涨跌停校验)

        返回:
            dict: 订单详情, 失败返回 None
        """
        if today is None:
            today = datetime.now().strftime("%Y-%m-%d")
        today_dt = datetime.strptime(today, "%Y-%m-%d").date()

        # ---- 基本校验 ----
        direction = direction.upper()
        if direction not in ("BUY", "SELL"):
            logger.error(f"无效方向: {direction}")
            return None

        volume = self._round_lot(volume)
        if volume <= 0:
            logger.warning(f"{symbol} {direction} 股数不足1手, 取消")
            return None

        # ---- 涨跌停校验 ----
        price_ok, price_reason = self._check_price_limit(symbol, price, prev_close)
        if not price_ok:
            logger.warning(f"{symbol} {direction} {price_reason}, 取消")
            return None

        amount = volume * price
        commission, stamp_tax = self._calc_commission(amount, direction == "SELL")
        total_cost = amount + commission + stamp_tax
        total_income = amount - commission - stamp_tax

        # ============================================================
        # 买入
        # ============================================================
        if direction == "BUY":
            if total_cost > self.cash:
                logger.warning(
                    f"{symbol} 买入失败: 资金不足 "
                    f"(需要{total_cost:.0f}, 可用{self.cash:.0f})"
                )
                # 按可用资金自动调整
                # 安全系数 0.995: 留一点余地避免费用导致超支
                max_vol = self._round_lot(int(self.cash * 0.995 / price))
                if max_vol < 100:
                    return None
                volume = max_vol
                amount = volume * price
                commission, stamp_tax = self._calc_commission(amount, False)
                total_cost = amount + commission

            self.cash -= total_cost

            # 添加新批次
            if symbol not in self.positions:
                self.positions[symbol] = {"lots": []}
            self.positions[symbol]["lots"].append({
                "volume": volume,
                "cost": price,
                "buy_date": today,
            })

        # ============================================================
        # 卖出 (T+1 限制 + FIFO)
        # ============================================================
        else:
            # ---- T+1 检查: 只能卖买入日期 < 今天的批次 ----
            pos = self.positions.get(symbol, {})
            lots = pos.get("lots", [])
            if not lots:
                logger.warning(f"{symbol} 卖出失败: 无持仓")
                return None

            # 筛选可卖批次 (T+1: buy_date < today)
            sellable_lots = []
            locked_volume = 0
            for lt in lots:
                buy_dt = datetime.strptime(lt["buy_date"], "%Y-%m-%d").date()
                if buy_dt < today_dt:
                    sellable_lots.append(lt)
                else:
                    locked_volume += lt["volume"]

            available = sum(lt["volume"] for lt in sellable_lots)
            if available <= 0:
                logger.warning(
                    f"{symbol} 卖出失败: T+1限制, "
                    f"持仓{self.get_position(symbol)}股全部锁定 "
                    f"(最早买入日期: {lots[0]['buy_date']}, 今天: {today})"
                )
                return None

            if volume > available:
                logger.warning(
                    f"{symbol} 可卖{available}股(T+1限制), "
                    f"委托{volume}股, 自动调整为{available}股"
                )
                volume = available
                amount = volume * price
                commission, stamp_tax = self._calc_commission(amount, True)
                total_income = amount - commission - stamp_tax

            self.cash += total_income

            # ---- FIFO 卖出: 从最早的批次开始扣 ----
            remaining = volume
            new_lots = []
            for lt in sellable_lots:
                if remaining <= 0:
                    new_lots.append(lt)
                elif lt["volume"] <= remaining:
                    remaining -= lt["volume"]
                    # 整批卖完, 不保留
                else:
                    # 部分卖出
                    lt["volume"] -= remaining
                    remaining = 0
                    new_lots.append(lt)

            # 保留未卖出的可卖批次 + 所有锁定的批次
            # 锁定批次保持原样
            locked = [lt for lt in lots if lt not in sellable_lots]
            new_lots = new_lots + locked

            if new_lots:
                self.positions[symbol]["lots"] = new_lots
            else:
                del self.positions[symbol]

        # ---- 记录订单 ----
        self.total_commission += commission
        self.total_stamp_tax += stamp_tax

        order = {
            "symbol": symbol,
            "direction": direction,
            "volume": volume,
            "price": price,
            "amount": amount,
            "commission": round(commission, 2),
            "stamp_tax": round(stamp_tax, 2),
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        self.orders.append(order)

        extra = ""
        if direction == "SELL":
            remaining = self.get_position(symbol)
            extra = f" 剩余持仓={remaining}股"

        logger.success(
            f"[{direction}] {symbol} {volume}股 @ {price:.2f} "
            f"金额={amount:.0f} 佣金={commission:.1f} 税费={stamp_tax:.1f} "
            f"剩余现金={self.cash:.0f}{extra}"
        )

        self.save_state()
        return order

    # ============================================================
    # 持久化
    # ============================================================
    def save_state(self) -> bool:
        """保存账户状态到 JSON 文件"""
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            state = {
                "cash": self.cash,
                "positions": self.positions,
                "total_commission": self.total_commission,
                "total_stamp_tax": self.total_stamp_tax,
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "recent_orders": self.orders[-100:],
            }
            with open(self._state_file, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            logger.debug(f"账户状态已保存: {self._state_file}")
            return True
        except Exception as e:
            logger.error(f"保存账户状态失败: {e}")
            return False

    def load_state(self) -> bool:
        """从 JSON 文件恢复账户状态 (含v1→v2格式迁移)"""
        if not self._state_file.exists():
            logger.info("未找到账户状态文件, 使用初始资金")
            return False
        try:
            with open(self._state_file, "r", encoding="utf-8") as f:
                state = json.load(f)

            self.cash = state["cash"]
            self.total_commission = state.get("total_commission", 0)
            self.total_stamp_tax = state.get("total_stamp_tax", 0)

            # ---- v1→v2 格式迁移: 旧格式 {volume, avg_cost, buy_date} → {lots: [...]} ----
            raw_positions = state.get("positions", {})
            migrated = {}
            for sym, pos in raw_positions.items():
                if "lots" in pos:
                    # v2 格式, 直接使用
                    migrated[sym] = pos
                elif "volume" in pos:
                    # v1 格式, 迁移为单批次
                    migrated[sym] = {
                        "lots": [{
                            "volume": pos["volume"],
                            "cost": pos.get("avg_cost", 0.0),
                            "buy_date": pos.get("buy_date", state.get("updated_at", "2026-01-01")[:10]),
                        }]
                    }
                    logger.info(f"{sym}: v1→v2 格式迁移 ({pos['volume']}股)")
            self.positions = migrated

            logger.success(
                f"账户状态已恢复: 现金={self.cash:.0f}, "
                f"持仓={len(self.positions)}只, "
                f"更新时间={state.get('updated_at', '未知')}"
            )
            return True
        except Exception as e:
            logger.error(f"恢复账户状态失败: {e}")
            return False

    # ============================================================
    # 账户摘要
    # ============================================================
    def summary(self, prices: Dict[str, float] = None) -> str:
        """生成账户摘要"""
        lines = [
            f"现金: {self.cash:,.0f} 元",
            f"持仓: {len(self.positions)} 只",
        ]
        total_market = 0.0
        for sym in sorted(self.positions.keys()):
            vol = self.get_position(sym)
            available = self.get_available(sym)
            locked = vol - available
            cost = self.get_avg_cost(sym)
            price_str = f" @ {prices[sym]:.2f}" if prices and sym in prices else ""
            pnl_str = ""
            if prices and sym in prices:
                market_val = vol * prices[sym]
                total_market += market_val
                pnl = (prices[sym] - cost) / cost * 100 if cost > 0 else 0
                pnl_str = f" 盈亏={pnl:+.1f}%"
            lock_str = f" (锁定{locked}股)" if locked > 0 else ""
            lines.append(
                f"  {sym}: {vol}股 成本={cost:.2f}{price_str}{pnl_str}{lock_str}"
            )
        if prices:
            total = self.cash + total_market
            total_pnl = (total - settings.INITIAL_CAPITAL) / settings.INITIAL_CAPITAL * 100
            lines.append(f"总资产: {total:,.0f} 元 (总盈亏={total_pnl:+.2f}%)")
        return "\n".join(lines)


# ============================================================
# 命令行测试
# ============================================================
if __name__ == "__main__":
    account = PaperAccount()
    account.load_state()
    print("=== 账户摘要 ===\n")
    print(account.summary())
    print()

    # T+1 测试
    today = datetime.now().strftime("%Y-%m-%d")
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

    print(f"--- 测试 T+1 (今天={today}) ---")

    # 1. 模拟昨天买入
    account.submit_order("000001", "BUY", 1000, 10.00, today=yesterday)
    print(f"  昨天买入后, 今天可卖: {account.get_available('000001', today)}股 (应该=1000)")

    # 2. 模拟今天买入 (T+1锁定)
    account.submit_order("000001", "BUY", 500, 10.50, today=today)
    print(f"  今天再买500后, 今天可卖: {account.get_available('000001', today)}股 (应该=1000, 今天的500锁定)")

    # 3. 尝试卖出超过可用的
    account.submit_order("000001", "SELL", 2000, 11.00, today=today)
    print(f"  尝试卖2000, 最终卖出1000 (今天买的500被T+1锁定)")

    # 4. 涨跌停测试
    print(f"\n--- 涨跌停测试 ---")
    account.submit_order("000001", "BUY", 1000, 12.00, prev_close=10.00)  # +20% > +10%涨停
    account.submit_order("300750", "BUY", 1000, 500.00, prev_close=400.00)  # +25% > +20%涨停
