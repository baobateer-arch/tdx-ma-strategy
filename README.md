# TDX A股日内选股策略

基于通达信本地数据的 A 股日内选股回测系统，使用分钟线数据进行精准的日内形态分析。

## 策略概述

```
14:30 扫描主板股 → 多条件筛选 → 14:54 买入 → 次日卖出
```

### 选股条件

| 条件 | 参数 |
|------|------|
| 当日涨幅 | 3% - 5% |
| 市值 | 50亿 - 200亿 |
| 换手率 | 5% - 10% |
| 量比 | > 1.0 |
| 20日涨停 | 有 |
| 日内形态 | VWAP支撑 + 新高回踩 |

### 卖出规则

- **冲高回落**: 涨幅 > 3% 后回落 > 1.5% 时卖出
- **默认卖出**: 开盘价卖出

## 项目结构

```
tdx-ma-strategy/
├── main.py                 # 回测主入口
├── config.py               # 策略参数配置
├── data_fetcher.py         # TDX数据获取
├── intraday_analyzer.py    # 日内形态分析
├── backtest_engine.py      # 回测引擎
├── screener.py             # 选股筛选器
├── live_strategy.py        # 实盘策略
├── daily_approx/           # 分钟线vs日线精度评估
└── saved/                  # 策略存档
```

## 核心模块

### 1. 数据获取 (data_fetcher.py)

- 通过 tqcenter 接口连接本地通达信客户端
- 获取日线/分钟线 K 线数据
- 批量获取股票基础信息
- 交易日历查询

### 2. 日内形态分析 (intraday_analyzer.py)

```python
# 检查日内形态
check_intraday_pattern(minute_df, scan_time, buy_time)
```

分析内容：
- VWAP (成交量加权平均价) 支撑判断
- 新高回踩形态识别
- 大盘对比 (相对强弱)

### 3. 回测引擎 (backtest_engine.py)

- 逐日筛选回测
- 交易信号生成
- 绩效统计 (收益、胜率、夏普、最大回撤)

## 快速开始

```bash
# 安装依赖
pip install pandas numpy tqcenter

# 确保通达信客户端已启动并登录

# 运行回测
python main.py
```

## 配置说明

编辑 `config.py`:

```python
# 回测时间范围
BACKTEST_START = "20260326"
BACKTEST_END = "20260626"

# 选股条件
GAIN_MIN = 3.0          # 最低涨幅 (%)
GAIN_MAX = 5.0          # 最高涨幅 (%)
MARKET_CAP_MIN = 50     # 最低市值 (亿)
MARKET_CAP_MAX = 200    # 最高市值 (亿)

# 资金参数
INIT_CASH = 100000      # 初始资金
MAX_POSITIONS = 5       # 最大持仓数
```

## 数据要求

- 通达信客户端已安装并登录
- tqcenter Python 插件已配置
- 本地有足够的历史分钟线数据

## 已知问题

- 筛选条件较严格，可能导致0个交易信号
- 需要分钟线数据，日线近似精度不足 (VWAP一致率仅55.6%)

## 技术栈

- Python 3.10+
- pandas / NumPy - 数据处理
- tqcenter - 通达信数据接口

## 免责声明

本项目仅供学习和研究使用。股市有风险，投资需谨慎。

## License

MIT
