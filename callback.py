"""Browser callbacks via an existing Chrome CDP session."""

import time
import logging

logger = logging.getLogger("conduit")
CALLBACK_TIMEOUT_SECONDS = 30
ACTION_TIMEOUT_MS = 3000

from playwright.sync_api import sync_playwright


CDP_URL = "http://127.0.0.1:9222"
READY_TIMEOUT_SECONDS = 20
COMPOSER_SELECTORS = (
    "form div[contenteditable='true'][role='textbox']",
)
SEND_BUTTON_SELECTORS = (
    "form button[aria-label='送信']",
    "form button[type='submit']",
)
STOP_BUTTON_SELECTORS = ("form button[aria-label='停止']",)


def _visible(page, selectors):
    for selector in selectors:
        locator = page.locator(selector)
        matches = [locator.nth(i) for i in range(locator.count()) if locator.nth(i).is_visible()]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise RuntimeError(f"multiple visible elements: {selector}")
    return None


def notify_chatgpt(target_url: str, message: str, provider: str = "chatgpt") -> None:
    if provider not in ("chatgpt", "claude"):
        raise ValueError(f"unsupported browser provider: {provider}")
    started = time.monotonic()
    deadline = started + CALLBACK_TIMEOUT_SECONDS
    def remaining_ms():
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError("browser callback deadline exceeded")
        return min(remaining, ACTION_TIMEOUT_MS)

    try:
        _notify(target_url, message, provider, remaining_ms, deadline, lambda name: logger.info("CALLBACK STAGE stage=%s elapsed_ms=%d", name, int((time.monotonic() - started) * 1000)))
    finally:
        logger.info("CALLBACK STAGE stage=finished elapsed_ms=%d", int((time.monotonic() - started) * 1000))

def _notify(target_url, message, provider, remaining_ms, deadline, log_stage):
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(CDP_URL, timeout=remaining_ms())
        log_stage("connected")
        pages = [
            page
            for context in browser.contexts
            for page in context.pages
            if page.url.rstrip("/") == target_url.rstrip("/")
        ]
        if len(pages) != 1:
            raise RuntimeError(f"target chat count: {len(pages)}")
        page = pages[0]
        page.set_default_timeout(ACTION_TIMEOUT_MS)
        page.bring_to_front(timeout=remaining_ms())
        log_stage("target")

        if provider == "chatgpt":
            ready_deadline = min(deadline, time.monotonic() + READY_TIMEOUT_SECONDS)
            while _visible(page, STOP_BUTTON_SELECTORS) is not None:
                if time.monotonic() >= ready_deadline:
                    raise RuntimeError("ChatGPT ready timeout")
                page.wait_for_timeout(min(500, remaining_ms()))
        log_stage("ready")

        composer = _visible(page, ("[contenteditable='true'].tiptap[role='textbox']",)) if provider == "claude" else _visible(page, COMPOSER_SELECTORS)
        if composer is None:
            raise RuntimeError("composer not found")
        log_stage("composer")
        if (composer.inner_text() or "").strip():
            raise RuntimeError("composer is not empty")

        composer.focus(timeout=remaining_ms())
        page.keyboard.insert_text(message)
        log_stage("inserted")
        send_button = _visible(page, ("button[data-testid='chat-input-send']",)) if provider == "claude" else _visible(page, SEND_BUTTON_SELECTORS)
        if send_button is None or not send_button.is_enabled():
            raise RuntimeError("send button unavailable")
        send_button.click(timeout=remaining_ms())
        log_stage("clicked")
