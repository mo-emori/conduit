"""Focused browser selector safety tests."""
import unittest
from unittest.mock import MagicMock, create_autospec, patch
from playwright.sync_api import Page, Locator, BrowserType
from callback import _visible, _notify, COMPOSER_SELECTORS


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
                locator.click.assert_called_once_with(timeout=1000)

class SelectorTests(unittest.TestCase):
    def test_composer_wait_cases(self):
        for case in ("delayed", "absent", "ambiguous", "occupied"):
            with self.subTest(case=case):
                page = create_autospec(Page, instance=True)
                page.url = "https://example.test/chat"
                found = page.locator.return_value.nth.return_value
                found.is_visible.return_value = True
                found.is_editable.return_value = True
                found.inner_text.return_value = "occupied" if case == "occupied" else ""
                page.locator.return_value.count.side_effect = ([0, 1] if case == "delayed" else [0] * 30 if case == "absent" else [2] if case == "ambiguous" else [1])
                browser = MagicMock(contexts=[MagicMock(pages=[page])])
                playwright = MagicMock()
                playwright.chromium.connect_over_cdp.return_value = browser
                context = MagicMock()
                context.__enter__.return_value = playwright
                send = create_autospec(Locator, instance=True)
                send.is_enabled.return_value = True
                ready = [None, None, send] if case == "delayed" else [None, None]
                with patch("callback.sync_playwright", return_value=context), patch("callback._visible", side_effect=ready), patch("callback.time.monotonic", side_effect=iter(range(100))):
                    if case == "delayed":
                        _notify(page.url, "message", "chatgpt", lambda: 1000, 30, lambda _: None)
                        page.wait_for_timeout.assert_called()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "composer not found|multiple visible|composer is not empty"):
                            _notify(page.url, "message", "chatgpt", lambda: 1000, 30, lambda _: None)
                        page.keyboard.insert_text.assert_not_called()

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
