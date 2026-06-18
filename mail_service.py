import asyncio
import logging
import os
import time
import random
import re
from typing import Dict, List, Optional
from urllib.parse import quote

from playwright.async_api import (
    async_playwright,
    TimeoutError as PlaywrightTimeoutError,
)

try:
    from playwright_stealth import Stealth

    HAS_STEALTH_CLASS = True
except ImportError:
    try:
        from playwright_stealth import stealth_async

        HAS_STEALTH_CLASS = False
    except ImportError:
        HAS_STEALTH_CLASS = None


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("TempMailService")


class CaptchaRequired(RuntimeError):
    """Raised when a human verification step blocks automation."""


class TempMailService:
    def __init__(self) -> None:
        self.playwright = None
        self.context = None
        self.page = None
        self.base_url = os.getenv("TEMPMAIL_BASE_URL", "https://tempail.com/ua/")
        self.headless = os.getenv("HEADLESS", "false").lower() in {"1", "true", "yes"}
        self.manual_challenge_timeout = int(
            os.getenv("MANUAL_CHALLENGE_TIMEOUT", "180")
        )
        self._init_lock = asyncio.Lock()
        self._op_lock = asyncio.Lock()

    async def ensure_initialized(self) -> None:
        if self.page and not self.page.is_closed():
            return

        async with self._init_lock:
            if self.page and not self.page.is_closed():
                return
            await self._initialize()

    async def _initialize(self) -> None:
        max_retries = 3
        for attempt in range(max_retries):
            try:
                logger.info(
                    f"Starting browser (attempt {attempt + 1}/{max_retries})..."
                )

                if self.playwright:
                    try:
                        await self.playwright.stop()
                    except Exception:
                        pass
                    self.playwright = None

                self.playwright = await async_playwright().start()

                is_docker = os.path.exists("/.dockerenv")
                args = ["--no-sandbox", "--disable-dev-shm-usage"] if is_docker else []

                user_data_dir = os.getenv(
                    "TEMPMAIL_USER_DATA_DIR",
                    os.path.join(os.getcwd(), "user_data"),
                )
                os.makedirs(user_data_dir, exist_ok=True)

                try:
                    self.context = await self.playwright.chromium.launch_persistent_context(
                        user_data_dir=user_data_dir,
                        headless=self.headless,
                        args=args,
                        viewport={"width": 1366, "height": 768},
                        locale="uk-UA",
                        timezone_id="Europe/Kyiv",
                        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                    )
                except Exception as launch_err:
                    err_msg = str(launch_err)
                    if (
                        "TargetClosedError" in err_msg
                        or "Connection closed" in err_msg
                        or "Target page, context or browser has been closed" in err_msg
                    ):
                        logger.warning(
                            f"Got {launch_err}, trying non-persistent context as fallback..."
                        )
                        browser = await self.playwright.chromium.launch(
                            headless=self.headless, args=args
                        )
                        self.context = await browser.new_context(
                            viewport={"width": 1366, "height": 768},
                            locale="uk-UA",
                            timezone_id="Europe/Kyiv",
                            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                        )
                    else:
                        raise
                self.context.set_default_timeout(15_000)

                self.page = (
                    self.context.pages[0]
                    if self.context.pages
                    else await self.context.new_page()
                )
                try:
                    if HAS_STEALTH_CLASS is True:
                        await Stealth().apply_stealth_async(self.page)
                    elif HAS_STEALTH_CLASS is False:
                        await stealth_async(self.page)
                except Exception as e:
                    logger.warning("Could not apply stealth: %s", e)
                self.page.set_default_timeout(15_000)
                await self._navigate_to_base()
                return
            except Exception as e:
                logger.error(f"Initialization attempt {attempt + 1} failed: {e}")
                await self.close()
                if attempt == max_retries - 1:
                    raise
                await asyncio.sleep(2)

    async def _safe_goto(self, url: str) -> None:
        if not self.page or self.page.is_closed():
            raise RuntimeError("Browser page is not available")

        await self.page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        try:
            await self.page.wait_for_load_state("networkidle", timeout=10_000)
        except PlaywrightTimeoutError:
            pass

    async def _navigate_to_base(self) -> None:
        logger.info("Navigating to %s", self.base_url)
        await self._safe_goto(self.base_url)
        await self._wait_until_ready()

    async def _is_email_input_visible(self) -> bool:
        try:
            # First check with playwright visibility
            visible = await self.page.locator("#eposta_adres").first.is_visible(
                timeout=500
            )
            if visible:
                return True

            # If playwright thinks it's hidden, it might be because of Google Translate overlay
            # or some other overlapping element. Check existence and offset.
            exists = await self.page.evaluate("""
                () => {
                    const el = document.querySelector('#eposta_adres');
                    // Check if element exists and has size
                    return !!(el && (el.offsetWidth > 0 || el.offsetHeight > 0 || el.getClientRects().length > 0));
                }
            """)

            # If it exists but is not "visible" to playwright, it might be the captcha or translate widget
            # Let's also check if we're not stuck on a captcha page
            if exists:
                # Ensure we are not on a known challenge page
                content = (await self.page.content()).lower()
                if "verify you are human" in content or "cloudflare" in content:
                    return False
                return True

            return False
        except Exception:
            return False

    async def _read_current_email_unlocked(self) -> str:
        locator = self.page.locator("#eposta_adres").first
        if not await self._is_email_input_visible():
            return ""

        email = (await locator.get_attribute("value")) or ""
        if "@" in email:
            return email

        try:
            await self.page.wait_for_function(
                """
                () => {
                    const el = document.querySelector('#eposta_adres');
                    return Boolean(el && el.value && el.value.includes('@'));
                }
                """,
                timeout=30_000,
            )
            email = (await locator.get_attribute("value")) or ""
        except PlaywrightTimeoutError:
            pass

        return email if "@" in email else ""

    async def _detect_challenge(self) -> Optional[str]:
        try:
            if await self._is_email_input_visible():
                return None

            try:
                if await self.page.locator("#icerik").is_visible(timeout=500):
                    return None
            except Exception:
                pass

            all_frames = self.page.frames
            frame_urls = []
            for frame in all_frames:
                try:
                    url = frame.url.lower()
                    if (
                        "translate.google.com" not in url
                        and "translate_static" not in url
                    ):
                        frame_urls.append(url)
                except Exception:
                    continue

            # Get content excluding Google Translate elements if possible
            content = await self.page.evaluate("""
                () => {
                    const clone = document.documentElement.cloneNode(true);
                    const toRemove = clone.querySelectorAll('#google_translate_element, #goog-gt-tt, .skiptranslate, iframe[src*="translate.google.com"]');
                    toRemove.forEach(el => el.remove());
                    return clone.innerHTML.toLowerCase();
                }
            """)

            # Check for reCAPTCHA frame strictly
            # We look for the main recaptcha frame that is NOT hidden
            for frame in all_frames:
                u = frame.url.lower()
                if (
                    "google.com/recaptcha/api2/anchor" in u
                    and "translate.google.com" not in u
                ):
                    try:
                        # Check if the frame is actually visible and has size
                        el = await frame.frame_element()
                        is_visible = await el.is_visible()
                        if is_visible:
                            box = await el.bounding_box()
                            if box and box["width"] > 10 and box["height"] > 10:
                                # FINAL CHECK: If it's a real captcha, the body shouldn't have normal site elements
                                # We look for 'yenile-link' which is specific to tempail
                                if (
                                    "yenile-link" not in content
                                    and "contact" not in content
                                ):
                                    return "recaptcha"
                    except Exception:
                        continue
        except Exception:
            return None

        if (
            "automated queries" in content
            or "can't process your request right now" in content
        ):
            return "ip_block"

        if "turnstile" in content or any(
            ("turnstile" in url or "challenges.cloudflare.com" in url)
            and "translate.google.com" not in url
            for url in frame_urls
        ):
            return "cloudflare_turnstile"

        challenge_terms = (
            "verify you are human",
            "just a moment",
            "checking your browser",
            "cloudflare",
            "captcha",
        )
        # Only check these terms if we are NOT on a normal page
        if any(term in content for term in challenge_terms):
            # Final check to avoid false positives on normal pages
            if (
                not await self._is_email_input_visible()
                and "yenile-link" not in content
            ):
                return "security_challenge"

        return None

    async def _save_debug_screenshot(self, name: str = "tempmail_debug.png") -> None:
        try:
            await self.page.screenshot(path=name, full_page=True)
            logger.info("Saved debug screenshot to %s", name)
        except Exception:
            logger.exception("Could not save debug screenshot")

    async def _solve_cloudflare(self) -> bool:
        """Attempts to solve Cloudflare Turnstile if present."""
        try:
            for frame in self.page.frames:
                if "challenges.cloudflare.com" in frame.url or "turnstile" in frame.url:
                    logger.info("Cloudflare Turnstile detected in frame: %s", frame.url)
                    selectors = [
                        "#challenge-stage",
                        "input[type='checkbox']",
                        ".ctp-checkbox-label",
                        "#turnstile-wrapper",
                        "div#challenge-stage input",
                    ]
                    for selector in selectors:
                        try:
                            checkbox = frame.locator(selector).first
                            if await checkbox.is_visible(timeout=2000):
                                logger.info(
                                    "Clicking Turnstile checkbox using selector: %s",
                                    selector,
                                )
                                await asyncio.sleep(random.uniform(1, 2))

                                box = await checkbox.bounding_box()
                                frame_element = await frame.frame_element()
                                f_box = await frame_element.bounding_box()

                                if box and f_box:
                                    target_x = f_box["x"] + box["x"] + box["width"] / 2
                                    target_y = f_box["y"] + box["y"] + box["height"] / 2
                                    await self.page.mouse.move(
                                        target_x + random.uniform(-5, 5),
                                        target_y + random.uniform(-5, 5),
                                        steps=15,
                                    )
                                    await self.page.mouse.click(
                                        target_x,
                                        target_y,
                                        delay=random.randint(100, 300),
                                    )
                                else:
                                    await checkbox.click(delay=random.randint(150, 350))

                                await self.page.wait_for_timeout(
                                    random.randint(5000, 8000)
                                )
                                return True
                        except Exception:
                            continue
            return False
        except Exception as e:
            logger.debug("Error during Cloudflare solve: %s", e)
            return False

    async def _solve_recaptcha(self) -> bool:
        """Attempts to solve reCAPTCHA v2 if present."""
        try:
            for frame in self.page.frames:
                # Filter out Google Translate frames explicitly
                if "translate.google.com" in frame.url:
                    continue

                if "google.com/recaptcha/api2/anchor" in frame.url:
                    logger.info("reCAPTCHA anchor detected.")
                    checkbox = frame.locator("#recaptcha-anchor").first
                    if await checkbox.is_visible():
                        aria_checked = await checkbox.get_attribute("aria-checked")
                        logger.info("reCAPTCHA anchor aria-checked: %s", aria_checked)
                        if aria_checked == "true":
                            return True

                        logger.info("Clicking reCAPTCHA checkbox...")
                        await asyncio.sleep(random.uniform(1.5, 3))

                        box = await checkbox.bounding_box()
                        frame_element = await frame.frame_element()
                        f_box = await frame_element.bounding_box()

                        if box and f_box:
                            target_x = f_box["x"] + box["x"] + box["width"] / 2
                            target_y = f_box["y"] + box["y"] + box["height"] / 2

                            await self.page.mouse.move(
                                target_x + random.uniform(-100, 100),
                                target_y + random.uniform(-100, 100),
                                steps=20,
                            )
                            await self.page.mouse.move(
                                target_x + random.uniform(-10, 10),
                                target_y + random.uniform(-10, 10),
                                steps=30,
                            )
                            await asyncio.sleep(random.uniform(0.4, 0.8))

                            logger.info(
                                "Clicking reCAPTCHA using direct element click with offset..."
                            )
                            await checkbox.click(
                                position={
                                    "x": box["width"] / 2 + random.uniform(-2, 2),
                                    "y": box["height"] / 2 + random.uniform(-2, 2),
                                },
                                delay=random.randint(250, 550),
                            )
                        else:
                            await checkbox.click(delay=random.randint(300, 700))

                        await self.page.wait_for_timeout(random.randint(5000, 10000))

                        try:
                            aria_checked_after = await checkbox.get_attribute(
                                "aria-checked", timeout=1000
                            )
                            logger.info(
                                "reCAPTCHA anchor aria-checked after click: %s",
                                aria_checked_after,
                            )
                        except Exception:
                            pass

                        return True

            for frame in self.page.frames:
                if "translate.google.com" in frame.url:
                    continue

                if "google.com/recaptcha/api2/bframe" in frame.url:
                    logger.warning("reCAPTCHA image challenge detected (bframe).")

                    try:
                        audio_btn = frame.locator(
                            "button#recaptcha-audio-button, .rc-button-audio"
                        ).first
                        if await audio_btn.is_visible(timeout=2000):
                            logger.info(
                                "Clicking reCAPTCHA audio button as fallback..."
                            )
                            await audio_btn.click(delay=random.randint(200, 500))
                            await self.page.wait_for_timeout(3000)
                    except Exception:
                        pass

                    try:
                        bframe_el = await frame.frame_element()
                        if await bframe_el.is_visible():
                            logger.info("reCAPTCHA image challenge is visible.")
                            return False
                    except Exception:
                        pass

            return False
        except Exception as e:
            logger.debug("Error during reCAPTCHA solve: %s", e)
            return False

    async def _wait_until_ready(self) -> None:
        timeout_seconds = self.manual_challenge_timeout
        deadline = time.monotonic() + timeout_seconds
        last_challenge = None
        attempts_with_challenge = 0

        while time.monotonic() < deadline:
            email = await self._read_current_email_unlocked()
            if email:
                logger.info("Email field is ready")
                return

            challenge = await self._detect_challenge()
            if challenge:
                last_challenge = challenge
                attempts_with_challenge += 1
                await self._save_debug_screenshot(f"{challenge}.png")

                logger.warning(
                    "%s detected (attempt %d). Attempting automatic solve...",
                    challenge,
                    attempts_with_challenge,
                )

                if challenge == "cloudflare_turnstile":
                    await self._solve_cloudflare()
                elif challenge == "recaptcha":
                    await self._solve_recaptcha()
                elif challenge == "ip_block":
                    logger.error("IP Blocked. Cannot continue automatically.")
                    raise CaptchaRequired("IP Blocked by Google/Cloudflare")

                if attempts_with_challenge > 10:
                    logger.warning(
                        "Stuck on challenge for 10 attempts. Reloading page..."
                    )
                    await self.page.reload(wait_until="domcontentloaded")
                    await self.page.wait_for_timeout(5000)
                    attempts_with_challenge = 0

            await self.page.wait_for_timeout(3_000)

        await self._save_debug_screenshot("tempmail_not_ready.png")
        if last_challenge:
            raise CaptchaRequired(
                f"Timed out while waiting for verification: {last_challenge}"
            )
        raise TimeoutError("Email field did not become ready")

    async def get_current_email(self) -> str:
        async with self._op_lock:
            await self.ensure_initialized()
            if not await self._is_email_input_visible():
                await self._navigate_to_base()
            return await self._read_current_email_unlocked()

    async def get_inbox(self) -> List[Dict[str, str]]:
        async with self._op_lock:
            await self.ensure_initialized()
            await self._wait_until_ready()

            try:
                refresh_btn = self.page.locator(
                    ".yenile-link, a.yenile-link, a[href*='refresh'], button:has-text('Refresh')"
                ).first
                if await refresh_btn.is_visible(timeout=2_000):
                    logger.info("Clicking refresh button...")
                    await refresh_btn.click()
                    await self.page.wait_for_timeout(3_000)
            except Exception as e:
                logger.debug(f"Refresh button click failed: {e}")

            inbox_selectors = [
                "li.mail",
                ".mailler li",
                ".mail_list li",
                ".mail-list li",
                "ul li.mail",
                "ul.mail-list li",
                ".mailler a[href*='/mail']",
            ]
            inbox_elements = []

            for selector in inbox_selectors:
                elements = await self.page.query_selector_all(selector)
                if elements:
                    logger.info(
                        f"Found {len(elements)} elements with selector: {selector}"
                    )
                    inbox_elements = elements
                    break

            if not inbox_elements:
                all_links = await self.page.query_selector_all("a[href*='/mail']")
                if all_links:
                    logger.info(f"Found {len(all_links)} mail links via href pattern")
                    for link in all_links:
                        parent = await link.evaluate_handle(
                            "el => el.closest('li') || el"
                        )
                        if parent:
                            inbox_elements.append(parent)

            emails: List[Dict[str, str]] = []

            for item in inbox_elements:
                class_attr = (await item.get_attribute("class")) or ""
                if "baslik" in class_attr:
                    continue

                if await item.query_selector(".eposta-bekleniyor"):
                    continue

                link = await item.query_selector("a")
                if not link:
                    continue

                href = (await link.get_attribute("href")) or ""
                if "/mail" not in href:
                    continue

                msg_id = href.rstrip("/").split("/")[-1]

                text_content = await item.inner_text()
                lines = [
                    line.strip() for line in text_content.splitlines() if line.strip()
                ]

                sender = "Unknown"
                subject = "No Subject"
                time_str = ""

                from_elem = await item.query_selector(
                    ".gonderen, .from, .sender, .col-from"
                )
                subj_elem = await item.query_selector(".baslik, .subject, .col-subject")
                time_elem = await item.query_selector(".zaman, .time, .date, .col-time")

                if from_elem:
                    sender = (await from_elem.inner_text()).strip()
                elif len(lines) > 0:
                    sender = lines[0]

                if subj_elem:
                    subject = (await subj_elem.inner_text()).strip()
                    if not subject and len(lines) > 1:
                        subject = ""
                elif len(lines) > 1:
                    subject = lines[1]

                if time_elem:
                    time_str = (await time_elem.inner_text()).strip()
                elif len(lines) > 2:
                    time_str = lines[2]

                emails.append(
                    {
                        "id": msg_id,
                        "sender": sender,
                        "subject": subject,
                        "time": time_str,
                    }
                )

            return emails

    async def get_message_content(self, msg_id: str) -> Optional[Dict[str, str]]:
        async with self._op_lock:
            await self.ensure_initialized()

            safe_msg_id = quote(msg_id.strip().strip("/"), safe="")
            if not safe_msg_id:
                raise ValueError("msg_id is empty")

            if safe_msg_id.startswith("mail"):
                msg_url = f"{self.base_url.rstrip('/')}/{safe_msg_id}/"
            else:
                msg_url = f"{self.base_url.rstrip('/')}/mail/{safe_msg_id}/"

            logger.info("Opening message: %s", msg_url)
            await self._safe_goto(msg_url)
            await self._wait_until_ready()

            sender = "Unknown"
            subject = "No Subject"

            try:
                sender_elem = self.page.locator(".from_subject strong").first
                if await sender_elem.is_visible(timeout=2_000):
                    sender = (await sender_elem.inner_text()).strip()
            except Exception:
                logger.debug("Could not read sender", exc_info=True)

            try:
                subject_elem = self.page.locator(".from_subject p").first
                if await subject_elem.is_visible(timeout=2_000):
                    subject = (await subject_elem.inner_text()).strip()
            except Exception:
                logger.debug("Could not read subject", exc_info=True)

            body = ""
            try:
                await self.page.wait_for_selector("#icerik", timeout=15_000)
                raw_body = ((await self.page.inner_html("#icerik")) or "").strip()
                body = self._clean_html(raw_body)
            except PlaywrightTimeoutError:
                body = "Body not found"

            return {
                "id": msg_id,
                "sender": sender,
                "subject": subject,
                "timestamp": "",
                "body": body,
            }

    def _clean_html(self, html_content: str) -> str:
        if not html_content:
            return ""

        html_content = re.sub(
            r"<(script|style)\b[^>]*>.*?</\1>",
            "",
            html_content,
            flags=re.DOTALL | re.IGNORECASE,
        )

        html_content = re.sub(
            r"<iframe\b[^>]*>.*?</iframe>",
            "",
            html_content,
            flags=re.DOTALL | re.IGNORECASE,
        )

        html_content = re.sub(
            r"<div\s+id=[\"'](google_translate_element|goog-gt-tt)[\"'][^>]*>.*?</div>",
            "",
            html_content,
            flags=re.DOTALL | re.IGNORECASE,
        )

        html_content = re.sub(
            r"<form\s+id=[\"']goog-gt-votingForm[\"'][^>]*>.*?</form>",
            "",
            html_content,
            flags=re.DOTALL | re.IGNORECASE,
        )

        patterns = [
            r"<(div|span|button)\s+[^>]*class=[\"'][^\"']*(skiptranslate|VIpgJd-ZVi9od|VIpgJd-yAWNEb)[^\"']*[\"'][^>]*>.*?</\1>",
        ]

        for pattern in patterns:
            for _ in range(3):
                html_content = re.sub(
                    pattern, "", html_content, flags=re.DOTALL | re.IGNORECASE
                )

        html_content = re.sub(
            r"<svg\b[^>]*>.*?</svg>", "", html_content, flags=re.DOTALL | re.IGNORECASE
        )

        lines = [line for line in html_content.splitlines() if line.strip()]
        return "\n".join(lines).strip()

    async def refresh_email(self) -> str:
        async with self._op_lock:
            await self.ensure_initialized()

            old_email = await self._read_current_email_unlocked()
            logger.info("Refreshing email address (current: %s)...", old_email)

            # Спроба 1: Клік по кнопці "Змінити" (якщо вона є)
            try:
                # На tempail.com кнопка зміни часто має клас 'degistir-link' або подібний
                change_btn = self.page.locator(
                    ".degistir-link, a[href*='refresh'], .change-link, #degistir"
                ).first
                if await change_btn.is_visible(timeout=2000):
                    logger.info("Clicking change/refresh button on page...")
                    await change_btn.click()
                    await self.page.wait_for_load_state("networkidle", timeout=5000)
            except Exception as e:
                logger.debug("Clicking change button failed: %s", e)

            # Перевіримо чи вже змінився
            new_email = await self._read_current_email_unlocked()
            if new_email and new_email != old_email:
                logger.info("Email refreshed via button click: %s", new_email)
                return new_email

            # Спроба 2: Прямий перехід на /refresh/
            logger.info("Navigating to /refresh/ for guaranteed change...")
            await self._safe_goto(f"{self.base_url.rstrip('/')}/refresh/")

            # Якщо ми на /refresh/, сервер має перенаправити нас назад на головну з новим емейлом
            # Але іноді це не спрацьовує без очищення сесії

            await self._wait_until_ready()

            # Додаткова перевірка, щоб переконатися, що емейл дійсно змінився
            max_wait = 15
            start_time = time.monotonic()
            while time.monotonic() - start_time < max_wait:
                new_email = await self._read_current_email_unlocked()
                if new_email and new_email != old_email:
                    logger.info("Email refreshed successfully: %s", new_email)
                    return new_email

                # Check for "reCAPTCHA" or other challenges again
                challenge = await self._detect_challenge()
                if challenge:
                    logger.warning("Challenge detected during refresh: %s", challenge)
                    await self._wait_until_ready()

                # Якщо пройшло більше половини часу і емейл не змінився, спробуємо ще раз очистити куки
                if time.monotonic() - start_time > 7 and self.context:
                    logger.warning(
                        "Email still hasn't changed, trying to clear cookies and storage..."
                    )
                    await self.context.clear_cookies()
                    await self.page.evaluate(
                        "window.localStorage.clear(); window.sessionStorage.clear();"
                    )
                    await self._safe_goto(f"{self.base_url.rstrip('/')}/refresh/")
                    await self._wait_until_ready()

                await asyncio.sleep(1.5)

            final_email = await self._read_current_email_unlocked()
            if final_email == old_email:
                logger.error("Failed to refresh email: address remains the same.")
            else:
                logger.warning("Email changed after retries: %s", final_email)
            return final_email

    async def close(self) -> None:
        try:
            if self.context:
                await self.context.close()
            if self.playwright:
                await self.playwright.stop()
            logger.info("Browser closed")
        finally:
            self.context = None
            self.page = None
            self.playwright = None
