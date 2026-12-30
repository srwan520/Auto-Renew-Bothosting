#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bot-hosting 自动续期脚本 v2
- 会话持久化（chrome-profile）
- 先尝试已有会话直接进入账单页
- 智能 Turnstile：等待自动通过 → 单次点击 → 冷却重试
- Turnstile 通过后冷却 8 秒再提交（规避 error=disconnect）
- 代理 IP 稳定性检查
- Telegram 通知
"""

import os
import sys
import time
import random
import requests
from seleniumbase import SB

# ============ 环境变量 ============
EMAIL          = os.getenv("EMAIL")
PASSWORD       = os.getenv("PASSWORD")
TG_BOT_TOKEN   = os.getenv("TG_BOT_TOKEN")
TG_CHAT_ID     = os.getenv("TG_CHAT_ID")
USE_PROXY      = os.getenv("USE_PROXY", "true").lower() == "true"
PROXY_HOST     = os.getenv("PROXY_HOST", "127.0.0.1")
PROXY_PORT     = os.getenv("PROXY_PORT", "1080")

PROXY          = f"socks5://{PROXY_HOST}:{PROXY_PORT}" if USE_PROXY else None
USER_DATA_DIR  = "chrome-profile"

LOGIN_URL      = "https://bot-hosting.net/login"
BILLINGS_URL   = "https://bot-hosting.net/dash/billings"


# ============ 工具函数 ============
def log(msg):
    print(msg, flush=True)


def notify(message: str):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log(f"[TG 未配置] {message}")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            data={"chat_id": TG_CHAT_ID, "text": message, "parse_mode": "HTML"},
            timeout=15,
        )
        log(f"✅ Telegram 通知已发送 (HTTP {r.status_code})")
    except Exception as e:
        log(f"⚠️ Telegram 通知失败: {e}")


def check_proxy(proxy: str) -> bool:
    """验证代理出口 IP 是否稳定、不跳变"""
    if not proxy:
        log("ℹ️ 未启用代理，跳过代理检查")
        return True
    proxies = {"http": proxy, "https": proxy}
    try:
        ip1 = requests.get("https://api.ipify.org", proxies=proxies, timeout=15).text.strip()
        log(f"📍 代理出口 IP: {ip1}")
        time.sleep(2)
        ip2 = requests.get("https://api.ipify.org", proxies=proxies, timeout=15).text.strip()
        if ip1 != ip2:
            log(f"❌ 代理 IP 发生跳变: {ip1} → {ip2}")
            return False
        log("✅ 代理稳定性检查通过")
        return True
    except Exception as e:
        log(f"❌ 代理检查失败: {e}")
        return False


# ============ Turnstile 处理 ============
def get_turnstile_token(sb) -> str:
    """从 DOM 中读取 Turnstile token"""
    try:
        return sb.execute_script("""
            var el = document.querySelector('input[name="cf-turnstile-response"]');
            return el ? el.value : '';
        """) or ""
    except Exception:
        return ""


def wait_for_turnstile(sb, timeout=45) -> str:
    """轮询等待 Turnstile token"""
    start = time.time()
    while time.time() - start < timeout:
        token = get_turnstile_token(sb)
        if token and len(token) > 20:
            log(f"✅ 检测到 Turnstile token (长度 {len(token)})")
            return token
        time.sleep(1)
    return ""


def smart_turnstile(sb, max_attempts=2) -> str:
    """
    智能 Turnstile：
      1. 先等 12s 看是否"无交互"自动通过
      2. 若未通过 → 单次点击 + 冷却
      3. 最多重试 max_attempts 次
    """
    log("🛡️ 等待 Turnstile（无交互自动通过）...")
    token = wait_for_turnstile(sb, timeout=12)
    if token:
        return token

    for attempt in range(1, max_attempts + 1):
        log(f"🖱️ 第 {attempt}/{max_attempts} 次尝试点击 Turnstile...")

        # 模拟人类轻微鼠标/页面抖动
        try:
            sb.execute_script("window.scrollBy(0, 60)")
            time.sleep(random.uniform(0.4, 1.2))
            sb.execute_script("window.scrollBy(0, -60)")
            time.sleep(random.uniform(0.3, 0.9))
        except Exception:
            pass

        # 优先使用 SeleniumBase 的 uc GUI 点击（需要 xdotool + Xvfb）
        try:
            sb.uc_gui_click_captcha()
        except Exception as e:
            log(f"⚠️ uc_gui_click_captcha 失败: {e}")
            try:
                sb.uc_gui_handle_captcha()
            except Exception as e2:
                log(f"⚠️ uc_gui_handle_captcha 失败: {e2}")

        token = wait_for_turnstile(sb, timeout=15)
        if token:
            return token

        if attempt < max_attempts:
            cool = random.uniform(5, 8)
            log(f"⏳ 冷却 {cool:.1f}s 后重试...")
            time.sleep(cool)

    return ""


# ============ 会话与续期 ============
def check_logged_in(sb) -> bool:
    """通过访问账单页判断是否已登录"""
    try:
        sb.uc_open_with_reconnect(BILLINGS_URL, reconnect_time=4)
        time.sleep(3)
        url = sb.get_current_url()
        log(f"📝 探测 URL: {url}")
        if "/login" in url:
            return False
        body = sb.get_page_source().lower()
        # 页面包含 billing / renew / dash 等关键词说明已进入
        return "billing" in body or "renew" in body or "/dash" in url
    except Exception as e:
        log(f"⚠️ 检查登录状态失败: {e}")
        return False


def renew_from_billings(sb) -> bool:
    """在账单页尝试点击续期入口"""
    log("🔍 检查账单页续期入口...")

    selectors = [
        "a[href*='renew']",
        "button:contains('Renew')",
        "a:contains('Renew')",
        "form[action*='renew'] button",
    ]
    for sel in selectors:
        try:
            if sb.is_element_present(sel):
                log(f"✅ 找到续期入口: {sel}")
                sb.click(sel)
                time.sleep(4)

                # 续期页可能再次出现 Turnstile
                if get_turnstile_token(sb):
                    log("✅ 续期页 Turnstile 已通过")
                return True
        except Exception:
            continue

    body = sb.get_page_source().lower()
    if "renew" in body:
        log("ℹ️ 页面包含 renew 内容，但未能定位按钮（可能已自动续期）")
        return True

    log("⚠️ 未找到续期入口")
    return False


# ============ 主流程 ============
def main():
    log("#########################")
    log("   Bot-hosting 自动续期 v2")
    log("#########################")

    if not EMAIL or not PASSWORD:
        log("❌ 缺少 EMAIL 或 PASSWORD 环境变量")
        sys.exit(1)

    # 1. 代理健康检查
    if USE_PROXY:
        log(f"🔗 挂载代理: {PROXY}")
        if not check_proxy(PROXY):
            notify("❌ <b>Bot-hosting 续期失败</b>\n代理不稳定，已中止")
            sys.exit(1)

    # 2. 启动浏览器（持久化会话）
    log("🚀 启动浏览器（持久化模式）...")
    sb_kwargs = dict(
        headless=False,
        browser="chrome",
        uc=True,
        incognito=False,
        locale_code="en-US",
    )
    # 持久化目录通过 browser_args 传递（uc 模式兼容）
    browser_args = [f"--user-data-dir={os.path.abspath(USER_DATA_DIR)}"]
    if USE_PROXY:
        browser_args.append(f"--proxy-server={PROXY}")
    sb_kwargs["browser_args"] = browser_args

    try:
        with SB(**sb_kwargs) as sb:
            # 3. 先尝试直接用已有会话进入账单页
            log("🔍 检查已有会话...")
            if check_logged_in(sb):
                log("✅ 已有有效会话，跳过登录")
                ok = renew_from_billings(sb)
                if ok:
                    notify("✅ <b>Bot-hosting 续期成功</b>\n（会话复用）")
                    return
                else:
                    notify("⚠️ <b>Bot-hosting</b>\n已登录但未找到续期入口，请手动检查")
                    return

            # 4. 未登录 → 走完整登录流程
            log("🌐 访问登录页...")
            sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=6)
            time.sleep(3)

            log("📧 填写邮箱...")
            sb.type('input[type="email"], input[name="email"]', EMAIL)
            time.sleep(random.uniform(0.6, 1.2))

            log("🔑 填写密码...")
            sb.type('input[type="password"], input[name="password"]', PASSWORD)
            time.sleep(random.uniform(0.6, 1.2))

            # 5. 智能 Turnstile
            token = smart_turnstile(sb, max_attempts=2)
            if not token:
                log("❌ Turnstile 获取失败")
                notify("❌ <b>Bot-hosting 续期失败</b>\nTurnstile 未通过")
                sys.exit(1)

            # 6. 冷却 → 提交（规避 error=disconnect）
            log("⏳ Turnstile 已通过，冷却 8 秒等待会话稳定...")
            time.sleep(8)

            log("🖱️ 提交登录按钮...")
            try:
                sb.click('button[type="submit"]')
            except Exception:
                sb.execute_script("document.querySelector('form').submit()")

            # 等待跳转
            try:
                sb.wait_for_url(f"*{BILLINGS_URL}*", timeout=25)
            except Exception:
                pass
            time.sleep(3)

            current_url = sb.get_current_url()
            log(f"📝 当前URL: {current_url}")

            if "/login" in current_url and "error=" in current_url:
                log(f"❌ 登录失败，URL: {current_url}")
                notify(f"❌ <b>Bot-hosting 登录失败</b>\n<code>{current_url}</code>")
                sys.exit(1)

            if "/login" in current_url:
                log("❌ 仍在登录页，未跳转")
                notify("❌ <b>Bot-hosting</b>\n登录未跳转")
                sys.exit(1)

            # 7. 续期
            log("✅ 登录成功，进入账单页")
            ok = renew_from_billings(sb)
            if ok:
                notify("✅ <b>Bot-hosting 续期成功</b>")
            else:
                notify("⚠️ <b>Bot-hosting</b>\n登录成功但未找到续期入口")

    except SystemExit:
        raise
    except Exception as e:
        log(f"❌ 未捕获异常: {e}")
        notify(f"❌ <b>Bot-hosting</b>\n异常: <code>{e}</code>")
        sys.exit(1)


if __name__ == "__main__":
    main()
