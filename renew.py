#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Weirdhost 自动续期脚本（修复按钮误点 + 续期后新日期校验）
"""

import asyncio
import os
import random
import re
import datetime
from datetime import timezone, timedelta
import requests
from patchright.async_api import async_playwright

# =====================================================================
#                        配置区域
# =====================================================================

PROXY_SERVER = os.getenv("PROXY_SERVER", "")
WEIRDHOST_EMAIL = os.getenv("WEIRDHOST_EMAIL", "")
WEIRDHOST_PASSWORD = os.getenv("WEIRDHOST_PASSWORD", "")
LOGIN_URL = "https://hub.weirdhost.xyz/auth/login"
SERVER_DETAIL_URL = "https://hub.weirdhost.xyz/server/20b68126"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

CF_IFRAME_SELECTOR = 'iframe[src*="challenges.cloudflare.com"]'
SECURITY_TITLE_HINTS = (
    "security verification",
    "just a moment",
    "attention required",
    "checking your browser",
    "보안 확인",
    "잠시만",
    "请稍候",
)

# =====================================================================
#                      Telegram 推送模块
# =====================================================================

class TelegramNotifier:
    def __init__(self, bot_token=None, chat_id=None):
        self.bot_token = bot_token or TELEGRAM_BOT_TOKEN
        self.chat_id = chat_id or TELEGRAM_CHAT_ID
        self.enabled = bool(self.bot_token and self.chat_id)

    def send_message(self, message, parse_mode="HTML"):
        if not self.enabled:
            return False
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
            payload = {"chat_id": self.chat_id, "text": message, "parse_mode": parse_mode}
            response = requests.post(url, json=payload, timeout=10)
            return response.json().get("ok", False)
        except Exception as e:
            print(f"❌ Telegram 推送异常: {e}")
            return False

    def send_photo(self, photo_path, caption=None):
        if not self.enabled or not os.path.exists(photo_path):
            return False
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/sendPhoto"
            with open(photo_path, "rb") as f:
                files = {"photo": f}
                payload = {"chat_id": self.chat_id}
                if caption:
                    payload["caption"] = caption
                response = requests.post(url, data=payload, files=files, timeout=20)
                return response.json().get("ok", False)
        except Exception as e:
            print(f"❌ Telegram 图片发送异常: {e}")
            return False

    def send_renewal_result(self, status, old_time, new_time=None, run_time=None):
        beijing_time = datetime.datetime.now(timezone(timedelta(hours=8)))
        timestamp = run_time or beijing_time.strftime("%Y-%m-%d %H:%M:%S")

        message = "<b>🎮 Weirdhost 续期通知</b>\n\n"
        message += f"🕐 运行时间: <code>{timestamp}</code>\n"
        message += "🖥 服务器: <code>🇰🇷 Weirdhost(KR)</code>\n\n"

        if status == "Success":
            message += "📊 续期结果: <b>✅ 成功</b>\n"
            message += f"🕛 旧到期: <code>{old_time}</code>\n"
            message += f"🕡 新到期: <code>{new_time}</code>\n"
        elif status == "Unexpired":
            message += "📊 续期结果: <b>ℹ️ 未到期</b>\n"
            message += f"🕛 到期时间: <code>{old_time}</code>\n"
            message += "💡 提示: 当前未在可续期窗口期内\n"
        else:
            message += "📊 续期结果: <b>❌ 失败</b>\n"
            message += f"🕛 旧到期: <code>{old_time}</code>\n"
            if new_time:
                message += f"🕡 当前到期: <code>{new_time}</code>\n"

        return self.send_message(message)

# =====================================================================
#                Cloudflare Turnstile 过盾核心函数
# =====================================================================

async def _get_turnstile_token(page):
    try:
        return await page.evaluate(
            """
            () => {
                try {
                    if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
                        let t = null;
                        try { t = window.turnstile.getResponse(); } catch (e) {}
                        if (t && t.length > 30) return t;
                        for (let i = 0; i < 5; i++) {
                            try { t = window.turnstile.getResponse(String(i)); } catch (e) { t = null; }
                            if (t && t.length > 30) return t;
                        }
                    }
                } catch (e) {}
                const inputs = document.querySelectorAll(
                    'input[name="cf-turnstile-response"], input[id$="_response"], input[name="g-recaptcha-response"]'
                );
                for (const el of inputs) {
                    if (el.value && el.value.length > 30) return el.value;
                }
                return null;
            }
            """
        )
    except Exception:
        return None

async def _find_visible_cf_frames(page):
    result = []
    try:
        for handle in await page.query_selector_all(CF_IFRAME_SELECTOR):
            try:
                box = await handle.bounding_box()
                if box and box["width"] > 10 and box["height"] > 10:
                    result.append(handle)
            except Exception:
                continue
    except Exception:
        pass
    return result

async def _cf_checkbox_visible(page):
    for frame in page.frames:
        if "challenges.cloudflare.com" not in (frame.url or ""):
            continue
        try:
            if await frame.locator('input[type="checkbox"]:visible').count() > 0:
                return True
        except Exception:
            continue
    return False

async def _click_cf_checkbox(page, frame_el=None):
    for frame in page.frames:
        if "challenges.cloudflare.com" not in (frame.url or ""):
            continue
        try:
            await frame.locator('input[type="checkbox"]').first.click(timeout=2500)
            return True
        except Exception:
            continue

    if frame_el is None:
        return False
    try:
        try:
            await frame_el.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        box = await frame_el.bounding_box()
        if not box:
            return False
        x = box["x"] + random.uniform(18, 34)
        y = box["y"] + box["height"] / 2 + random.uniform(-4, 4)
        await page.mouse.move(x - random.uniform(30, 60), y + random.uniform(-8, 8), steps=8)
        await asyncio.sleep(random.uniform(0.15, 0.4))
        await page.mouse.move(x, y, steps=4)
        await asyncio.sleep(random.uniform(0.05, 0.2))
        await page.mouse.down()
        await asyncio.sleep(random.uniform(0.04, 0.1))
        await page.mouse.up()
        return True
    except Exception:
        return False

async def _is_security_check_page(page):
    try:
        title = (await page.title() or "").lower()
        if any(h in title for h in SECURITY_TITLE_HINTS):
            return True
    except Exception:
        return True
    try:
        text = (await page.locator("body").inner_text(timeout=4000) or "").lower()
        return any(
            k in text
            for k in (
                "performing security verification",
                "verify you are human",
                "checking your browser",
                "보안 확인",
                "사람인지 확인",
            )
        )
    except Exception:
        return False

async def _has_interstitial_iframe(page):
    try:
        for handle in await page.query_selector_all(CF_IFRAME_SELECTOR):
            src = await handle.get_attribute("src") or ""
            if "/turnstile/" not in src:
                return True
    except Exception:
        pass
    return False

async def handle_cloudflare(page, timeout=90):
    async def challenge_active():
        return await _has_interstitial_iframe(page) or await _is_security_check_page(page)

    if not await challenge_active():
        for _ in range(3):
            await asyncio.sleep(1)
            if await challenge_active():
                break
        else:
            return True

    print("🔒 检测到 Cloudflare 整页验证...")
    start = asyncio.get_event_loop().time()
    last_click = 0
    clear_rounds = 0

    while asyncio.get_event_loop().time() - start < timeout:
        if not await challenge_active():
            clear_rounds += 1
            if clear_rounds >= 2:
                print("✅ Cloudflare 整页验证通过！")
                return True
            await asyncio.sleep(1)
            continue
        clear_rounds = 0

        if asyncio.get_event_loop().time() - last_click > 6:
            frames = await _find_visible_cf_frames(page)
            if frames:
                print("🖱️ 尝试点击整页验证复选框...")
                if await _click_cf_checkbox(page, frames[-1]):
                    last_click = asyncio.get_event_loop().time()
                    await asyncio.sleep(random.uniform(3, 5))
                    continue
        await asyncio.sleep(1)

    print("⚠️ Cloudflare 整页验证等待超时。")
    return False

async def solve_modal_turnstile(page, timeout=45, no_frame_wait=10):
    print("🛡️ 正在检测 Turnstile 验证...")
    start = asyncio.get_event_loop().time()
    last_click = 0
    clicks = 0
    no_frame_seconds = 0

    while asyncio.get_event_loop().time() - start < timeout:
        if await _get_turnstile_token(page):
            print("✅ Turnstile 验证通过！")
            return True

        frames = await _find_visible_cf_frames(page)
        if not frames:
            no_frame_seconds += 1
            if no_frame_seconds >= no_frame_wait and clicks == 0:
                print("ℹ️ 未检测到 Turnstile 验证框，跳过等待。")
                return True
            await asyncio.sleep(1)
            continue

        no_frame_seconds = 0

        if clicks > 0 and (asyncio.get_event_loop().time() - last_click > 4) and not await _cf_checkbox_visible(page):
            await asyncio.sleep(2)
            if not await _cf_checkbox_visible(page):
                print("✅ Turnstile 复选框已消失，视为验证通过！")
                return True

        if (asyncio.get_event_loop().time() - last_click > 6) and await _cf_checkbox_visible(page):
            print(f"🖱️ 点击 Turnstile 复选框（第 {clicks + 1} 次）...")
            if await _click_cf_checkbox(page, frames[-1]):
                clicks += 1
                last_click = asyncio.get_event_loop().time()
                await asyncio.sleep(random.uniform(3, 5))
                continue

        if clicks == 0 and (asyncio.get_event_loop().time() - start > 15) and (asyncio.get_event_loop().time() - last_click > 6):
            if await _click_cf_checkbox(page, frames[-1]):
                clicks += 1
                last_click = asyncio.get_event_loop().time()
                await asyncio.sleep(random.uniform(3, 5))
                continue

        await asyncio.sleep(1)

    if await _get_turnstile_token(page):
        print("✅ Turnstile 验证通过！")
        return True
    print("⚠️ Turnstile 未获取到 Token，尝试继续后续流程。")
    return False

async def extract_expiry_time(page):
    try:
        body_text = await page.locator("body").inner_text(timeout=10000)
        m = re.search(r"유통기한\s*(\d{4}-\d{2}-\d{2}\s*\d{2}:\d{2}:\d{2})", body_text)
        if m:
            return m.group(1).strip()
        body_html = await page.content()
        m = re.search(r"유통기한\s*(\d{4}-\d{2}-\d{2}\s*\d{2}:\d{2}:\d{2})", body_html)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return None

# =====================================================================
#                Weirdhost 自动化执行主逻辑 (Async)
# =====================================================================

class WeirdhostAutomation:
    def __init__(self):
        self.email = WEIRDHOST_EMAIL
        self.password = WEIRDHOST_PASSWORD
        self.login_url = LOGIN_URL
        self.telegram = TelegramNotifier()

        self.old_expiry_time = None
        self.new_expiry_time = None
        self.renewal_status = "Unknown"

    async def run(self):
        print("🚀 开始 Weirdhost 自动续期流程...")

        if not self.email or not self.password:
            print("❌ 错误: 未设置 WEIRDHOST_EMAIL 或 WEIRDHOST_PASSWORD 环境变量!")
            self.renewal_status = "Failed"
            self.generate_report_file()
            self.push_telegram_notifications()
            return False

        async with async_playwright() as p:
            proxy_config = {"server": PROXY_SERVER} if PROXY_SERVER else None

            browser = await p.chromium.launch(
                headless=False,
                channel="chrome",
                proxy=proxy_config,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-infobars",
                    "--no-first-run",
                    "--no-service-autorun",
                    "--password-store=basic",
                    "--use-mock-keychain",
                    "--hide-scrollbars",
                    "--mute-audio",
                ],
            )

            context = await browser.new_context(
                viewport=None,
                locale="ko-KR",
                timezone_id="Asia/Seoul",
            )

            await context.add_init_script(
                """
                try {
                    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                } catch (e) {}
                """
            )

            page = await context.new_page()

            try:
                async def perform_login():
                    print(f"🌐 正在访问登录页: {self.login_url}")
                    await page.goto(self.login_url, wait_until="domcontentloaded", timeout=60000)
                    await handle_cloudflare(page, timeout=90)

                    print("📝 正在等待前端渲染登录表单...")
                    email_input = page.locator('input[type="email"], input[type="text"], input[name="email"], input[name="username"]').first
                    password_input = page.locator('input[type="password"], input[name="password"]').first
                    await email_input.wait_for(state="visible", timeout=30000)
                    await password_input.wait_for(state="visible", timeout=30000)
                    await asyncio.sleep(1.5)

                    await email_input.click()
                    await email_input.fill(self.email.strip())
                    await password_input.click()
                    await password_input.fill(self.password)

                    actual_email = await email_input.input_value()
                    actual_pwd_len = len(await password_input.input_value())
                    print(f"ℹ️ 已填入账号: {actual_email} (密码长度: {actual_pwd_len})")
                    if not actual_email or actual_pwd_len == 0:
                        raise RuntimeError("登录表单未能成功填入账号或密码")

                    await solve_modal_turnstile(page, timeout=40, no_frame_wait=10)

                    print("🖱️ 点击登录按钮...")
                    login_btn = page.locator('button:has-text("로그인"), button[type="submit"]').first
                    await login_btn.click()

                    start_wait = asyncio.get_event_loop().time()
                    while asyncio.get_event_loop().time() - start_wait < 45:
                        await handle_cloudflare(page, timeout=20)
                        if "/auth/login" not in (page.url or ""):
                            break
                        await asyncio.sleep(1)

                # 1. 登录
                await perform_login()

                # 2. 直达服务器后台
                print(f"🌐 正在跳转到服务器控制面板: {SERVER_DETAIL_URL}")
                await page.goto(SERVER_DETAIL_URL, wait_until="domcontentloaded", timeout=60000)
                await handle_cloudflare(page, timeout=90)
                await asyncio.sleep(2)

                if "/auth/login" in (page.url or ""):
                    print("⚠️ 跳转后台被踢回登录页，尝试重新登录一次...")
                    await perform_login()
                    await page.goto(SERVER_DETAIL_URL, wait_until="domcontentloaded", timeout=60000)
                    await handle_cloudflare(page, timeout=90)

                # 3. 等待数据渲染
                print("⏳ 正在等待 React 异步加载控制面板数据...")
                await page.locator("text=유통기한").wait_for(state="visible", timeout=25000)
                print("✅ 服务器面板数据已成功渲染加载！")
                print(f"✅ 当前所在页面 URL: {page.url}")

                # 4. 读取旧到期时间
                self.old_expiry_time = await extract_expiry_time(page)
                print(f"📅 当前服务器到期时间: {self.old_expiry_time}")

                # 5. 精准定位紫色的 '연장하기' button
                print("📄 正在寻找 '연장하기' 按钮...")
                renew_btn = page.locator('button:has-text("연장하기"):visible, a:has-text("연장하기"):visible').first

                try:
                    await renew_btn.wait_for(state="visible", timeout=6000)
                except Exception:
                    pass

                if await renew_btn.count() == 0 or not await renew_btn.is_visible():
                    print("ℹ️ 未找到可点击的 '연장하기' 按钮，可能尚未进入续期窗口期")
                    self.renewal_status = "Unexpired"
                    await page.screenshot(path="weirdhost_unexpired.png", full_page=True)
                    self.generate_report_file()
                    self.push_telegram_notifications()
                    return True

                await renew_btn.scroll_into_view_if_needed()
                await asyncio.sleep(0.5)
                print("🖱️ 点击 '연장하기' 按钮...")
                await renew_btn.click(timeout=10000)
                await asyncio.sleep(2.5)
                await page.screenshot(path="after_click_renew.png", full_page=True)

                # 处理可能出现的弹窗/Turnstile
                await solve_modal_turnstile(page, timeout=30, no_frame_wait=8)

                # 只在弹窗/对话框内查找确认按钮，避免误点页面上已有的“지금 연장이 가능해요”
                confirm_btn = page.locator(
                    '[role="dialog"] button:has-text("확인"):visible, '
                    '[role="dialog"] button:has-text("연장"):visible, '
                    '[role="dialog"] button:has-text("Confirm"):visible, '
                    'button:has-text("확인"):visible'
                ).first

                if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                    print("🖱️ 检测到确认按钮，准备点击...")
                    await confirm_btn.click(timeout=10000)
                    await asyncio.sleep(4)
                else:
                    print("ℹ️ 未检测到二次确认按钮（可能点击 '연장하기' 后已直接提交）")

                # 6. 刷新页面重新核对新到期时间，彻底杜绝假成功
                print("🔄 正在刷新页面核对新到期时间...")
                await page.reload(wait_until="domcontentloaded", timeout=60000)
                await handle_cloudflare(page, timeout=60)
                try:
                    await page.locator("text=유통기한").wait_for(state="visible", timeout=20000)
                except Exception:
                    pass
                await asyncio.sleep(2)

                self.new_expiry_time = await extract_expiry_time(page)
                print(f"📅 续期后读取到的到期时间: {self.new_expiry_time}")

                if self.new_expiry_time and self.old_expiry_time and self.new_expiry_time != self.old_expiry_time:
                    print(f"🎉 续期确认成功！{self.old_expiry_time} -> {self.new_expiry_time}")
                    self.renewal_status = "Success"
                    await page.screenshot(path="weirdhost_success_tg.png", full_page=True)
                else:
                    print("❌ 续期未生效（到期时间未变化）！请查看 after_click_renew.png 和 weirdhost_failed.png")
                    self.renewal_status = "Failed"
                    await page.screenshot(path="weirdhost_failed.png", full_page=True)

                self.generate_report_file()
                self.push_telegram_notifications()
                return self.renewal_status == "Success"

            except Exception as e:
                print(f"❌ 运行过程中发生异常: {e}")
                try:
                    await page.screenshot(path="weirdhost_error.png", full_page=True)
                except Exception:
                    pass
                self.renewal_status = "Failed"
                self.generate_report_file()
                self.push_telegram_notifications()
                return False
            finally:
                await browser.close()

    def generate_report_file(self):
        try:
            beijing_time = datetime.datetime.now(timezone(timedelta(hours=8)))
            current_time = beijing_time.strftime("%Y-%m-%d %H:%M:%S")
            content = f"**最后运行时间**: `{current_time}`\n\n"
            content += "**运行结果**: <br>\n"
            content += "🖥️服务器:`🇰🇷Weirdhost(KR)`<br>\n"
            if self.renewal_status == "Success":
                content += "📊续期结果:✅Success<br>\n"
                content += f"🕛️旧到期时间: `{self.old_expiry_time or 'Unknown'}`<br>\n"
                content += f"🕡️新到期时间: `{self.new_expiry_time or 'Unknown'}`<br>\n"
            elif self.renewal_status == "Unexpired":
                content += "📊续期结果:ℹ️Unexpired<br>\n"
                content += f"🕛️旧到期时间: `{self.old_expiry_time or 'Unknown'}`<br>\n"
            else:
                content += "📊续期结果:❌Failed<br>\n"
                content += f"🕛️旧到期时间: `{self.old_expiry_time or 'Unknown'}`<br>\n"
                if self.new_expiry_time:
                    content += f"🕡️当前到期时间: `{self.new_expiry_time}`<br>\n"

            with open("report-notify.md", "w", encoding="utf-8") as f:
                f.write(content)
        except Exception:
            pass

    def push_telegram_notifications(self):
        beijing_time = datetime.datetime.now(timezone(timedelta(hours=8)))
        current_time = beijing_time.strftime("%Y-%m-%d %H:%M:%S")

        self.telegram.send_renewal_result(
            status=self.renewal_status,
            old_time=self.old_expiry_time or "Unknown",
            new_time=self.new_expiry_time,
            run_time=current_time,
        )

        if self.renewal_status == "Success" and os.path.exists("weirdhost_success_tg.png"):
            self.telegram.send_photo("weirdhost_success_tg.png", caption=f"Weirdhost 续期成功截图\n{current_time}")
        elif self.renewal_status == "Failed" and os.path.exists("weirdhost_failed.png"):
            self.telegram.send_photo("weirdhost_failed.png", caption=f"Weirdhost 续期未生效截图\n{current_time}")

if __name__ == "__main__":
    asyncio.run(WeirdhostAutomation().run())
