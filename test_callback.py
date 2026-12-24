"""Focused browser selector safety tests."""
import unittest
from pathlib import Path
from unittest.mock import MagicMock, create_autospec, patch
from playwright.sync_api import Page, Locator, BrowserType, sync_playwright
from callback import CALLBACK_JOB_ID, _visible, _notify, COMPOSER_SELECTORS, _CHATGPT_EMPTY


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
            tray = page.locator('[data-composer-attachments]')
            tray.evaluate("el => el.append(document.createElement('div'))")
            self.assertEqual(editor.evaluate(_CHATGPT_EMPTY, args), "tray_children")
            tray.evaluate("el => el.replaceChildren()")
            page.locator('input').set_input_files(dict(name='test.txt', mimeType='text/plain', buffer=b'x'))
            self.assertEqual(editor.evaluate(_CHATGPT_EMPTY, args), "files")
            page.locator('input').set_input_files([])
            tray.evaluate("el => el.remove()")
            self.assertEqual(editor.evaluate(_CHATGPT_EMPTY, args), "tray_count")
            browser.close()


class CallbackSignatureTests(unittest.TestCase):
    def test_playwright_calls_accept_actual_signatures_for_both_providers(self):
        for provider in ("chatgpt", "claude"):
            with self.subTest(provider=provider):
                page = create_autospec(Page, instance=True)
                page.url = "https://example.test/chat"
                page.locator.return_value.count.return_value = 1
                page.locator.return_value.nth.return_value.is_visible.return_value = True
                page.locator.return_value.nth.return_value.is_editable.return_value = True
                page.locator.return_value.nth.return_value.inner_text.return_value = ""
                page.locator.return_value.nth.return_value.evaluate.return_value = "ok"
                page.locator.return_value.nth.return_value.is_enabled.return_value = True
                browser_type = create_autospec(BrowserType, instance=True)
                browser_type.connect_over_cdp.return_value.contexts = [MagicMock(pages=[page])]
                playwright = MagicMock()
                playwright.chromium = browser_type
                context = MagicMock()
                context.__enter__.return_value = playwright
                locator = create_autospec(Locator, instance=True)
                locator.inner_text.return_value = ""
                locator.is_enabled.return_value = True
                results = [None, None, locator] if provider == "chatgpt" else [locator, locator]
                with patch("callback.sync_playwright", return_value=context), patch("callback._visible", side_effect=results):
                    _notify(page.url, "message", provider, lambda: 1000, float("inf"), lambda _: None)
                page.bring_to_front.assert_called_once_with()
                composer = page.locator.return_value.nth.return_value if provider == "chatgpt" else locator
                composer.focus.assert_called_once_with(timeout=1000)
                if provider == "claude":
                    composer.evaluate.assert_not_called()
                    composer.inner_text.assert_called_once_with()
                locator.click.assert_called_once_with(timeout=1000)

class SelectorTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(CALLBACK_JOB_ID.reset, CALLBACK_JOB_ID.set("job-42"))

    def test_composer_wait_cases(self):
        for case in ("delayed", "absent", "ambiguous", "occupied", "changed", "focus", "invalid", "error"):
            with self.subTest(case=case):
                page = create_autospec(Page, instance=True)
                page.url = "https://example.test/chat"
                found = page.locator.return_value.nth.return_value
                found.is_visible.return_value = True
                found.is_editable.return_value = True
                found.evaluate.side_effect = [
                    {"occupied": "paragraph", "invalid": "private", "error": RuntimeError("private")}.get(case, "ok"),
                    "files" if case == "changed" else "ok",
                ]
                if case == "focus":
                    found.focus.side_effect = RuntimeError("private")
                page.locator.return_value.count.side_effect = ([0, 1] if case == "delayed" else [0] * 30 if case == "absent" else [2] if case == "ambiguous" else [1])
                browser = MagicMock(contexts=[MagicMock(pages=[page])])
                playwright = MagicMock()
                playwright.chromium.connect_over_cdp.return_value = browser
                context = MagicMock()
                context.__enter__.return_value = playwright
                send = create_autospec(Locator, instance=True)
                send.is_enabled.return_value = True
                ready = [None, None, send] if case == "delayed" else [None, None]
                with patch("callback.logger.info") as info, patch("callback.sync_playwright", return_value=context), patch("callback._visible", side_effect=ready), patch("callback.time.monotonic", side_effect=iter(range(100))):
                    if case == "delayed":
                        _notify(page.url, "message", "chatgpt", lambda: 1000, 30, lambda _: None)
                        page.wait_for_timeout.assert_called()
                    else:
                        pattern = "private" if case in ("focus", "error") else "composer not found|multiple visible|composer is not empty"
                        with self.assertRaisesRegex(RuntimeError, pattern):
                            _notify(page.url, "message", "chatgpt", lambda: 1000, 30, lambda _: None)
                        page.keyboard.insert_text.assert_not_called()
                logs = [fmt % tuple(args) for (fmt, *args), _ in info.call_args_list]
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
