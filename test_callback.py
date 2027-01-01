"""Focused browser selector safety tests."""
import asyncio
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch
from playwright.sync_api import Page, Locator, BrowserType, sync_playwright
from callback import CALLBACK_JOB_ID, _visible, _notify, COMPOSER_SELECTORS, _CHATGPT_EMPTY


def mock_driver(page):
    page._sync.side_effect = asyncio.run
    page._impl_obj = MagicMock()
    page._impl_obj.wait_for_timeout = AsyncMock()
    page.locator.side_effect = AssertionError("ChatGPT locator")


class ComposerDOMTests(unittest.TestCase):
    def test_empty_guard(self):
        br = '<br class="ProseMirror-trailingBreak">'
        widget = ('<span class="select-none ProseMirror-widget" data-cumberbatch="" inert '
                  'aria-hidden="true" contenteditable="false"><span class="cumberbatch-content">'
                  '<p><span>suggestion</span></p></span></span>')
        sep = '<img class="ProseMirror-separator" alt="">'
        suggestion = ('<p class="placeholder before:composer-placeholder" '
                      'data-empty-paragraph="true" data-placeholder="Ask">' + widget + sep + br + '</p>')
        with sync_playwright() as pw:
            chrome = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
            browser = pw.chromium.launch(executable_path=str(chrome) if chrome.exists() else None)
            page = browser.new_page()
            page.set_content('<form><input type=file><div data-composer-attachments></div>'
                             '<div><div role=textbox contenteditable=true></div></div></form>')
            editor = page.locator(COMPOSER_SELECTORS[0])
            args = dict(selector=COMPOSER_SELECTORS[0], focused=False)
            # Construct via DOM, since HTML parsing auto-closes nested paragraphs.
            for markup, expected, reason in [
                ('<p>' + br + '</p>', True, "ok"), (suggestion, True, "ok"),
                (suggestion.replace(widget, 'draft' + widget), False, "paragraph_children"),
                (suggestion.replace(widget, '<span hidden>draft</span>' + widget), False, "paragraph_children"),
                (suggestion.replace('data-cumberbatch', 'data-other'), False, "widget"),
                (suggestion.replace('data-cumberbatch=""', 'data-cumberbatch="x"'), False, "widget"),
                (suggestion.replace('inert', ''), False, "widget"),
                (suggestion.replace('aria-hidden="true"', 'aria-hidden="false"'), False, "widget"),
                (suggestion.replace('contenteditable="false"', ''), False, "widget"),
                (suggestion.replace('paragraph="true"', 'paragraph=""'), False, "paragraph_attributes"),
                (suggestion.replace('data-placeholder="Ask"', ''), False, "paragraph_attributes"),
                (suggestion.replace(sep, '<img>'), False, "separator"),
                (suggestion.replace('suggestion', '<img>'), False, "widget_content"),
                (suggestion + '<p></p>', False, "paragraph"), ('<p><svg></svg>' + br + '</p>', False, "paragraph_children"),
            ]:
                with self.subTest(markup=markup):
                    editor.evaluate("""(el, html) => {
                        el.innerHTML = html.includes('cumberbatch-content')
                            ? html.replace('<p>', '<span>').replace('</p>', '</span>') : html;
                        const nested = el.querySelector('.cumberbatch-content > span');
                        if (nested) {
                            const p = document.createElement('p');
                            p.append(...nested.childNodes);
                            nested.replaceWith(p);
                        }
                    }""", markup)
                    before = editor.inner_html()
                    result = editor.evaluate(_CHATGPT_EMPTY, args)
                    self.assertEqual(result, reason)
                    self.assertIs(result == "ok", expected)
                    self.assertEqual(editor.inner_html(), before)
            editor.evaluate("(el, html) => el.innerHTML = html", '<p>' + br + '</p>')
            from callback import _root_screen, SEND_BUTTON_SELECTORS, STOP_BUTTON_SELECTORS
            options = dict(url=page.url, selector=COMPOSER_SELECTORS[0],
                           stop=STOP_BUTTON_SELECTORS[0], buttons=SEND_BUTTON_SELECTORS)
            check = _root_screen(page, options, lambda: 3000)
            self.assertIs(check("discover"), True)
            self.assertEqual(check("initial"), "ok")
            self.assertIs(check("focus"), True)
            self.assertEqual(check("pre_insert"), "ok")
            self.assertEqual(check("send"), "absent")
            page.evaluate("""() => {
                const button = document.createElement('button');
                button.type = 'submit';
                button.textContent = 'Send';
                button.onclick = e => { e.preventDefault(); window.sent = true; };
                document.querySelector('form').append(button);
            }""")
            self.assertIs(check("send"), True)
            page.evaluate("document.querySelector('button').disabled = true")
            self.assertIs(check("click"), False)
            self.assertEqual(check("send"), "disabled")
            page.evaluate("document.querySelector('button').disabled = false")
            self.assertIs(check("send"), True)
            page.evaluate("document.querySelector('button').style.pointerEvents = 'none'")
            self.assertIs(check("click"), False)
            self.assertEqual(check("send"), "hit_test")
            page.evaluate("document.querySelector('button').style.pointerEvents = ''")
            button = page.locator("button").first
            for style, reason in (("visibility:hidden", "visibility"), ("display:none", "geometry")):
                button.evaluate("(b, style) => b.style.cssText = style", style)
                self.assertEqual(check("send"), reason)
            button.evaluate("b => b.after(b.cloneNode())")
            self.assertEqual(check("send"), "ambiguous")
            page.locator("button").last.evaluate("b => b.remove()")
            button.evaluate("b => b.setAttribute('form', 'missing')")
            self.assertEqual(check("send"), "wrong_form")
            button.evaluate("b => { b.removeAttribute('form'); b.style.cssText = ''; }")
            tray = page.locator('[data-composer-attachments]')
            tray.evaluate("el => el.append(document.createElement('div'))")
            self.assertEqual(editor.evaluate(_CHATGPT_EMPTY, args), "tray_children")
            self.assertEqual(check("initial"), "tray_children")
            tray.evaluate("el => el.replaceChildren()")
            page.locator('input').set_input_files(dict(name='test.txt', mimeType='text/plain', buffer=b'x'))
            self.assertEqual(editor.evaluate(_CHATGPT_EMPTY, args), "files")
            page.locator('input').set_input_files([])
            self.assertEqual(check("pre_insert"), "ok")
            check("insert", "sample")
            with self.assertRaisesRegex(RuntimeError, "pre-insert"):
                check("insert", "duplicate")
            self.assertEqual(editor.inner_text().strip(), "sample")
            self.assertIs(check("send"), True)
            self.assertIs(check("click"), True)
            self.assertTrue(page.evaluate("window.sent"))
            tray.evaluate("el => el.remove()")
            self.assertEqual(editor.evaluate(_CHATGPT_EMPTY, args), "tray_count")
            browser.close()


class CallbackSignatureTests(unittest.TestCase):
    def test_claude_playwright_signatures(self):
        page = create_autospec(Page, instance=True)
        page.url = "https://example.test/chat"
        locator = create_autospec(Locator, instance=True)
        locator.inner_text.return_value = ""
        locator.is_enabled.return_value = True
        browser_type = create_autospec(BrowserType, instance=True)
        browser_type.connect_over_cdp.return_value.contexts = [MagicMock(pages=[page])]
        with patch("callback.sync_playwright") as pw, patch("callback._visible", return_value=locator):
            pw.return_value.__enter__.return_value.chromium = browser_type
            _notify(page.url, "message", "claude", lambda: 1000, float("inf"), lambda _: None)
        page.bring_to_front.assert_called_once_with()
        locator.focus.assert_called_once_with(timeout=1000)
        locator.evaluate.assert_not_called()
        locator.inner_text.assert_called_once_with()
        page.keyboard.insert_text.assert_called_once_with("message")
        locator.click.assert_called_once_with(timeout=1000)


class SelectorTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(CALLBACK_JOB_ID.reset, CALLBACK_JOB_ID.set("job-42"))

    def test_late_ready_result(self):
        with patch("callback.sync_playwright") as pw, patch("callback.time") as clock:
            page = MagicMock(url="https://example.test/chat")
            pw.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value.contexts = [MagicMock(pages=[page])]
            mock_driver(page)
            page.evaluate.return_value = [True, page.url]
            clock.monotonic.return_value = 0
            def late_busy(phase):
                clock.monotonic.return_value = 21
                return False
            root = patch("callback._root_screen", return_value=late_busy)
            root.start()
            self.addCleanup(root.stop)
            stages = []
            with self.assertRaises(TimeoutError):
                _notify(page.url, "message", "chatgpt", lambda: 3000, 30, stages.append)
            self.assertNotIn("ready", stages)
            page.keyboard.insert_text.assert_not_called()

    def test_composer_wait_cases(self):
        for case in ("delayed", "absent", "ambiguous", "occupied", "changed", "focus", "invalid", "error"):
            with self.subTest(case=case):
                page = create_autospec(Page, instance=True)
                page.url = "https://example.test/chat"
                page.evaluate.return_value = [True, page.url]
                results = iter([False, True] if case == "delayed" else [True])
                def screen(phase, *args):
                    if phase == "discover":
                        if case == "ambiguous":
                            raise RuntimeError("multiple visible editors")
                        return case != "absent" and next(results)
                    if (phase, case) in (("focus", "focus"), ("initial", "error")):
                        raise RuntimeError("private")
                    return {"busy": False, "initial": {"occupied": "paragraph", "invalid": "private"}.get(case, "ok"),
                            "pre_insert": "files" if case == "changed" else "ok"}.get(phase, True)
                browser = MagicMock(contexts=[MagicMock(pages=[page])])
                playwright = MagicMock()
                playwright.chromium.connect_over_cdp.return_value = browser
                context = MagicMock()
                context.__enter__.return_value = playwright
                mock_driver(page)
                with patch("callback.logger.info") as info, patch("callback.sync_playwright", return_value=context), patch("callback._root_screen", return_value=MagicMock(side_effect=screen)) as root, patch("callback.time") as clock:
                    clock.monotonic.side_effect = (i / 20 for i in range(1000))
                    if case == "delayed":
                        _notify(page.url, "message", "chatgpt", lambda: 1000, 30, lambda _: None)
                        page._impl_obj.wait_for_timeout.assert_awaited()
                    else:
                        pattern = "private" if case in ("focus", "error") else "composer not found|multiple visible|composer is not empty"
                        with self.assertRaisesRegex(TimeoutError if case == "absent" else RuntimeError, "deadline" if case == "absent" else pattern):
                            _notify(page.url, "message", "chatgpt", lambda: 1000, 30, lambda _: None)
                        self.assertFalse(any(c.args[0] == "insert" for c in root.return_value.call_args_list))
                logs = [fmt % tuple(args) for (fmt, *args), _ in info.call_args_list if not fmt.startswith(("CALLBACK OP", "CALLBACK composer"))]
                expected = []
                if case not in ("absent", "ambiguous"):
                    reason = {"occupied": "paragraph", "invalid": "invalid_result", "error": "evaluation_error"}.get(case)
                    outcome = f"fail reason={reason}" if reason else "pass reason=ok"
                    expected.append("CALLBACK GUARD job_id=job-42 phase=initial result=" + outcome)
                    if not reason:
                        expected.append("CALLBACK FOCUS job_id=job-42 result=" + ("fail" if case == "focus" else "pass"))
                        if case != "focus":
                            outcome = "fail reason=files" if case == "changed" else "pass reason=ok"
                            expected.append("CALLBACK GUARD job_id=job-42 phase=pre_insert result=" + outcome)
                if case == "delayed":
                    self.assertRegex(logs.pop(), r"^CALLBACK SEND job_id=job-42 reason=ready elapsed_ms=\d+$")
                self.assertEqual(logs, expected)

    def test_chatgpt_selector_is_specific(self):
        self.assertEqual(COMPOSER_SELECTORS, ("form div[contenteditable='true'][role='textbox']",))

    def test_visible_rejects_ambiguity(self):
        page = MagicMock()
        locator = page.locator.return_value
        locator.count.return_value = 2
        locator.nth.return_value.is_visible.return_value = True
        with self.assertRaisesRegex(RuntimeError, "multiple visible elements"):
            _visible(page, COMPOSER_SELECTORS)

    def test_visible_ignores_hidden(self):
        page = MagicMock()
        locator = page.locator.return_value
        locator.count.return_value = 1
        locator.nth.return_value.is_visible.return_value = False
        self.assertIsNone(_visible(page, COMPOSER_SELECTORS))


class RootContextTests(unittest.TestCase):
    @patch("callback.time")
    def test_operation_budgets(self, clock):
        from callback import _chatgpt_budget
        clock.monotonic.return_value = 20
        insert = "Input.insertText"
        self.assertEqual(_chatgpt_budget(insert, 50, 50), 10000)
        self.assertEqual(_chatgpt_budget(insert, 24.5, 50), 4500)
        self.assertEqual(_chatgpt_budget(insert, 50, 21), 1000)
        with self.assertRaises(TimeoutError):
            _chatgpt_budget(insert, 20, 50)
        for op in ("Runtime.evaluate", "root.pre_insert", "root.click", "cdp.session"):
            self.assertEqual(_chatgpt_budget(op, 50, 50), 3000)

    def test_root_operations(self):
        stalls = ("Runtime.evaluate", "busy", "discover", "initial", "focus", "pre_insert", "insert", "click")
        for case in ("success", "mismatch", "draft", "attachment", "lost", "duplicate", "send", "click_error",
                     "delayed", "timeout", "ambiguous", "wrong_form", "changed",
                     *("stall_" + phase for phase in stalls)):
            with self.subTest(case=case):
                page = MagicMock()
                url = page.url = "https://example.test/chat"
                page.evaluate.return_value = [False, "about:blank"] if case == "mismatch" else [True, url]
                mock_driver(page)
                session = MagicMock()
                page.context._impl_obj.new_cdp_session = AsyncMock(return_value=session)
                listeners = {}
                session.on.side_effect = listeners.__setitem__
                phases = []
                target = dict(type="page", url=url, targetId="root")
                frame = dict(id="root", url=url, loaderId="loader")

                async def command(method, params):
                    if method == "Target.getTargetInfo":
                        return dict(targetInfo=target)
                    if method == "Page.getFrameTree":
                        return dict(frameTree=dict(frame=frame))
                    if method == "Runtime.enable":
                        for key in ["child", "root"] + (["root"] if case == "duplicate" else []):
                            listeners["Runtime.executionContextCreated"](dict(context=dict(
                                id=2, uniqueId=key, auxData=dict(frameId=key, isDefault=True))))
                        return {}
                    if method == "Input.insertText":
                        self.assertEqual(params, {"text": "message"})
                        phases.append("insert")
                        if case == "stall_insert":
                            await asyncio.sleep(10)
                        return {}
                    if method == "Runtime.evaluate":
                        if case == "stall_Runtime.evaluate":
                            await asyncio.sleep(10)
                        self.assertEqual(params["uniqueContextId"], "root")
                        return dict(result=dict(type="function", objectId="pinned"))
                    self.assertEqual(method, "Runtime.callFunctionOn")
                    self.assertEqual(params["objectId"], "pinned")
                    phase = params["arguments"][0]["value"]
                    phases.append(phase)
                    if case == "stall_" + phase:
                        await asyncio.sleep(10)
                    if case == "lost" and phase == "focus":
                        listeners["Runtime.executionContextDestroyed"]({"executionContextId": 2})
                    if case == "click_error" and phase == "click":
                        raise RuntimeError("ambiguous click")
                    if phase == "send":
                        if case == "delayed":
                            return dict(result=dict(value=("absent", "disabled", "geometry", "visibility",
                                                           "hit_test", True)[phases.count("send") - 1]))
                        if case == "changed":
                            frame["loaderId"] = "new"
                            return dict(result=dict(value="disabled"))
                        if case in ("ambiguous", "wrong_form", "timeout"):
                            return dict(result=dict(value="disabled" if case == "timeout" else case))
                    return dict(result=dict(value={
                        "busy": False, "discover": True,
                        "initial": "paragraph" if case == "draft" else "ok",
                        "pre_insert": "files" if case == "attachment" else "ok",
                        "send": case != "send", "focus": True, "click": True,
                    }[phase]))

                session.send = command
                browser = MagicMock(contexts=[MagicMock(pages=[page])])
                with patch("callback.sync_playwright") as pw, patch("callback.logger.info") as info:
                    pw.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
                    def run():
                        deadline = time.monotonic() + (0.5 if case.startswith("stall_") else 30)
                        _notify(url, "message", "chatgpt", lambda: 3000, deadline, lambda _: None)
                    if case in ("success", "mismatch"):
                        run()
                        self.assertTrue(any(c.args[3:] == ("Input.insertText", "begin", 0, 10000)
                                            for c in info.call_args_list))
                        self.assertEqual(phases, ["busy", "discover", "busy", "initial", "focus", "pre_insert", "insert", "send", "click"])
                    elif case == "delayed":
                        run()
                        self.assertEqual(phases[-8:], ["insert"] + ["send"] * 6 + ["click"])
                    elif case == "timeout":
                        with self.assertRaises(TimeoutError):
                            run()
                        self.assertTrue(2 <= phases.count("send") <= 20)
                    elif case.startswith("stall_"):
                        with self.assertRaises(TimeoutError):
                            run()
                        self.assertIn("error", str(info.call_args_list))
                        if case == "stall_insert":
                            self.assertEqual(phases[-1], "insert")
                    else:
                        with self.assertRaises(RuntimeError):
                            run()
                self.assertNotIn(url, str(info.call_args_list))
                self.assertNotIn("message", str(info.call_args_list))
                page.locator.assert_not_called()
                page.evaluate.assert_not_called()
                if case in ("send", "ambiguous", "wrong_form", "changed"):
                    self.assertEqual(phases.count("send"), 1)
                clicked = ("success", "mismatch", "delayed", "click_error", "stall_click")
                inserted = clicked + ("send", "stall_insert", "timeout", "ambiguous", "wrong_form", "changed")
                self.assertEqual(phases.count("insert"), int(case in inserted))
                self.assertEqual(phases.count("click"), int(case in clicked))
