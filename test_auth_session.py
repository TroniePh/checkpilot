import json
import os
import tempfile
import unittest
from unittest.mock import patch

import auth


class SavedSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.session = os.path.join(self.tmp.name, ".session")
        self.users = os.path.join(self.tmp.name, "users.db.json")
        patcher = patch.multiple(auth, SESSION_FILE=self.session, USER_DB_PATH=self.users)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def write(self, path, data):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_old_session_survives_restart(self):
        self.write(self.users, {"tam": {"active": True}})
        self.write(self.session, {"username": "tam", "login_time": "2020-01-01T00:00:00"})
        self.assertEqual(auth.get_saved_session()["username"], "tam")

    def test_disabled_or_missing_user_ends_session(self):
        self.write(self.users, {"tam": {"active": False}})
        self.write(self.session, {"username": "tam", "login_time": "2026-12-01T00:00:00"})
        self.assertIsNone(auth.get_saved_session())
        self.assertFalse(os.path.exists(self.session))
        self.write(self.session, {"username": "ghost", "login_time": "2026-12-01T00:00:00"})
        self.assertIsNone(auth.get_saved_session())


if __name__ == "__main__":
    unittest.main()
