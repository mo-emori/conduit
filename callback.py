"""Browser callbacks via an existing Chrome CDP session."""

import hashlib
from contextvars import ContextVar
from pathlib import Path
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


CALLBACK_JOB_ID = ContextVar("callback_job_id", default="-")
GUARD_VERSION = "E02-diag-1"
try:
    CALLBACK_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
except OSError:
    CALLBACK_SOURCE_SHA256 = "unavailable"

_GUARD_CODES = {
    "ok", "form", "editable", "active_element", "visible_editor", "tray_count",
    "tray_attribute", "tray_children", "tray_position", "files", "paragraph",
    "paragraph_attributes", "trailing_break", "paragraph_children", "separator",
    "widget", "widget_content",
}

_CHATGPT_EMPTY = """(editor, {selector, focused}) => {
    const form = editor.closest('form');
    if (!form) return 'form';
    if (!editor.isContentEditable) return 'editable';
    if (focused && document.activeElement !== editor) return 'active_element';
    const visible = [...document.querySelectorAll(selector)].filter(el =>
        el.getClientRects().length && getComputedStyle(el).visibility === 'visible');
    if (visible.length !== 1 || visible[0] !== editor) return 'visible_editor';

    const trays = form.querySelectorAll('[data-composer-attachments]');
    if (trays.length !== 1) return 'tray_count';
    if (trays[0].getAttribute('data-composer-attachments') !== '') return 'tray_attribute';
    if (trays[0].hasChildNodes()) return 'tray_children';
    if (!trays[0].nextElementSibling?.contains(editor)) return 'tray_position';
    if ([...form.querySelectorAll('input[type=file]')].some(input => input.files.length))
        return 'files';

    // Count all nodes, including hidden text and whitespace. Never mutate the editor.
    const only = el => el?.childNodes.length === 1 ? el.firstChild : null;
    const p = only(editor);
    if (p?.nodeName !== 'P') return 'paragraph';
    const marked = p.matches('p.placeholder[data-empty-paragraph="true"][data-placeholder]') &&
        p.getAttribute('data-placeholder').trim() && p.attributes.length === 3;
    if (!marked && p.attributes.length) return 'paragraph_attributes';
    const br = p.lastChild;
    if (br?.nodeName !== 'BR' || br.className !== 'ProseMirror-trailingBreak' ||
        br.attributes.length !== 1 || br.hasChildNodes()) return 'trailing_break';
    if (p.childNodes.length === 1) return 'ok';
    if (!marked || p.childNodes.length !== 3) return 'paragraph_children';

    const [widget, separator] = p.childNodes;
    if (separator.nodeName !== 'IMG' || separator.className !== 'ProseMirror-separator' ||
        separator.attributes.length !== 2 || separator.getAttribute('alt') !== '' ||
        separator.hasChildNodes()) return 'separator';
    if (widget.nodeName !== 'SPAN' || widget.attributes.length !== 5 ||
        !widget.matches('span.select-none.ProseMirror-widget[data-cumberbatch=""][inert=""][aria-hidden="true"][contenteditable="false"]'))
        return 'widget';
    const content = only(widget);
    const paragraph = only(content);
    const span = only(paragraph);
    return content?.nodeName === 'SPAN' && content.className === 'cumberbatch-content' &&
        content.attributes.length === 1 && paragraph?.nodeName === 'P' &&
        !paragraph.attributes.length && span?.nodeName === 'SPAN' &&
        !span.attributes.length && only(span)?.nodeType === Node.TEXT_NODE
        ? 'ok' : 'widget_content';
}"""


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
        remaining_ms()  # Bring-to-front has no timeout argument; check the deadline first.
        page.bring_to_front()
        log_stage("target")

        if provider == "chatgpt":
            ready_deadline = min(deadline, time.monotonic() + READY_TIMEOUT_SECONDS)
            while _visible(page, STOP_BUTTON_SELECTORS) is not None:
                if time.monotonic() >= ready_deadline:
                    raise RuntimeError("ChatGPT ready timeout")
                page.wait_for_timeout(min(500, remaining_ms()))
        log_stage("ready")

        if provider == "claude":
            composer = _visible(page, ("[contenteditable='true'].tiptap[role='textbox']",))
            if composer is None:
                raise RuntimeError("composer not found")
        else:
            wait_started = time.monotonic()
            composer_deadline = min(deadline, wait_started + 5)
            while True:
                selector = COMPOSER_SELECTORS[0]
                candidates = page.locator(selector)
                count = candidates.count()
                visible = [candidates.nth(i) for i in range(count) if candidates.nth(i).is_visible()]
                if len(visible) > 1:
                    raise RuntimeError(f"multiple visible elements: {selector}")
                editable = [item for item in visible if item.is_editable()]
                if editable:
                    composer = editable[0]
                    break
                if time.monotonic() >= composer_deadline:
                    state = page.evaluate("document.readyState")
                    raise RuntimeError(f"composer not found candidates={count} visible={len(visible)} editable={len(editable)} readyState={state} elapsed_ms={int((time.monotonic() - wait_started) * 1000)}")
                page.wait_for_timeout(min(250, remaining_ms(), max(1, int((composer_deadline - time.monotonic()) * 1000))))
            if _visible(page, STOP_BUTTON_SELECTORS) is not None:
                raise RuntimeError("ChatGPT no longer ready")
        log_stage("composer")
        def check_empty(focused):
            if provider == "claude":
                empty = not (composer.inner_text() or "").strip()
            else:
                phase = "pre_insert" if focused else "initial"
                reason = "evaluation_error"
                try:
                    result = composer.evaluate(
                        _CHATGPT_EMPTY, {"selector": selector, "focused": focused}, timeout=remaining_ms()
                    )
                    reason = result if isinstance(result, str) and result in _GUARD_CODES else "invalid_result"
                finally:
                    logger.info("CALLBACK GUARD job_id=%s phase=%s result=%s reason=%s",
                                CALLBACK_JOB_ID.get(), phase, "pass" if reason == "ok" else "fail", reason)
                empty = reason == "ok"
            if empty is not True:
                raise RuntimeError("composer is not empty")

        check_empty(False)
        focus_result = "fail"
        try:
            composer.focus(timeout=remaining_ms())
            focus_result = "pass"
        finally:
            if provider == "chatgpt":
                logger.info("CALLBACK FOCUS job_id=%s result=%s", CALLBACK_JOB_ID.get(), focus_result)
        if provider == "chatgpt":
            check_empty(True)
        page.keyboard.insert_text(message)
        log_stage("inserted")
        send_button = _visible(page, ("button[data-testid='chat-input-send']",)) if provider == "claude" else _visible(page, SEND_BUTTON_SELECTORS)
        if send_button is None or not send_button.is_enabled():
            raise RuntimeError("send button unavailable")
        send_button.click(timeout=remaining_ms())
        log_stage("clicked")
