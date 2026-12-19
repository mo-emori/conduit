"""Focused browser selector safety tests."""
import unittest
from unittest.mock import MagicMock
from callback import _visible, COMPOSER_SELECTORS

class SelectorTests(unittest.TestCase):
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
