"""Each person links their own KoboToolbox account, and their forms go there
and nowhere else."""

import os
from unittest.mock import Mock, patch

import requests

from app import auth, config, kobo
from tests import test_security
from tests.test_security import ADMIN

KEY = "a1b2c3d4e5" * 4
OTHER_KEY = "f6e7d8c9b0" * 4
EU, GLOBAL = "https://eu.kobotoolbox.org", "https://kf.kobotoolbox.org"


def _reply(status=200, body=None):
    return Mock(status_code=status, json=Mock(return_value=body or {}), text=str(body))


class KoboAccountTest(test_security._Case):
    def setUp(self):
        super().setUp()
        # An account on the server must never be used as a fallback.
        env = patch.dict(os.environ, {"KOBO_TOKEN": "server" * 7})
        env.start()
        self.addCleanup(env.stop)

    def link(self, client, key=KEY, server=EU, username="field.kobo"):
        with patch.object(kobo.requests, "get", return_value=_reply(body={"username": username})) as get:
            return client.put("/api/kobo-account", json={"server": server, "api_key": key}), get

    def submit(self, client):
        sector = client.get("/api/sectors").json()[0]["id"]
        group = client.get(f"/api/sectors/{sector}/indicator-groups").json()[0]["id"]
        ids = [q["id"] for q in client.get(f"/api/indicator-groups/{group}/questions").json()][:1]
        with patch.object(kobo.requests, "post") as post, patch.object(kobo.requests, "get") as get:
            post.side_effect = [_reply(201, {"url": "dest"}), _reply(201, {"url": "status"})]
            get.return_value = _reply(body={"status": "complete", "messages": {"updated": [{"uid": "abc"}]}})
            res = client.post("/api/questionnaire/submit-kobo", json={"question_ids": ids, "language": "en"})
        return res, post, get

    def _every_backend(self):
        yield "sqlite"
        self.use_mongo()
        yield "mongo"

    def test_forms_go_to_the_account_of_whoever_is_signed_in(self):
        for backend in self._every_backend():
            with self.subTest(backend):
                _id, worker = self.approved_user()
                admin = self.signed_in(ADMIN)
                self.assertEqual(self.link(worker)[0].status_code, 200)
                self.assertEqual(self.link(admin, OTHER_KEY, GLOBAL, "boss")[0].status_code, 200)
                for client, key, server in ((worker, KEY, EU), (admin, OTHER_KEY, GLOBAL)):
                    res, post, get = self.submit(client)
                    self.assertEqual(res.status_code, 200, res.text)
                    self.assertEqual(res.json()["url"], f"{server}/#/forms/abc/landing")
                    for call in post.call_args_list + get.call_args_list:
                        self.assertEqual(call.kwargs["headers"], {"Authorization": f"Token {key}"})
                    for call in post.call_args_list:
                        self.assertTrue(call.args[0].startswith(server + "/api/"))

    def test_without_a_linked_account_nothing_is_sent(self):
        _id, worker = self.approved_user()
        self.link(self.signed_in(ADMIN))  # someone else's doesn't count
        res, post, _get = self.submit(worker)
        self.assertEqual(res.status_code, 409)
        self.assertIn("Link your KoboToolbox account", res.json()["detail"])
        for path in ("/api/pre-post/submit-kobo", "/api/pre-post/submit-kobo-forms"):
            res = worker.post(path, files={"file": ("f.xlsx", b"x")})
            self.assertEqual(res.status_code, 409, path)
        post.assert_not_called()

    def test_the_key_is_encrypted_and_never_sent_back(self):
        for backend in self._every_backend():
            with self.subTest(backend):
                user_id, worker = self.approved_user()
                res, _get = self.link(worker)
                for body in (res.text, worker.get("/api/kobo-account").text, worker.get("/api/auth/me").text,
                             self.signed_in(ADMIN).get("/api/users").text):
                    self.assertNotIn(KEY, body)
                self.assertEqual(worker.get("/api/kobo-account").json()["username"], "field.kobo")
                self.assertNotIn(KEY, str(auth.init_db().kobo_account(user_id)))
        self.assertNotIn(KEY.encode(), self.db_path.read_bytes())

    def test_unlinking_and_deleting_the_user_remove_it(self):
        for backend in self._every_backend():
            with self.subTest(backend):
                user_id, worker = self.approved_user()
                self.link(worker)
                self.assertFalse(worker.delete("/api/kobo-account").json()["linked"])
                self.assertEqual(self.submit(worker)[0].status_code, 409)
                self.link(worker)
                self.assertEqual(self.signed_in(ADMIN).delete(f"/api/users/{user_id}").status_code, 200)
                self.assertIsNone(auth.init_db().kobo_account(user_id))

    def test_bad_keys_and_other_servers_are_refused_and_not_saved(self):
        _id, worker = self.approved_user()
        with patch.object(kobo.requests, "get", return_value=_reply(401)):
            res = worker.put("/api/kobo-account", json={"server": EU, "api_key": KEY})
        self.assertEqual(res.status_code, 400)
        with patch.object(kobo.requests, "get", side_effect=requests.ConnectionError()):
            self.assertEqual(worker.put("/api/kobo-account", json={"server": EU, "api_key": KEY}).status_code, 400)
        for server, key in (("https://evil.example", KEY), (EU, "x\r\ny"), (EU, "")):
            res, get = self.link(worker, key, server)
            self.assertEqual(res.status_code, 400)
            get.assert_not_called()
        self.assertFalse(worker.get("/api/kobo-account").json()["linked"])

    def test_a_revoked_key_says_to_link_again(self):
        with patch.object(kobo.requests, "post", return_value=_reply(401)):
            with self.assertRaisesRegex(kobo.KoboError, "link your account again"):
                kobo.submit_xlsform(kobo.Account(EU, KEY), b"", "f.xlsx")

    def test_production_needs_the_encryption_secret(self):
        _id, worker = self.approved_user()
        self.patch(config, "IS_PRODUCTION", True)
        self.patch(config, "KOBO_LINK_KEY", "")
        self.assertEqual(self.link(worker)[0].status_code, 503)
        self.patch(config, "KOBO_LINK_KEY", "k" * 40)
        self.assertEqual(self.link(worker)[0].status_code, 200)
        self.patch(config, "KOBO_LINK_KEY", "z" * 40)  # changed: link again, not a crash
        self.assertEqual(self.submit(worker)[0].status_code, 409)

    def test_sign_in_is_needed_and_the_old_addresses_are_gone(self):
        self.assertEqual(self.client().get("/api/kobo-account").status_code, 401)
        self.assertEqual(self.client().get("/kobo-account.html").status_code, 303)
        _id, worker = self.approved_user()
        self.assertEqual(worker.get("/kobo-account.html").status_code, 200)
        for path in ("/api/kobo/questionnaires", "/api/kobo/questionnaires/abc/submissions"):
            self.assertEqual(worker.get(path).status_code, 404)

    def test_another_site_cannot_link_an_account(self):
        _id, worker = self.approved_user()
        res = worker.put("/api/kobo-account", json={"server": EU, "api_key": KEY}, headers={"Origin": "https://evil.example"})
        self.assertEqual(res.status_code, 403)
