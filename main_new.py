"""
main.py - 每日量化交易主流程编排 (系统总指挥)
严格按序串联: 守护 → 数据 → AI → 优化 → 执行 → 报告 → 通知
v2.1: 增加20分钟超时保护 + 数据失败率告警
"""
import sys
import time
import signal
import traceback
from pathlib import Path
from datetime import datetime
from typing import List, Dict
import pandas as pd
import numpy as np
from stock_screener import screen_top_stocks
from loguru import logger

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import settings

# ============================================================
# 超时保护 (20分钟)
# ============================================================
_PIPELINE_TIMEOUT = 1200  # 20分钟 = 1200秒


class PipelineTimeoutError(Exception):
    """流水线执行超时"""
    pass


def _timeout_handler(signum, frame):
    raise PipelineTimeoutError(
        f"流水线执行超过 {_PIPELINE_TIMEOUT // 60} 分钟, 触发超时保护"
    )


# 延迟导入: 各模块在需要时才加载, 避免单个模块故障影响整个导入链
def _import_all_modules():
    """统一导入所有子模块"""
    from data_fetcher import fetch_and_save
    from ai_engine import train_model
    from portfolio_optimizer import optimize_portfolio
    from trading_engine import PaperAccount
    from disk_guard import check_disk_space, cleanup_old_logs
    from notifier import notify, send_email
    return {
        "fetch_and_save": fetch_and_save,
        "train_model": train_model,
        "optimize_portfolio": optimize_portfolio,
        "PaperAccount": PaperAccount,
        "check_disk_space": check_disk_space,
        "cleanup_old_logs": cleanup_old_logs,
        "notify": notify,
        "send_email": send_email,
    }


def _today_str() -> str:
    """返回今日日期字符串 YYYYMMDD"""
    return datetime.now().strftime("%Y%m%d")


def _generate_report(
    date: str,
    predictions: Dict[str, float],
    target_weights: Dict[str, float],
    orders: List[Dict],
    account,
) -> str:
    """生成今日交易日报 (纯文本)"""
    lines = [
        f"========== 量化交易日报 {date} ==========",
        "",
        f"资金状况:",
        f"  现金: {account.cash:,.0f} 元",
        f"  持仓: {len(account.positions)} 只",
    ]

    # 预测概览
    if predictions:
        lines.append(f"\nAI 预测概览 (涨概率):")
        items = sorted(predictions.items(), key=lambda x: -x[1])
        for sym, prob in items[:10]:
            bar = "█" * int(prob * 20)
            lines.append(f"  {sym}: {prob:.1%} {bar}")

    # 目标权重
    if target_weights:
        lines.append(f"\n组合目标权重:")
        items = sorted(target_weights.items(), key=lambda x: -x[1])
        for sym, w in items[:10]:
            if w > 0.001:
                lines.append(f"  {sym}: {w:.2%}")

    # 今日交易
    if orders:
        lines.append(f"\n今日交易 ({len(orders)} 笔):")
        for o in orders:
            lines.append(
                f"  [{o['direction']}] {o['symbol']} {o['volume']}股 "
                f"@ {o['price']:.2f} 金额={o['amount']:.0f}"
            )
    else:
        lines.append(f"\n今日无交易")

    lines.append(f"\n累计费用: 佣金={account.total_commission:.0f} 印花税={account.total_stamp_tax:.0f}")
    lines.append(f"\n========== 报告结束 ==========")
    return "\n".join(lines)


def run_daily_pipeline(stock_pool: List[str]) -> bool:
    """
    每日主流程: 严格执行完整的量化交易流水线

    参数:
        stock_pool: 股票池, 如 ['000001', '600519', '000858']

    返回:
        bool: 是否全部执行成功
    """
    start_time = time.time()
    date_str = _today_str()
    logger.info(f"========== 每日流水线启动 {date_str} ==========")
    logger.info(f"股票池: {len(stock_pool)} 只 | {stock_pool[:5]}...")

    # ---- 启动超时保护 ----
    signal.signal(signal.SIGALRM, _timeout_handler)
    signal.alarm(_PIPELINE_TIMEOUT)
    logger.debug(f"超时保护已启用: {_PIPELINE_TIMEOUT // 60} 分钟")

    # 加载所有模块
    try:
        mods = _import_all_modules()
    except Exception as e:
        logger.error(f"模块加载失败: {e}")
        signal.alarm(0)
        return False

    # 写入心跳: 开始
    _write_heartbeat("started")

    orders_today = []
    predictions = {}
    target_weights = {}

    try:
        # ---- 0. 全市场自动选股 ----
        logger.info("Step 0: 全市场智能选股")
        stock_pool = screen_top_stocks(n_top=30, n_days=120)
        logger.info(f"今日股票池: {len(stock_pool)} 只 | {stock_pool[:10]}...")

        # ---- a. 磁盘守护 ----
        logger.info("Step a: 磁盘守护检查")
        mods["check_disk_space"]("/", threshold=85.0)
        mods["cleanup_old_logs"](str(settings.LOG_DIR), keep_days=7)

        # ---- b. 数据更新 (含失败率监控) ----
        logger.info("Step b: 更新行情数据")
        start = "20240101"
        end = date_str
        fetch_success = 0
        fetch_fail = 0
        for i, sym in enumerate(stock_pool):
            try:
                path = mods["fetch_and_save"](sym, start, end)
                if path:
                    fetch_success += 1
                    logger.debug(f"  [{i+1}/{len(stock_pool)}] {sym} OK")
            except Exception as e:
                fetch_fail += 1
                logger.warning(f"  {sym} 数据更新失败: {e}")
            time.sleep(0.5)  # akshare 反爬间隔

        total_fetch = fetch_success + fetch_fail
        if total_fetch > 0:
            fail_rate = fetch_fail / total_fetch
            logger.info(f"数据更新: 成功 {fetch_success}, 失败 {fetch_fail}, 失败率 {fail_rate:.1%}")
            if fail_rate > 0.3:
                alert_msg = (
                    f"[数据源异常告警 {date_str}]\n\n"
                    f"数据更新失败率过高: {fetch_success}/{total_fetch} 成功, "
                    f"{fetch_fail} 失败 ({fail_rate:.1%})\n"
                    f"流水线将继续使用本地缓存数据运行, 但请注意数据可能不是最新。"
                )
                logger.warning(alert_msg)
                try:
                    mods["send_email"](
                        f"⚠️ 数据源异常告警 {date_str}",
                        alert_msg,
                    )
                    mods["notify"]("⚠️ 数据源异常告警", alert_msg)
                except Exception as e:
                    logger.error(f"发送告警邮件失败: {e}")

        # ---- c. AI 预测 ----
        logger.info("Step c: AI 预测")
        for sym in stock_pool:
            try:
                csv_path = settings.DATA_DIR / f"{sym}.csv"
                if not csv_path.exists():
                    logger.warning(f"  {sym} 无数据, 跳过")
                    continue

                # 用最新模型预测明日的涨跌概率
                from ai_engine import generate_features
                df = pd.read_csv(csv_path)
                df = generate_features(df)

                # 加载已训练的模型
                model_path = settings.MODEL_DIR / f"{sym}_model.txt"
                if not model_path.exists():
                    # 模型不存在则训练
                    from ai_engine import train_model
                    train_model(sym)

                import lightgbm as lgb
                model = lgb.Booster(model_file=str(model_path))

                # 取最后一行特征做预测
                exclude = {"date", "label"}
                feats = [c for c in df.columns if c not in exclude]
                last_row = df[feats].iloc[-1:].values
                prob_up = model.predict(last_row)[0]
                predictions[sym] = float(prob_up)
                logger.debug(f"  {sym}: 涨概率={prob_up:.1%}")

            except Exception as e:
                logger.warning(f"  {sym} AI预测失败: {e}")

        # ---- d. 组合优化 ----
        logger.info("Step d: 组合优化")
        if len(predictions) >= 3:
            # 用预测概率作为预期收益 (概率越高 = 预期收益越高)
            rets = pd.Series(predictions, name="expected_return")
            rets = rets * 0.01  # 缩放: 概率→日收益率

            # 简单协方差: 用单位矩阵 (后续可替换为历史协方差)
            cov = pd.DataFrame(np.eye(len(rets)) * 0.0004, index=rets.index, columns=rets.index)

            target_weights = mods["optimize_portfolio"](rets, cov, max_weight=0.10)
        else:
            logger.warning("预测数量不足, 跳过组合优化")

        # ---- e. 执行交易 ----
        logger.info("Step e: 执行交易")
        account = mods["PaperAccount"]()
        account.load_state()

        # 获取当前持仓的近似市价 (用最新收盘价)
        prices = {}
        for sym in target_weights:
            csv_path = settings.DATA_DIR / f"{sym}.csv"
            if csv_path.exists():
                df = pd.read_csv(csv_path)
                prices[sym] = float(df["close"].iloc[-1])

        total_equity = account.get_total_equity(prices)
        logger.info(f"总资产: {total_equity:,.0f}, 现金: {account.cash:,.0f}")

        for sym, target_w in target_weights.items():
            if target_w < 0.001:
                continue  # 权重太小, 跳过

            price = prices.get(sym, 10.0)
            target_value = total_equity * target_w
            current_vol = account.get_position(sym)
            current_value = current_vol * price
            diff_value = target_value - current_value

            if abs(diff_value) < 2000:
                continue  # 差额太小, 不交易 (减少无效换手)

            if diff_value > 0:
                # 买入
                vol = int(diff_value / price)
                order = account.submit_order(sym, "BUY", vol, price)
            else:
                # 卖出
                vol = int(abs(diff_value) / price)
                order = account.submit_order(sym, "SELL", vol, price)

            if order:
                orders_today.append(order)

        # ---- f. 生成报告并发送 ----
        logger.info("Step f: 生成交易日报")
        report = _generate_report(date_str, predictions, target_weights, orders_today, account)
        logger.info(report)

        mods["send_email"](
            f"量化交易日报 {date_str}",
            report,
        )
        # 微信+飞书简短通知
        try:
            elapsed = time.time() - start_time
            short_msg = f"流水线完成 | 耗时{elapsed:.0f}s | 持仓{len(target_weights)}只 | 交易{len(orders_today)}笔"
            mods["notify"](f"量化交易日报 {date_str}", short_msg)
        except Exception:
            pass

        # ---- 正常完成 ----
        _write_heartbeat("completed")
        signal.alarm(0)  # 取消超时闹钟
        elapsed = time.time() - start_time
        logger.success(f"========== 流水线完成 耗时 {elapsed:.1f}s ==========")
        return True

    except PipelineTimeoutError as timeout_err:
        # ---- 超时告警 ----
        elapsed = time.time() - start_time
        timeout_msg = (
            f"[流水线超时警报 {date_str}]\n\n"
            f"执行超过 {_PIPELINE_TIMEOUT // 60} 分钟, 被强制终止。\n"
            f"已用时间: {elapsed:.0f} 秒 ({elapsed / 60:.1f} 分钟)\n"
            f"当前阶段: 可能在 Step b/c/d/e 卡死\n\n"
            f"错误详情: {timeout_err}"
        )
        logger.error(timeout_msg)
        _write_heartbeat("timeout")
        try:
            mods["send_email"](
                f"⏰ 流水线超时警报 {date_str}",
                timeout_msg[:2000],
            )
            mods["notify"]("⏰ 流水线超时", timeout_msg[:500])
        except Exception:
            pass
        return False

    except Exception as e:
        # ---- 全局崩溃告警 ----
        crash_msg = f"流水线崩溃!\n错误: {e}\n\n{traceback.format_exc()}"
        logger.error(crash_msg)
        _write_heartbeat("failed")
        try:
            mods["send_email"](
                f"💥 系统崩溃警报 {date_str}",
                crash_msg[:2000],  # 邮件正文限制长度
            )
            mods["notify"]("💥 系统崩溃", crash_msg[:500])
        except Exception:
            pass  # 连通知都失败了, 无计可施
        return False


# ============================================================
# 心跳文件
# ============================================================

HEARTBEAT_DIR = Path("/tmp")

def _write_heartbeat(status: str):
    """写入流水线心跳文件 (started/completed/failed/timeout)"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fname = f"quant_pipeline_{status}.txt"
    fpath = HEARTBEAT_DIR / fname
    try:
        fpath.write_text(f"{ts}\n", encoding="utf-8")
        logger.debug(f"心跳: {fname} @ {ts}")
    except Exception:
        pass


# ============================================================
# 命令行入口
# ============================================================
if __name__ == "__main__":
    stock_pool = [
        "000001",  # 平安银行
        "600519",  # 贵州茅台
        "000858",  # 五粮液
    ]
    success = run_daily_pipeline(stock_pool)
    sys.exit(0 if success else 1)
