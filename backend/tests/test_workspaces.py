"""Each user's saved scores are their own: what one adds, replaces or deletes
never reaches another. Everyone starts from the same scores. Through the real
app, with local files and with MongoDB."""

import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import mongomock
from fastapi.testclient import TestClient
from openpyxl import Workbook

from app import auth, kobo_scoring, storage
from app.main import app
from tests.test_auth import ADMIN

STARTING_ADDED = [{"answer": "عمل يومي", "score": 1.0}]


def _xlsx(rows):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


STARTING_FILE = _xlsx([["Answer", "Score"], ["Yes", 1]])
OTHER_FILE = _xlsx([["Answer", "Score"], ["Yes", 7]])


class LocalWorkspaceTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.scoring = root / "scoring"
        for patcher in (
            patch.object(auth, "USERS_DB_PATH", root / "users.sqlite3"),
            patch.multiple(
                kobo_scoring, SCORING_REFERENCE_DIR=self.scoring, SCORING_REFERENCE_FILE=self.scoring / "reference.xlsx",
                SCORING_REFERENCE_META=self.scoring / "reference.meta.json", SCORING_ADDED_FILE=self.scoring / "added_scores.json"),
            patch.object(kobo_scoring, "_bank_rows", return_value=[]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.use_storage()
        auth._ready = False
        auth._failures.clear()
        auth._signups.clear()
        self.addCleanup(setattr, auth, "_ready", False)
        kobo_scoring.save_reference(STARTING_FILE, "Book1.xlsx")
        kobo_scoring.save_added_scores(STARTING_ADDED)
        self.admin = self.signed_in(ADMIN)
        self.rana, self.ali = self.approved("rana"), self.approved("ali.user")

    def use_storage(self):
        pass

    def signed_in(self, credentials):
        client = TestClient(app, follow_redirects=False)
        self.addCleanup(client.close)
        self.assertEqual(client.post("/api/auth/login", json=credentials).status_code, 200)
        return client

    def approved(self, username):
        credentials = {"username": username, "password": "secret123"}
        self.admin.post("/api/auth/signup", json=credentials)
        user = next(u for u in self.admin.get("/api/users").json()["users"] if u["username"] == username)
        self.admin.post(f"/api/users/{user['id']}/approve")
        return self.signed_in(credentials)

    def saved(self, client):
        data = client.get("/api/scoring/reference").json()
        return data["file"] and (data["file"]["filename"], data["file"]["rules"][0]["score"]), data["added"]

    def total(self, client, answer="Yes"):
        responses = _xlsx([["Name", "Job?"], ["Someone", answer]])
        res = client.post("/api/scoring/calculate", files={"file": ("r.xlsx", responses)})
        return res.json()["rows_preview"][0]["Total Score"] if res.status_code == 200 else res.status_code

    def save(self, client, added, file=None, **data):
        files = {"file": ("Mine.xlsx", file)} if file else None
        res = client.post("/api/scoring/save", data={"added": json.dumps(added), **data}, files=files)
        self.assertEqual(res.status_code, 200, res.text)

    START = (("Book1.xlsx", 1), STARTING_ADDED)

    def test_everyone_starts_with_the_same_scores(self):
        for client in (self.admin, self.rana, self.ali):
            self.assertEqual(self.saved(client), self.START)
            self.assertEqual((self.total(client), self.total(client, "عمل يومي")), (1.0, 1.0))

    def test_what_one_user_deletes_the_others_keep(self):
        for path in ("/api/scoring/added", "/api/scoring/reference"):
            self.assertEqual(self.rana.delete(path).status_code, 200)
        self.assertEqual(self.saved(self.rana), (None, []))  # and it stays deleted for them
        self.assertEqual(self.total(self.rana), 422)
        for client in (self.admin, self.ali):
            self.assertEqual(self.saved(client), self.START)
            self.assertEqual(self.total(client), 1.0)

    def test_what_the_admin_deletes_the_users_keep(self):
        self.admin.delete("/api/scoring/added")
        self.save(self.admin, [], remove_file="true")
        self.assertEqual(self.saved(self.admin), (None, []))
        self.assertEqual(self.saved(self.rana), self.START)

    def test_what_one_user_adds_the_others_dont_get(self):
        self.save(self.rana, [{"answer": "Maybe", "score": 4}], OTHER_FILE)
        self.assertEqual(self.saved(self.rana), (("Mine.xlsx", 7), [{"answer": "Maybe", "score": 4.0}]))
        self.assertEqual((self.total(self.rana), self.total(self.rana, "Maybe")), (7.0, 4.0))
        self.save(self.ali, [{"answer": "Yes", "score": 9}])  # typed answers only: the starting Excel stays
        self.assertEqual(self.saved(self.ali), (("Book1.xlsx", 1), [{"answer": "Yes", "score": 9.0}]))
        self.assertEqual((self.total(self.rana), self.total(self.ali), self.total(self.admin)), (7.0, 9.0, 1.0))
        self.assertEqual(self.saved(self.admin), self.START)

    def test_a_user_can_add_again_after_deleting(self):
        self.rana.delete("/api/scoring/reference")
        self.save(self.rana, [], OTHER_FILE)
        self.assertEqual(self.saved(self.rana), (("Mine.xlsx", 7), []))

    def test_a_removed_accounts_scores_go_and_nothing_else(self):
        self.save(self.rana, [{"answer": "Maybe", "score": 4}], OTHER_FILE)
        self.save(self.ali, [{"answer": "Yes", "score": 9}])
        rana_id = next(u["id"] for u in self.admin.get("/api/users").json()["users"] if u["username"] == "rana")
        self.assertEqual(self.admin.delete(f"/api/users/{rana_id}").status_code, 200)
        self.assertFalse(self.kept(rana_id))
        self.assertEqual(self.saved(self.ali), (("Book1.xlsx", 1), [{"answer": "Yes", "score": 9.0}]))
        self.assertEqual(self.saved(self.admin), self.START)

    def kept(self, user_id):
        return (self.scoring / "users" / str(user_id)).exists()


class MongoWorkspaceTest(LocalWorkspaceTest):
    def use_storage(self):
        storage.use_database(mongomock.MongoClient()["workspaces"])
        self.addCleanup(storage.use_database, None)

    def kept(self, user_id):
        return any(str(doc["_id"]).endswith(f":{user_id}") for doc in storage.database()["scoring"].find({}, {"_id": 1}))


if __name__ == "__main__":
    unittest.main()
