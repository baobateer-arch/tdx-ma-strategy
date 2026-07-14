"""
辅助工具函数 —— 股票代码处理、时间格式化、交易相关
"""
import sys
import os
import winreg
from datetime import datetime, timedelta
from typing import List, Optional

# ============================================================
# 通达信路径
# ============================================================

def get_tdx_install_path() -> Optional[str]:
    """从注册表获取通达信安装目录"""
    paths = [
        r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\通达信金融终端64',
        r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\通达信专业版',
        r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\通达信金融终端(量化模拟)',
        r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\通达信金融终端(测试)',
    ]
    for p in paths:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, p) as key:
                install_path, _ = winreg.QueryValueEx(key, "InstallLocation")
                return install_path
        except FileNotFoundError:
            continue
    return None


def init_tdx_path(tdx_root: Optional[str] = None):
    """将通达信PYPlugins/user加入sys.path，返回实际根目录"""
    if tdx_root is None:
        tdx_root = get_tdx_install_path()
    if tdx_root is None:
        raise RuntimeError("未找到通达信安装路径，请手动设置 config.TDX_ROOT")
    user_path = os.path.join(tdx_root, 'PYPlugins', 'user')
    if not os.path.isdir(user_path):
        raise RuntimeError(f"PYPlugins/user 目录不存在: {user_path}")
    # 用 insert(0, ...) 确保优先加载
    if user_path not in sys.path:
        sys.path.insert(0, user_path)
    return tdx_root


# ============================================================
# 股票代码工具
# ============================================================

def is_sh_main_board(code: str) -> bool:
    """判断是否为上证主板 (600xxx-605xxx)"""
    code_num = code.replace('.SH', '').replace('.SZ', '')
    try:
        num = int(code_num)
        return 600000 <= num <= 605999
    except ValueError:
        return False


def is_sz_main_board(code: str) -> bool:
    """判断是否为深证主板 (000xxx-001xxx, 002xxx是中小板但现归主板)"""
    code_num = code.replace('.SH', '').replace('.SZ', '')
    try:
        num = int(code_num)
        return (0 <= num <= 4999) or (190000 <= num <= 199999)
    except ValueError:
        return False


def is_main_board(code: str) -> bool:
    """判断是否为主板股（排除创业板30xxxx、科创板688xxx、北交所8xxxxx）"""
    code_num = code.replace('.SH', '').replace('.SZ', '').replace('.BJ', '')
    try:
        num = int(code_num)
        # 创业板: 300000-399999, 科创板: 688000-689999, 北交所: 800000-899999
        if 300000 <= num <= 399999:
            return False
        if 688000 <= num <= 689999:
            return False
        if 800000 <= num <= 899999:
            return False
        return is_sh_main_board(code) or is_sz_main_board(code)
    except ValueError:
        return False


def get_market_suffix(code: str) -> str:
    """获取代码的市场后缀 SH/SZ/BJ"""
    if '.SH' in code:
        return 'SH'
    elif '.SZ' in code:
        return 'SZ'
    elif '.BJ' in code:
        return 'BJ'
    return ''


def normalize_code(code: str) -> str:
    """
    规范化股票代码为 tdx 格式 (xxxxxx.XX)
    支持: 600000 → 600000.SH, 000001 → 000001.SZ
    """
    code = code.strip().upper()
    if '.' in code:
        return code
    num = int(code)
    if 600000 <= num <= 609999:
        return f"{code}.SH"
    elif 0 <= num <= 3999 or 190000 <= num <= 199999 or 300000 <= num <= 399999:
        return f"{code}.SZ"
    elif 688000 <= num <= 689999:
        return f"{code}.SH"
    elif 800000 <= num <= 899999:
        return f"{code}.BJ"
    return code


# ============================================================
# 时间工具
# ============================================================

def today_str() -> str:
    """返回今天的 YYYYMMDD 格式"""
    return datetime.now().strftime("%Y%m%d")


def now_str() -> str:
    """返回当前 YYYYMMDDHHMMSS 格式"""
    return datetime.now().strftime("%Y%m%d%H%M%S")


def date_offset(date_str: str, days: int) -> str:
    """日期偏移（处理字符串格式）"""
    dt = datetime.strptime(date_str, "%Y%m%d")
    return (dt + timedelta(days=days)).strftime("%Y%m%d")


def is_trading_time() -> bool:
    """判断当前是否在A股交易时段"""
    now = datetime.now()
    morning_start = now.replace(hour=9, minute=30, second=0)
    morning_end = now.replace(hour=11, minute=30, second=0)
    afternoon_start = now.replace(hour=13, minute=0, second=0)
    afternoon_end = now.replace(hour=15, minute=0, second=0)
    return (morning_start <= now <= morning_end) or (afternoon_start <= now <= afternoon_end)


def format_time_for_kline(date_str: str, hour: int = 0, minute: int = 0) -> str:
    """将日期和时间转为 YYYYMMDDHHMMSS 格式"""
    return f"{date_str}{hour:02d}{minute:02d}00"
