import tempfile
import unittest
from pathlib import Path

from cryptography.fernet import Fernet
from telegram_service.store import Store


class DeploymentCredentialTests(unittest.TestCase):
    def test_retained_disabled_bot_requires_matching_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "telegram.sqlite3"
            key = Fernet.generate_key().decode()
            store = Store(path, key)
            store.add_bot("101", "fixture", "Fixture", "fake-token")
            store.set_bot("101", False)
            with self.assertRaisesRegex(RuntimeError, "Stored Telegram bot credential cannot be decrypted"):
                Store(path, Fernet.generate_key().decode())
            reopened = Store(path, key)
            self.assertFalse(reopened.list_bots()[0]["enabled"])
            reopened.set_bot("101", True)
            self.assertEqual("fake-token", reopened.bot_token("101"))
