"""
回测启动器

每次运行使用独立文件名，避免 TDX "已有同名策略运行" 的残留连接问题。
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from vnpy_backtest import VnpyBacktestRunner

if __name__ == '__main__':
    runner = VnpyBacktestRunner()
    try:
        runner.initialize()
        runner.run_screening()

        if not runner.signals:
            print("\n[结果] 无交易信号")
            print("建议: 放宽 config.py 筛选条件 或 增大 STOCK_UNIVERSE")
        else:
            runner.collect_bars()
            runner.run_vnpy_backtest()
    finally:
        runner.close()
