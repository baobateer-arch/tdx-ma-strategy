"""
scheduler.py - 定时调度器 (APScheduler)
每个交易日 15:30 自动执行每日量化流水线
v2.1: 增加心跳检测 (--heartbeat-check)
"""
import sys
import time
from pathlib import Path
from datetime import datetime, date
from loguru import logger

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import settings

# 默认股票池: 沪深300核心成分股 (可按需修改)
DEFAULT_STOCK_POOL = [
    "000001", "000002", "000858", "002415", "300750",
    "600000", "600036", "600276", "600519", "601318",
]

HEARTBEAT_DIR = Path("/tmp")


def _write_heartbeat(status: str):
    """写入流水线心跳文件"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fname = f"quant_pipeline_{status}.txt"
    fpath = HEARTBEAT_DIR / fname
    try:
        fpath.write_text(f"{ts}\n", encoding="utf-8")
        logger.debug(f"心跳: {fname} @ {ts}")
    except Exception:
        pass


def run_scheduled_pipeline():
    """被调度器调用的包装函数, 含额外异常保护"""
    from main import run_daily_pipeline

    logger.info(f"定时触发: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    try:
        success = run_daily_pipeline(DEFAULT_STOCK_POOL)
        status = "成功" if success else "失败(详情见日志)"
        _write_heartbeat("completed" if success else "failed")
    except Exception as e:
        status = f"异常: {e}"
        logger.error(f"调度执行异常: {e}")
        _write_heartbeat("failed")

    logger.info(f"定时任务结束 [{status}]")


def start_scheduler(
    stock_pool: list = None,
    hour: int = 15,
    minute: int = 30,
) -> None:
    """
    启动后台定时调度器

    参数:
        stock_pool: 股票池, 默认用 DEFAULT_STOCK_POOL
        hour:       触发小时 (默认15=下午3点)
        minute:     触发分钟 (默认30分)

    用法:
        from scheduler import start_scheduler
        start_scheduler()  # 阻塞运行
    """
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger

    pool = stock_pool or DEFAULT_STOCK_POOL
    logger.info(f"调度器初始化: 每交易日 {hour:02d}:{minute:02d}, {len(pool)} 只股票")

    scheduler = BlockingScheduler()

    # 收盘后30分钟执行 (15:30)
    # APScheduler cron: 分 时 日 月 星期
    scheduler.add_job(
        run_scheduled_pipeline,
        trigger=CronTrigger(
            hour=hour,
            minute=minute,
            day_of_week="mon-fri",  # 仅工作日
        ),
        id="daily_pipeline",
        name="每日量化流水线",
        replace_existing=True,
        max_instances=1,            # 防止任务堆积
    )

    logger.success(
        f"调度器已启动: 每工作日 {hour:02d}:{minute:02d} 自动运行"
    )
    logger.info("按 Ctrl+C 停止")

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("收到停止信号, 调度器关闭")
        scheduler.shutdown()


def run_once_now(stock_pool: list = None):
    """立即可执行一次流水线 (测试用, 不阻塞)"""
    from main import run_daily_pipeline
    pool = stock_pool or DEFAULT_STOCK_POOL
    logger.info(f"手动执行: {datetime.now()}")
    _write_heartbeat("started")
    result = run_daily_pipeline(pool)
    _write_heartbeat("completed" if result else "failed")
    return result


def check_heartbeat():
    """
    心跳检查: 判断今天流水线是否已完成
    - 如果 completed.txt 不存在且 failed.txt 也不存在 → 发提醒
    - 调用方式: python scheduler.py --heartbeat-check
    """
    from notifier import send_email

    today_str = datetime.now().strftime("%Y%m%d")
    completed = HEARTBEAT_DIR / "quant_pipeline_completed.txt"
    failed = HEARTBEAT_DIR / "quant_pipeline_failed.txt"
    timeout = HEARTBEAT_DIR / "quant_pipeline_timeout.txt"
    started = HEARTBEAT_DIR / "quant_pipeline_started.txt"

    # 读取文件时间戳
    def _read_ts(fpath):
        if not fpath.exists():
            return None
        try:
            return fpath.read_text(encoding="utf-8").strip()
        except Exception:
            return None

    completed_ts = _read_ts(completed)
    failed_ts = _read_ts(failed)
    timeout_ts = _read_ts(timeout)
    started_ts = _read_ts(started)

    logger.info(f"心跳检查 {today_str}:")
    logger.info(f"  completed: {completed_ts or '无'}")
    logger.info(f"  failed:    {failed_ts or '无'}")
    logger.info(f"  timeout:   {timeout_ts or '无'}")
    logger.info(f"  started:   {started_ts or '无'}")

    # 今天已完成 → 正常
    if completed_ts and today_str in completed_ts.replace("-", ""):
        logger.success("今日流水线已完成, 心跳正常")
        return True

    # 今天的失败/超时已经发过告警 → 不重复发
    if failed_ts and today_str in failed_ts.replace("-", ""):
        logger.info("今日流水线已失败(之前已告警), 跳过")
        return True
    if timeout_ts and today_str in timeout_ts.replace("-", ""):
        logger.info("今日流水线已超时(之前已告警), 跳过")
        return True

    # 未完成 → 发提醒
    alert_msg = (
        f"[流水线未完成提醒 {today_str}]\n\n"
        f"截至 {datetime.now().strftime('%H:%M')}, 今日流水线尚未正常完成。\n\n"
        f"最后心跳记录:\n"
        f"  开始时间: {started_ts or '无记录'}\n"
        f"  完成状态: 未完成\n\n"
        f"可能原因:\n"
        f"  1. 调度器未启动或已崩溃\n"
        f"  2. 流水线仍在执行中但已超时\n"
        f"  3. 服务器异常关机\n\n"
        f"请登录服务器检查: ssh root@121.40.140.153"
    )
    logger.warning(f"今日流水线未完成, 发送提醒邮件")
    try:
        send_email(
            f"🔔 流水线未完成提醒 {today_str}",
            alert_msg,
        )
    except Exception as e:
        logger.error(f"发送提醒邮件失败: {e}")
        return False

    return True


# ============================================================
# 命令行入口
# ============================================================
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="量化交易调度器")
    parser.add_argument(
        "--now", action="store_true",
        help="立即执行一次流水线 (不启动调度器)"
    )
    parser.add_argument(
        "--stock", type=str, nargs="+",
        help="指定股票池 (空格分隔)"
    )
    parser.add_argument(
        "--heartbeat-check", action="store_true",
        help="检查今日流水线心跳状态, 未完成则发邮件提醒"
    )
    args = parser.parse_args()

    pool = args.stock if args.stock else DEFAULT_STOCK_POOL

    if args.heartbeat_check:
        # 心跳检查模式
        ok = check_heartbeat()
        sys.exit(0 if ok else 1)
    elif args.now:
        # 立即执行
        success = run_once_now(pool)
        sys.exit(0 if success else 1)
    else:
        # 启动调度器 (阻塞)
        start_scheduler(pool)
