import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from google.auth.exceptions import RefreshError, TransportError

import drive_store


class DriveCredentialTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "token.json"
        self.config = {"token_file": str(self.path)}
        self.data = dict(token="old", client_id="id", client_secret="secret",
                         refresh_token="refresh", expiry="2000-01-01T00:00:00Z")
        for name, target in (
            ("build", "googleapiclient.discovery.build"),
            ("refresh", "google.oauth2.credentials.Credentials.refresh"),
            ("request", "google.auth.transport.requests.Request"),
        ):
            patcher = patch(target, autospec=True)
            self.addCleanup(patcher.stop)
            setattr(self, name, patcher.start())

    def save(self):
        self.path.write_text(json.dumps(self.data))

    def test_valid_cache_unchanged(self):
        self.data["expiry"] = "2099-01-01T00:00:00Z"
        self.save()
        self.assertIs(drive_store.build_drive_service(self.config), self.build.return_value)
        self.refresh.assert_not_called()
        self.request.assert_not_called()
        self.assertEqual(self.path.read_text(), json.dumps(self.data))

    def test_refresh_persisted(self):
        def refresh(credentials, request):
            credentials.token = "new"
            credentials.expiry = None

        self.save()
        self.refresh.side_effect = refresh
        drive_store.build_drive_service(self.config)
        self.refresh.assert_called_once_with(
            self.build.call_args.kwargs["credentials"], self.request.return_value
        )
        self.assertEqual(json.loads(self.path.read_text())["token"], "new")

    def test_unusable_cache(self):
        for content in (None, "secret", "{}", json.dumps(dict(self.data, refresh_token=None))):
            with self.subTest(content=content):
                if content is not None:
                    self.path.write_text(content)
                with self.assertRaisesRegex(RuntimeError, r"auth\.py.*retry") as caught:
                    drive_store.build_drive_service(self.config)
                self.assertNotIn("secret", str(caught.exception))
        self.refresh.assert_not_called()
        self.build.assert_not_called()

    def test_refresh_errors(self):
        self.save()
        for error, permanent in (
            (RefreshError("secret", {"error": "invalid_grant"}), True),
            (RefreshError("secret", {"error": "invalid_client"}), True),
            (RefreshError("secret", {"error": "invalid_grant"}, retryable=True), False),
            (RefreshError("invalid_grant secret"), False),
            (RefreshError("secret", {"error": "server_error"}), False),
            (TransportError("secret"), False),
            (TimeoutError("secret"), False),
        ):
            with self.subTest(error=error):
                self.refresh.side_effect = error
                with self.assertRaisesRegex(RuntimeError, "retry") as caught:
                    drive_store.build_drive_service(self.config)
                message = str(caught.exception)
                self.assertEqual("auth.py" in message, permanent)
                self.assertNotIn("secret", message)
                self.assertEqual(self.path.read_text(), json.dumps(self.data))
        self.build.assert_not_called()
