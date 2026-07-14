#!/usr/bin/env python3
"""
Hermes 通知桥接脚本
供量化交易系统调用，将消息推送到微信和飞书

用法:
  echo "消息内容" | python hermes_bridge.py --weixin --feishu
  python hermes_bridge.py --weixin --feishu "消息内容"
"""
import sys
import os
import asyncio
import argparse
import json
import time

# Hermes 环境初始化
os.environ.setdefault("HOME", "/root")
os.environ.setdefault("HERMES_HOME", "/root/.hermes")

try:
    from dotenv import load_dotenv
    load_dotenv("/root/.hermes/.env")
except ImportError:
    pass

HERMES_AGENT = "/opt/hermes-agent"
if HERMES_AGENT not in sys.path:
    sys.path.insert(0, HERMES_AGENT)
    sys.path.insert(0, f"{HERMES_AGENT}/.venv/lib/python3.14/site-packages")


# ============================================================
# 微信: 通过 Hermes WeixinAdapter (已验证可用)
# ============================================================
async def send_weixin(text: str) -> bool:
    from gateway.config import load_gateway_config, Platform
    from gateway.platforms.weixin import WeixinAdapter

    cfg = load_gateway_config()
    if Platform.WEIXIN not in cfg.platforms:
        print("[微信] 未配置", file=sys.stderr)
        return False

    home = cfg.get_home_channel(Platform.WEIXIN)
    if not home:
        print("[微信] 无 home channel", file=sys.stderr)
        return False

    adapter = WeixinAdapter(cfg.platforms[Platform.WEIXIN])
    try:
        await adapter.send(home.chat_id, text)
        print("[微信] 发送成功")
        return True
    except Exception as e:
        print(f"[微信] 发送失败: {e}", file=sys.stderr)
        return False


# ============================================================
# 飞书: 使用 REST API 直接发送 (不依赖 Hermes WebSocket)
# ============================================================
FEISHU_APP_ID = os.getenv("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.getenv("FEISHU_APP_SECRET", "")
FEISHU_HOME_CHANNEL = os.getenv("FEISHU_HOME_CHANNEL", "")

# 飞书 API 地址
FEISHU_AUTH_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
FEISHU_SEND_URL = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id"


def _get_feishu_token() -> str:
    """获取飞书 tenant_access_token"""
    try:
        import urllib.request
        req = urllib.request.Request(
            FEISHU_AUTH_URL,
            data=json.dumps({
                "app_id": FEISHU_APP_ID,
                "app_secret": FEISHU_APP_SECRET,
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        resp = urllib.request.urlopen(req, timeout=10)
        data = json.loads(resp.read())
        code = data.get("code", -1)
        if code == 0:
            return data["tenant_access_token"]
        else:
            print(f"[飞书] 获取token失败: code={code} msg={data.get('msg')}", file=sys.stderr)
            return ""
    except Exception as e:
        print(f"[飞书] token请求异常: {e}", file=sys.stderr)
        return ""


def send_feishu_rest(text: str) -> bool:
    """通过飞书 REST API 发送消息"""
    if not FEISHU_APP_ID or not FEISHU_APP_SECRET:
        print("[飞书] 未配置 APP_ID/APP_SECRET", file=sys.stderr)
        return False
    if not FEISHU_HOME_CHANNEL:
        print("[飞书] 未配置 HOME_CHANNEL", file=sys.stderr)
        return False

    token = _get_feishu_token()
    if not token:
        return False

    # 构建消息体
    body = {
        "receive_id": FEISHU_HOME_CHANNEL,
        "msg_type": "text",
        "content": json.dumps({"text": text}, ensure_ascii=False),
    }

    try:
        import urllib.request
        req = urllib.request.Request(
            FEISHU_SEND_URL,
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        resp = urllib.request.urlopen(req, timeout=10)
        data = json.loads(resp.read())
        code = data.get("code", -1)
        if code == 0:
            print("[飞书] 发送成功")
            return True
        else:
            print(f"[飞书] 发送失败: code={code} msg={data.get('msg')}", file=sys.stderr)
            return False
    except Exception as e:
        print(f"[飞书] 请求异常: {e}", file=sys.stderr)
        return False


# ============================================================
# 主入口
# ============================================================
async def _main(targets: list, text: str):
    results = []
    for t in targets:
        if t == "weixin":
            results.append(await send_weixin(text))
        elif t == "feishu":
            # 飞书用同步 REST API (线程安全)
            results.append(send_feishu_rest(text))

    success = sum(1 for r in results if r)
    failed = len(results) - success
    if failed > 0:
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Hermes 通知桥接")
    parser.add_argument("--weixin", action="store_true", help="发送到微信")
    parser.add_argument("--feishu", action="store_true", help="发送到飞书")
    parser.add_argument("message", nargs="*", help="消息内容 (可选，也可从stdin读取)")

    args = parser.parse_args()

    targets = []
    if args.weixin:
        targets.append("weixin")
    if args.feishu:
        targets.append("feishu")

    if not targets:
        print("[hermes_bridge] 请指定至少一个目标平台: --weixin --feishu", file=sys.stderr)
        sys.exit(1)

    # 消息来源: CLI参数 > stdin
    if args.message:
        text = " ".join(args.message)
    else:
        text = sys.stdin.read().strip()

    if not text:
        print("[hermes_bridge] 消息为空", file=sys.stderr)
        sys.exit(1)

    # 截断超长消息
    max_len = 3800
    if len(text) > max_len:
        text = text[:max_len] + "\n\n... (消息过长已截断)"

    asyncio.run(_main(targets, text))


if __name__ == "__main__":
    main()
