"""Browser callbacks via an existing Chrome CDP session."""

import asyncio
import json
import hashlib
from contextvars import ContextVar
from pathlib import Path
import time
import logging

logger = logging.getLogger("conduit")
CALLBACK_TIMEOUT_SECONDS = 30
ACTION_TIMEOUT_MS = 3000
CHATGPT_INSERT_TIMEOUT_MS = 10000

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



# Keep the original document, editor and form by reference, without marking the DOM.
_SCREEN = """({url, selector, stop, buttons}) => {
    const doc = document;
    let editor, form, sendButton, bounds;
    const visible = css => [...doc.querySelectorAll(css)].filter(el =>
        [...el.getClientRects()].some(r => r.width && r.height) &&
        getComputedStyle(el).visibility === 'visible');
    return phase => {
        if (window !== top || document !== doc || location.href !== url)
            throw Error('target changed');
        const stops = visible(stop);
        if (stops.length > 1) throw Error('multiple stop buttons');
        if (phase === 'busy') return stops.length === 1;
        if (stops.length) throw Error('ChatGPT no longer ready');
        const matches = visible(selector);
        if (matches.length > 1) throw Error('multiple visible editors');
        const el = matches[0];
        const editable = el?.isContentEditable && !el.matches('[aria-readonly="true"]') &&
            !el.closest('[aria-disabled="true"],[inert]');
        if (phase === 'discover' && !editable) return false;
        if (!editable) throw Error('editor unavailable');
        if (!editor && phase === 'discover') {
            editor = el;
            form = el.closest('form');
        }
        if (editor !== el || !form || form !== el.closest('form'))
            throw Error('composer changed');
        if (phase === 'discover') return true;
        if (phase === 'focus') {
            editor.focus();
            return doc.activeElement === editor && doc.hasFocus();
        }
        if (phase === 'pre_insert' && !doc.hasFocus()) return 'active_element';
        if (phase === 'send' || phase === 'click') {
            const unavailable = reason => phase === 'send' ? reason : false;
            const candidates = [...new Set(buttons.flatMap(css => [...doc.querySelectorAll(css)]))];
            if (!candidates.length) return unavailable('absent');
            if (candidates.length !== 1) return unavailable('ambiguous');
            const button = candidates[0];
            if (button.form !== form) return unavailable('wrong_form');
            if (button.matches(':disabled') || button.closest('[aria-disabled="true"],[inert]'))
                return unavailable('disabled');
            if (getComputedStyle(button).visibility !== 'visible') return unavailable('visibility');
            const {x, y, width, height} = button.getBoundingClientRect();
            if (!width || !height || ![...button.getClientRects()].some(r => r.width && r.height))
                return unavailable('geometry');
            if (!button.contains(doc.elementFromPoint(x + width / 2, y + height / 2)))
                return unavailable('hit_test');
            const rect = [x, y, width, height];
            if (phase === 'send') {
                sendButton = button;
                bounds = rect;
                return true;
            }
            if (button !== sendButton || !rect.every((v, i) => v === bounds[i])) return false;
            sendButton = null;
            button.click();
            return true;
        }
        return (""" + _CHATGPT_EMPTY + """)(editor, {selector, focused: phase === 'pre_insert'});
    };
}"""


def _chatgpt_budget(name, deadline, limit):
    cap = CHATGPT_INSERT_TIMEOUT_MS if name == "Input.insertText" else ACTION_TIMEOUT_MS
    ms = min(cap, int((min(deadline, limit) - time.monotonic()) * 1000))
    if ms <= 0:
        raise TimeoutError("ChatGPT callback phase deadline exceeded")
    return ms


def _bounded_calls(page, budget, identity):
    def bounded(name, operation, *args):
        start = time.monotonic()
        fmt = "CALLBACK OP job_id=%s %s op=%s event=%s elapsed_ms=%d"
        fields = (CALLBACK_JOB_ID.get(), identity, name)
        event = "error"
        try:
            timeout_ms = budget(name)
            logger.info(fmt + " timeout_ms=%d", *fields, "begin", 0, timeout_ms)
            result = page._sync(asyncio.wait_for(operation(*args), timeout_ms / 1000))
            budget(name)
            event = "end"
            return result
        finally:
            logger.info(fmt, *fields, event, int((time.monotonic() - start) * 1000))

    return bounded


def _root_screen(page, options, remaining_ms, bounded=None):
    if bounded is None:
        bounded = _bounded_calls(page, lambda _: remaining_ms(), "root")
    session = bounded("cdp.session", page.context._impl_obj.new_cdp_session, page._impl_obj)
    def send(method, params=None, label=None):
        return bounded(label or method, session.send, method, params or {})

    url = options["url"]
    def identity():
        target = send("Target.getTargetInfo")["targetInfo"]
        frame = send("Page.getFrameTree")["frameTree"]["frame"]
        if (target["type"] != "page" or target["url"] != url or frame["url"] != url
                or frame.get("parentId") or target["targetId"] != frame["id"]
                or not frame["loaderId"]):
            raise RuntimeError("root target mismatch")
        return frame["id"], frame["loaderId"]

    root = identity()
    contexts = []
    invalid = False
    def created(event):
        context = event["context"]
        aux = context.get("auxData", {})
        if aux.get("frameId") == root[0] and aux.get("isDefault") is True:
            contexts.append(context)
    def destroyed(event):
        nonlocal invalid
        if not event or any(c["id"] == event.get("executionContextId") for c in contexts):
            invalid = True

    session.on("Runtime.executionContextCreated", created)
    session.on("Runtime.executionContextDestroyed", destroyed)
    session.on("Runtime.executionContextsCleared", lambda *_: destroyed(None))
    send("Runtime.enable")
    def validate():
        if invalid or len(contexts) != 1 or not contexts[0].get("uniqueId"):
            raise RuntimeError("root execution context uncertain")

    validate()
    response = send("Runtime.evaluate", {
        "expression": f"({_SCREEN})({json.dumps(options)})",
        "uniqueContextId": contexts[0]["uniqueId"], "timeout": remaining_ms(),
    })
    if response.get("exceptionDetails") or response["result"]["type"] != "function":
        raise RuntimeError("root screen unavailable")
    handle = response["result"]["objectId"]

    insert_ready = False
    def check(phase, text=None):
        nonlocal insert_ready
        # No CDP round trips between the focused guard and the one-shot input.
        allowed, insert_ready = insert_ready, False
        if phase == "insert":
            validate()
            if not allowed:
                raise RuntimeError("missing pre-insert guard")
            return send("Input.insertText", {"text": text})
        if identity() != root:
            raise RuntimeError("root frame changed")
        validate()
        # objectId binds every invocation to the original default context.
        result = send("Runtime.callFunctionOn", {
            "objectId": handle, "functionDeclaration": "function(p){return this(p)}",
            "arguments": [{"value": phase}], "returnByValue": True,
        }, label="root." + phase)
        validate()
        if result.get("exceptionDetails") or "value" not in result["result"]:
            raise RuntimeError("root guard failed")
        value = result["result"]["value"]
        insert_ready = phase == "pre_insert" and value == "ok"
        return value
    return check



def _visible(page, selectors, call=None, label="stop"):
    for selector in selectors:
        locator = page.locator(selector)
        count = call(label + ".count", locator, "count") if call else locator.count()
        matches = []
        for i in range(count):
            item = locator.nth(i)
            visible = call(label + ".visible", item, "is_visible") if call else item.is_visible()
            if visible:
                matches.append(item)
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
        def verify_target():
            matches = [p for c in browser.contexts for p in c.pages if p.url == target_url]
            if matches != [page] or page.url != target_url:
                raise RuntimeError("registered target changed")

        if provider == "chatgpt":
            verify_target()
        page.set_default_timeout(ACTION_TIMEOUT_MS)
        remaining_ms()  # Bring-to-front has no timeout argument; check the deadline first.
        page.bring_to_front()
        log_stage("target")

        if provider == "chatgpt":
            limit = deadline
            identity = next(f"ctx={i} page={c.pages.index(page)}"
                            for i, c in enumerate(browser.contexts) if page in c.pages)

            def budget(name=None):
                return _chatgpt_budget(name, deadline, limit)

            bounded = _bounded_calls(page, budget, identity)
            selector = COMPOSER_SELECTORS[0]
            options = dict(url=target_url, selector=selector, stop=STOP_BUTTON_SELECTORS[0],
                           buttons=SEND_BUTTON_SELECTORS)
            screen = _root_screen(page, options, budget, bounded)

            def guard(phase):
                verify_target()
                return screen(phase)

            def busy():
                result = guard("busy")
                if type(result) is not bool:
                    raise RuntimeError("unknown readiness")
                return result

            limit = min(deadline, time.monotonic() + READY_TIMEOUT_SECONDS)
            while busy():
                bounded("ready.wait", page._impl_obj.wait_for_timeout, min(500, budget()))
            verify_target()
            budget()
            limit = deadline
        log_stage("ready")

        if provider == "claude":
            composer = _visible(page, ("[contenteditable='true'].tiptap[role='textbox']",))
            if composer is None:
                raise RuntimeError("composer not found")
        else:
            wait_started = time.monotonic()
            limit = min(deadline, wait_started + 5)
            while True:
                discovered = guard("discover")
                if discovered is True:
                    break
                if discovered is not False:
                    raise RuntimeError("composer not found in root context")
                bounded("composer.wait", page._impl_obj.wait_for_timeout, min(250, budget()))
            limit = deadline
            if busy():
                raise RuntimeError("ChatGPT no longer ready")
        log_stage("composer")
        def check_empty(focused):
            if provider == "claude":
                empty = not (composer.inner_text() or "").strip()
            else:
                phase = "pre_insert" if focused else "initial"
                reason = "evaluation_error"
                try:
                    result = guard(phase)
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
            if provider == "chatgpt":
                if guard("focus") is not True:
                    raise RuntimeError("composer focus failed")
            else:
                composer.focus(timeout=remaining_ms())
            focus_result = "pass"
        finally:
            if provider == "chatgpt":
                logger.info("CALLBACK FOCUS job_id=%s result=%s", CALLBACK_JOB_ID.get(), focus_result)
        if provider == "chatgpt":
            check_empty(True)
            verify_target()
            screen("insert", message)
        else:
            page.keyboard.insert_text(message)
        log_stage("inserted")
        if provider == "claude":
            send_button = _visible(page, ("button[data-testid='chat-input-send']",))
            if send_button is None or not send_button.is_enabled():
                raise RuntimeError("send button unavailable")
            send_button.click(timeout=remaining_ms())
        else:
            started = time.monotonic()
            limit = min(deadline, started + 1)
            transient = ("absent", "disabled", "geometry", "visibility", "hit_test")
            reason = "guard_error"
            try:
                while True:
                    reason = "guard_error"
                    result = guard("send")
                    if result is True:
                        reason = "ready"
                        break
                    reason = result if result in transient + ("ambiguous", "wrong_form") else "invalid_result"
                    if reason not in transient:
                        raise RuntimeError("send button unavailable")
                    logger.info("CALLBACK SEND job_id=%s retry=%s", CALLBACK_JOB_ID.get(), reason)
                    bounded("send.wait", asyncio.sleep, 0.05)
            finally:
                logger.info("CALLBACK SEND job_id=%s reason=%s elapsed_ms=%d",
                            CALLBACK_JOB_ID.get(), reason, int((time.monotonic() - started) * 1000))
            limit = deadline
            if guard("click") is not True:
                raise RuntimeError("send target changed")
        log_stage("clicked")
