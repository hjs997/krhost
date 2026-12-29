#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Weirdhost 自动续期脚本
"""

import asyncio
import base64
import datetime
from datetime import timedelta, timezone
import os
import random
import re
import subprocess
import tempfile
import requests
from patchright.async_api import async_playwright

# =====================================================================
#                        配置区域
# =====================================================================

RAW_PROXY = (os.getenv("PROXY_SERVER") or "").strip()
if RAW_PROXY.startswith("socks5h://"):
    BROWSER_PROXY = "socks5://" + RAW_PROXY[len("socks5h://"):]
    REQUESTS_PROXY = RAW_PROXY
elif RAW_PROXY.startswith("socks5://"):
    BROWSER_PROXY = RAW_PROXY
    REQUESTS_PROXY = "socks5h://" + RAW_PROXY[len("socks5://"):]
else:
    BROWSER_PROXY = RAW_PROXY
    REQUESTS_PROXY = RAW_PROXY

WEIRDHOST_EMAIL = os.getenv("WEIRDHOST_EMAIL", "")
WEIRDHOST_PASSWORD = os.getenv("WEIRDHOST_PASSWORD", "")
LOGIN_URL = "https://hub.weirdhost.xyz/auth/login"
SERVER_DETAIL_URL = "https://hub.weirdhost.xyz/server/20b68126"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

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

    def _proxies(self):
        return {"http": REQUESTS_PROXY, "https": REQUESTS_PROXY} if REQUESTS_PROXY else None

    def send_message(self, message, parse_mode="HTML"):
        if not self.enabled:
            return False
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
            payload = {"chat_id": self.chat_id, "text": message, "parse_mode": parse_mode}
            response = requests.post(url, json=payload, proxies=self._proxies(), timeout=15)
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
                response = requests.post(url, data=payload, files=files, proxies=self._proxies(), timeout=25)
                return response.json().get("ok", False)
        except Exception as e:
            print(f"❌ Telegram 图片发送异常: {e}")
            return False

    def send_renewal_result(self, status, old_time, new_time=None, run_time=None, reason=None):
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
            message += "💡 提示: 当前处于续期冷却窗口期或尚未到期\n"
        else:
            message += "📊 续期结果: <b>❌ 失败</b>\n"
            message += f"🕛 旧到期: <code>{old_time}</code>\n"
            if new_time:
                message += f"🕡 当前到期: <code>{new_time}</code>\n"
            if reason:
                message += f"📝 原因: <code>{reason}</code>\n"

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
                    'input[name="cf-turnstile-response"], input[id$="_response"]'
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

    print("❌ Cloudflare 整页验证超时。")
    return False

async def solve_modal_turnstile(page, timeout=45, no_frame_wait=10, strict=True):
    print("🛡️ 正在检测 Turnstile 验证...")
    start = asyncio.get_event_loop().time()
    last_click = 0
    clicks = 0
    no_frame_seconds = 0
    saw_frame = False

    while asyncio.get_event_loop().time() - start < timeout:
        if await _get_turnstile_token(page):
            print("✅ Turnstile 验证通过（已获取 Token）！")
            return True

        frames = await _find_visible_cf_frames(page)
        if not frames:
            no_frame_seconds += 1
            if not saw_frame and no_frame_seconds >= no_frame_wait and clicks == 0:
                print("ℹ️ 未检测到 Turnstile 验证框，无需验证。")
                return True
            await asyncio.sleep(1)
            continue

        saw_frame = True
        no_frame_seconds = 0

        if clicks > 0 and (asyncio.get_event_loop().time() - last_click > 4) and not await _cf_checkbox_visible(page):
            await asyncio.sleep(2)
            if not await _cf_checkbox_visible(page) and await _get_turnstile_token(page):
                print("✅ Turnstile 复选框已消失且 Token 有效，验证通过！")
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
        print("✅ Turnstile 验证通过（已获取 Token）！")
        return True

    msg = "❌ Turnstile 验证失败：未获取到有效 Token。"
    print(msg)
    if strict:
        raise RuntimeError(msg)
    return False

# =====================================================================
#                reCAPTCHA v2 音频挑战兜底模块
# =====================================================================

def _transcribe_audio_bytes(audio_bytes):
    proxies = {"http": REQUESTS_PROXY, "https": REQUESTS_PROXY} if REQUESTS_PROXY else None
    if OPENAI_API_KEY:
        try:
            resp = requests.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
                files={"file": ("challenge.mp3", audio_bytes, "audio/mpeg")},
                data={"model": "whisper-1"},
                proxies=proxies,
                timeout=30,
            )
            if resp.status_code == 200:
                text = (resp.json().get("text") or "").strip()
                if text:
                    return text
        except Exception as e:
            print(f"⚠️ Whisper 转写异常: {e}")

    try:
        import speech_recognition as sr
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
            tmp.write(audio_bytes)
            mp3_path = tmp.name
        wav_path = mp3_path + ".wav"
        try:
            proc = subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", mp3_path, "-ar", "16000", "-ac", "1", wav_path],
                capture_output=True,
                timeout=20,
            )
            target = wav_path if proc.returncode == 0 and os.path.exists(wav_path) else mp3_path
            recognizer = sr.Recognizer()
            with sr.AudioFile(target) as source:
                audio_data = recognizer.record(source)
            for lang in ("ko-KR", "en-US"):
                try:
                    txt = (recognizer.recognize_google(audio_data, language=lang) or "").strip()
                    if txt:
                        return txt
                except Exception:
                    continue
        finally:
            for p in (mp3_path, wav_path):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass
    except Exception as e:
        print(f"⚠️ 本地语音识别不可用或失败: {e}")

    return ""

async def _find_recaptcha_bframe(page):
    for frame in page.frames:
        if frame.is_detached():
            continue
        url = frame.url or ""
        if "google.com/recaptcha/api2/bframe" in url or "recaptcha.net/recaptcha/api2/bframe" in url:
            return frame
    return None

async def _download_audio_via_context_or_requests(page, audio_url):
    try:
        data_url = await page.evaluate(
            """
            async (url) => {
                const res = await fetch(url, { credentials: 'include' });
                if (!res.ok) return '';
                const buf = await res.arrayBuffer();
                const bytes = new Uint8Array(buf);
                let bin = '';
                for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
                return btoa(bin);
            }
            """,
            audio_url,
        )
        if data_url:
            raw = base64.b64decode(data_url)
            if len(raw) >= 500:
                return raw
    except Exception:
        pass

    proxies = {"http": REQUESTS_PROXY, "https": REQUESTS_PROXY} if REQUESTS_PROXY else None
    resp = requests.get(audio_url, proxies=proxies, timeout=25)
    if resp.status_code == 200 and len(resp.content) >= 500:
        return resp.content
    return b""

async def try_solve_recaptcha_audio(page, max_rounds=2):
    if "/auth/login" not in (page.url or ""):
        return True

    bframe = await _find_recaptcha_bframe(page)
    if not bframe:
        return False

    print("🎧 检测到 reCAPTCHA 挑战弹窗，尝试音频验证兜底...")
    for r in range(max_rounds):
        if "/auth/login" not in (page.url or ""):
            return True
        bframe = await _find_recaptcha_bframe(page)
        if not bframe or bframe.is_detached():
            return True

        try:
            audio_btn = bframe.locator("#recaptcha-audio-button, button[title*='audio'], button[aria-label*='audio']").first
            if await audio_btn.count() > 0 and await audio_btn.is_visible():
                print(f"🖱️ 点击音频挑战按钮（第 {r + 1} 轮）...")
                await audio_btn.click(timeout=5000)
                await asyncio.sleep(2.5)
        except Exception as e:
            if "/auth/login" not in (page.url or ""):
                return True
            print(f"⚠️ 切换音频挑战失败: {e}")

        if bframe.is_detached() or "/auth/login" not in (page.url or ""):
            return True

        try:
            body_txt = (await bframe.locator("body").inner_text(timeout=4000) or "").lower()
            if "try again later" in body_txt or "automated queries" in body_txt or "나중에 다시 시도" in body_txt:
                print("❌ reCAPTCHA 拒绝了自动化音频请求")
                return False
        except Exception:
            if bframe.is_detached() or "/auth/login" not in (page.url or ""):
                return True

        audio_url = ""
        try:
            dl_link = bframe.locator(".rc-audiochallenge-tdownload-link, a[href*='payload']").first
            if await dl_link.count() > 0:
                audio_url = await dl_link.get_attribute("href") or ""
            if not audio_url:
                audio_src = bframe.locator("audio#audio-source, audio source").first
                if await audio_src.count() > 0:
                    audio_url = await audio_src.get_attribute("src") or ""
        except Exception:
            pass

        if not audio_url:
            if bframe.is_detached() or "/auth/login" not in (page.url or ""):
                return True
            print("⚠️ 未能提取 reCAPTCHA 音频链接")
            return False

        try:
            audio_bytes = await _download_audio_via_context_or_requests(page, audio_url)
            if not audio_bytes:
                print("⚠️ 下载音频失败")
                return False

            transcript = _transcribe_audio_bytes(audio_bytes)
            print(f"📝 音频转写结果: {transcript!r}")
            if not transcript:
                return False

            if bframe.is_detached() or "/auth/login" not in (page.url or ""):
                return True

            resp_input = bframe.locator("#audio-response, input[name='audio-response']").first
            await resp_input.fill(transcript.strip(), timeout=5000)
            verify_btn = bframe.locator("#recaptcha-verify-button, button[type='submit']").first
            await verify_btn.click(timeout=5000)
            await asyncio.sleep(3)

            if "/auth/login" not in (page.url or ""):
                print("✅ reCAPTCHA 音频验证通过，已离开登录页！")
                return True
        except Exception as e:
            if bframe.is_detached() or "/auth/login" not in (page.url or ""):
                return True
            print(f"⚠️ 提交音频答案异常: {e}")

    return "/auth/login" not in (page.url or "")

def parse_expiry_dt(expiry_str):
    if not expiry_str:
        return None
    normalized = re.sub(r"\s+", " ", expiry_str.strip())
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(normalized, fmt)
        except ValueError:
            continue
    return None

async def extract_expiry_time(page):
    try:
        body_text = await page.locator("body").inner_text(timeout=10000)
        m = re.search(r"유통기한\s*(\d{4}-\d{2}-\d{2}\s*\d{2}:\d{2}(?::\d{2})?)", body_text)
        if m:
            return re.sub(r"\s+", " ", m.group(1).strip())
        body_html = await page.content()
        m = re.search(r"유통기한\s*(\d{4}-\d{2}-\d{2}\s*\d{2}:\d{2}(?::\d{2})?)", body_html)
        if m:
            return re.sub(r"\s+", " ", m.group(1).strip())
    except Exception:
        pass
    return None

async def is_in_cooldown_window(page):
    try:
        body_text = await page.locator("body").inner_text(timeout=5000)
        return bool(re.search(r"(후에\s*연장할\s*수\s*있어요|후에\s*연장할수있어요|연장\s*쿨타임|연장\s*가능\s*시간)", body_text))
    except Exception:
        return False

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
        self.failure_reason = None

    def _fail(self, reason):
        self.renewal_status = "Failed"
        self.failure_reason = reason
        print(f"❌ 续期失败: {reason}")

    async def run(self):
        print("🚀 开始 Weirdhost 自动续期流程...")

        if not self.email or not self.password:
            self._fail("未设置 WEIRDHOST_EMAIL 或 WEIRDHOST_PASSWORD 环境变量")
            self.generate_report_file()
            self.push_telegram_notifications()
            return False

        async with async_playwright() as p:
            proxy_config = {"server": BROWSER_PROXY} if BROWSER_PROXY else None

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
                    if not await handle_cloudflare(page, timeout=90):
                        await page.screenshot(path="cf_login_timeout.png", full_page=True)
                        raise RuntimeError("登录页 Cloudflare 整页验证失败")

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

                    try:
                        await solve_modal_turnstile(page, timeout=45, no_frame_wait=10, strict=True)
                    except Exception:
                        await page.screenshot(path="login_turnstile_failed.png", full_page=True)
                        raise

                    print("🖱️ 点击登录按钮...")
                    login_btn = page.locator('button:has-text("로그인"), button[type="submit"]').first
                    await login_btn.click(timeout=10000)

                    start_wait = asyncio.get_event_loop().time()
                    left_login_page = False
                    audio_tried = False
                    while asyncio.get_event_loop().time() - start_wait < 65:
                        if await _has_interstitial_iframe(page) or await _is_security_check_page(page):
                            if not await handle_cloudflare(page, timeout=25):
                                break
                        current_url = page.url or ""
                        if "/auth/login" not in current_url:
                            left_login_page = True
                            break
                        if not audio_tried and (asyncio.get_event_loop().time() - start_wait) >= 5:
                            audio_tried = True
                            await page.screenshot(path="recaptcha_before_audio.png", full_page=True)
                            if await try_solve_recaptcha_audio(page):
                                await asyncio.sleep(2)
                                if "/auth/login" not in (page.url or ""):
                                    left_login_page = True
                                    break
                        await asyncio.sleep(1)

                    if not left_login_page:
                        await page.screenshot(path="login_stuck.png", full_page=True)
                        raise RuntimeError("登录后仍停留在登录页面（reCAPTCHA 音频兜底未通过），停止续期")

                    if await page.locator('input[type="password"]:visible').count() > 0:
                        await page.screenshot(path="login_form_still_visible.png", full_page=True)
                        raise RuntimeError("登录后密码框仍可见，账号未成功登录")

                    print(f"✅ 登录成功，当前 URL: {page.url}")

                await perform_login()

                print(f"🌐 正在跳转到服务器控制面板: {SERVER_DETAIL_URL}")
                await page.goto(SERVER_DETAIL_URL, wait_until="domcontentloaded", timeout=60000)
                if not await handle_cloudflare(page, timeout=90):
                    await page.screenshot(path="cf_panel_timeout.png", full_page=True)
                    raise RuntimeError("跳转服务器控制面板时 Cloudflare 验证失败")
                await asyncio.sleep(2)

                if "/auth/login" in (page.url or "") or await page.locator('input[type="password"]:visible').count() > 0:
                    await page.screenshot(path="panel_redirected_login.png", full_page=True)
                    raise RuntimeError("访问服务器控制面板时停留在登录页，停止续期")

                print("⏳ 正在等待 React 异步加载控制面板数据...")
                try:
                    await page.locator("text=유통기한").wait_for(state="visible", timeout=25000)
                except Exception as e:
                    await page.screenshot(path="weirdhost_debug.png", full_page=True)
                    raise RuntimeError(f"等待到期时间文本超时: {e}")

                print("✅ 服务器面板数据已成功渲染加载！")

                self.old_expiry_time = await extract_expiry_time(page)
                old_dt = parse_expiry_dt(self.old_expiry_time)
                print(f"📅 续期前到期时间: {self.old_expiry_time}")
                if not old_dt:
                    await page.screenshot(path="old_expiry_missing.png", full_page=True)
                    raise RuntimeError("无法读取或解析续期前的到期时间")

                if await is_in_cooldown_window(page):
                    print("ℹ️ 当前处于续期冷却窗口期，暂不可续期")
                    self.renewal_status = "Unexpired"
                    await page.screenshot(path="weirdhost_unexpired.png", full_page=True)
                    self.generate_report_file()
                    self.push_telegram_notifications()
                    return True

                print("📄 正在寻找 '연장하기' 按钮...")
                renew_btn = page.locator('button:has-text("연장하기"):visible, a:has-text("연장하기"):visible').first
                try:
                    await renew_btn.wait_for(state="visible", timeout=6000)
                except Exception:
                    pass

                if await renew_btn.count() == 0 or not await renew_btn.is_visible() or await renew_btn.is_disabled():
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

                try:
                    await solve_modal_turnstile(page, timeout=35, no_frame_wait=8, strict=True)
                except Exception:
                    await page.screenshot(path="renew_turnstile_failed.png", full_page=True)
                    raise

                # 若存在弹窗则点确认；若为原地提交（연장 중...）则直接等待处理完成
                dialog = page.locator('[role="dialog"]:visible').last
                if await dialog.count() > 0:
                    confirm_btn = dialog.locator(
                        'button:has-text("확인"):visible, '
                        'button:has-text("연장"):visible, '
                        'button:has-text("Confirm"):visible, '
                        'button[type="submit"]:visible'
                    ).first
                    if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                        confirm_text = (await confirm_btn.inner_text() or "").strip()
                        print(f"🖱️ 确认点击弹窗按钮: {confirm_text!r}")
                        await confirm_btn.click(timeout=10000)
                        await asyncio.sleep(3)
                else:
                    print("ℹ️ 未检测到二次确认弹窗，按原地提交处理，等待 '연장 중...' 完成...")
                    wait_start = asyncio.get_event_loop().time()
                    while asyncio.get_event_loop().time() - wait_start < 20:
                        try:
                            txt = await page.locator("body").inner_text(timeout=3000)
                            if "연장 중" not in txt:
                                break
                        except Exception:
                            break
                        await asyncio.sleep(1.5)

                print("🔄 正在刷新页面重新加载服务器数据...")
                await page.reload(wait_until="domcontentloaded", timeout=60000)
                if not await handle_cloudflare(page, timeout=90):
                    await page.screenshot(path="cf_reload_timeout.png", full_page=True)
                    raise RuntimeError("刷新页面时 Cloudflare 验证失败")

                if "/auth/login" in (page.url or ""):
                    await page.screenshot(path="reload_redirected_login.png", full_page=True)
                    raise RuntimeError("刷新后被重定向回登录页")

                try:
                    await page.locator("text=유통기한").wait_for(state="visible", timeout=25000)
                except Exception as e:
                    await page.screenshot(path="reload_data_timeout.png", full_page=True)
                    raise RuntimeError(f"刷新后等待服务器数据加载超时: {e}")

                await asyncio.sleep(2)

                self.new_expiry_time = await extract_expiry_time(page)
                new_dt = parse_expiry_dt(self.new_expiry_time)
                print(f"📅 续期后到期时间: {self.new_expiry_time}")

                if not new_dt:
                    await page.screenshot(path="new_expiry_missing.png", full_page=True)
                    raise RuntimeError("无法读取或解析续期后的到期时间")

                if new_dt > old_dt:
                    print(f"🎉 续期验证通过！{self.old_expiry_time} -> {self.new_expiry_time}")
                    self.renewal_status = "Success"
                    await page.screenshot(path="weirdhost_success_tg.png", full_page=True)
                else:
                    await page.screenshot(path="weirdhost_failed.png", full_page=True)
                    raise RuntimeError(f"到期时间未晚于原时间（旧: {self.old_expiry_time}, 新: {self.new_expiry_time}）")

                self.generate_report_file()
                self.push_telegram_notifications()
                return True

            except Exception as e:
                self._fail(str(e))
                try:
                    await page.screenshot(path="weirdhost_error.png", full_page=True)
                except Exception:
                    pass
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
                if self.failure_reason:
                    content += f"📝失败原因: `{self.failure_reason}`<br>\n"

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
            reason=self.failure_reason,
        )

        if self.renewal_status == "Success" and os.path.exists("weirdhost_success_tg.png"):
            self.telegram.send_photo("weirdhost_success_tg.png", caption=f"Weirdhost 续期成功截图\n{current_time}")
        elif self.renewal_status == "Unexpired" and os.path.exists("weirdhost_unexpired.png"):
            self.telegram.send_photo("weirdhost_unexpired.png", caption=f"Weirdhost 冷却/未到期截图\n{current_time}")
        elif self.renewal_status == "Failed":
            for img_name in ("weirdhost_failed.png", "renew_dialog_missing.png", "renew_confirm_missing.png", "login_stuck.png", "recaptcha_before_audio.png", "weirdhost_error.png"):
                if os.path.exists(img_name):
                    self.telegram.send_photo(img_name, caption=f"Weirdhost 续期失败截图 ({img_name})\n{current_time}")
                    break

if __name__ == "__main__":
    asyncio.run(WeirdhostAutomation().run())
