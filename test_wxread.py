"""只使用合成 Cookie 和响应，不调用真实阅读和推送接口。"""
import json
import os
import tempfile
import unittest
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from urllib3._collections import HTTPHeaderDict

import main
import push
from config import convert
from login_state import LoginState, StateError

SEED = {"wr_vid": "42", "wr_skey": "initial", "wr_rt": "original", "foo": "from-browser"}
OK = {"succ": 1}
READ = {"succ": 1, "synckey": 3}
DENIED = {"errCode": -2012}
ROTATE = "wr_skey=long-key-with-more-than-8; Path=/; Secure; HttpOnly; Max-Age=5400"


def response(body, *cookies, status=200):
    # 通过 Requests 自己的 Set-Cookie 解析器，覆盖同名 Cookie、过期和删除。
    msg = HTTPMessage()
    headers = HTTPHeaderDict()
    for cookie in cookies:
        msg.add_header("Set-Cookie", cookie)
        headers.add("Set-Cookie", cookie)
    raw = SimpleNamespace(_original_response=SimpleNamespace(msg=msg), headers=headers,
                          status=status, reason="test")
    req = requests.Request("POST", main.RENEW_URL).prepare()
    res = requests.adapters.HTTPAdapter().build_response(req, raw)
    res._content = json.dumps(body).encode() if body is not None else b"not-json"
    return res


class StateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.state = LoginState(SEED, self.directory)

    def test_cookie_formats(self):
        for option in ("-H 'Cookie: wr_vid=42;wr_rt=v=='", "-b 'wr_vid=42; wr_rt=v=='"):
            headers, values = convert("curl https://weread.qq.com/web/book/read " + option)
            self.assertFalse(headers)
            self.assertEqual(values, {"wr_vid": "42", "wr_rt": "v=="})

    def test_rotation_restart_and_manual_replacement(self):
        self.state.accept(response(OK, ROTATE, "wr_rt=new==; Domain=weread.qq.com; Path=/"))
        self.assertEqual(self.state.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("from-browser", self.state.path.read_text())
        reloaded = LoginState(SEED, self.directory)
        self.assertTrue(reloaded.saved)
        self.assertEqual(reloaded.cookies()["wr_rt"], "new==")
        self.assertEqual(reloaded.cookies()["wr_skey"], "long-key-with-more-than-8")
        req = requests.Request("POST", main.READ_URL, cookies=reloaded.cookies()).prepare()
        self.assertEqual(req.headers["Cookie"].count("wr_skey="), 1)
        replacement = dict(SEED, wr_rt="user-replacement")
        self.assertEqual(LoginState(replacement, self.directory).cookies().get_dict(), replacement)

    def test_expiry_and_deletion(self):
        self.state.accept(response(OK, ROTATE, "wr_rt=; Path=/; Max-Age=0"))
        with patch("time.time", return_value=4_000_000_000):
            jar = LoginState(SEED, self.directory).cookies()
        self.assertNotIn("wr_rt", jar)
        self.assertNotIn("wr_skey", jar)
        self.assertEqual(jar["wr_vid"], "42")

    def test_wrong_user_and_write_failure_preserve_previous_state(self):
        self.state.accept(response(OK, ROTATE))
        previous = self.state.path.read_bytes()
        with self.assertRaises(StateError):
            self.state.accept(response(OK, "wr_vid=84"))
        with patch("os.replace", side_effect=OSError), self.assertRaises(StateError):
            self.state.accept(response(OK, "wr_rt=changed"))
        self.assertEqual(self.state.path.read_bytes(), previous)
        self.assertEqual(list(Path(self.directory).iterdir()), [self.state.path])

    def test_bad_state_is_reported_without_leaking_credentials(self):
        self.state.path.write_text("sensitive")
        with self.assertRaises(StateError) as error:
            LoginState(SEED, self.directory)
        self.assertNotIn("sensitive", str(error.exception))


class TaskTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.post = Mock()
        self.notify = Mock()
        for p in (patch.dict(os.environ, WXREAD_STATE_DIR=self.directory),
                  patch.multiple(main, cookies=SEED, headers={}, PUSH_METHOD="telegram", READ_NUM=1,
                                 setup_logging=Mock(), push=self.notify),
                  patch("requests.post", self.post), patch("time.sleep")):
            p.start()
            self.addCleanup(p.stop)

    def run_task(self, replies, success):
        self.post.side_effect = replies
        with self.assertLogs(level="INFO") as logs:
            self.assertEqual(main.main(), 0 if success else 1)
        self.assertNotIn("long-key-with-more-than-8", str(logs.output))
        self.assertEqual(self.post.call_count, len(replies))
        for call in self.post.call_args_list:
            self.assertFalse(call.kwargs["allow_redirects"])
        self.notify.assert_called_once()
        self.assertEqual(self.notify.call_args.kwargs["is_success"], success)
        return self.notify.call_args.args[0]

    def test_daily_job_with_repair_and_rotation(self):
        replies = [response(OK, ROTATE, "wr_rt=updated"), response(OK),
                   response({"data": []}, "wr_gid=from-repair"),
                   response(READ, "wr_rt=from-read")]
        with patch.object(main, "READ_NUM", 80):
            message = self.run_task(replies + [response(READ)] * 79, True)
        self.assertIn("40.0", message)
        self.assertEqual(self.post.call_args_list[2].args[0], main.FIX_SYNCKEY_URL)
        self.assertEqual(self.post.call_args_list[1].kwargs["cookies"]["wr_rt"], "updated")
        self.assertEqual(self.post.call_args_list[3].kwargs["cookies"]["wr_gid"], "from-repair")
        self.assertEqual(LoginState(SEED, self.directory).cookies()["wr_rt"], "from-read")

    def test_expired_then_recovered(self):
        self.run_task([response(OK, ROTATE), response(DENIED), response(OK, "wr_skey=again"),
                       response(READ)], True)
        self.assertEqual(self.post.call_args.kwargs["cookies"]["wr_skey"], "again")

    def test_rotation_without_skey_is_used_by_next_attempt(self):
        self.run_task([response(OK, "wr_rt=changed"), response(OK, ROTATE), response(READ)], True)
        self.assertEqual(self.post.call_args_list[1].kwargs["cookies"]["wr_rt"], "changed")

    def test_startup_failure_keeps_working_cookies(self):
        LoginState(SEED, self.directory).accept(response(OK, ROTATE))
        self.run_task([response(DENIED, "wr_skey=poison"), response(None, status=502),
                       requests.Timeout(), response(READ)], True)
        self.assertEqual(self.post.call_args.kwargs["cookies"]["wr_skey"], "long-key-with-more-than-8")

    def test_only_explicit_auth_failures_ask_for_login(self):
        message = self.run_task([response(DENIED)] * 7, False)
        self.assertEqual(message, main.LOGIN_EXPIRED)
        self.assertFalse((Path(self.directory) / "cookies.json").exists())

    def test_repeated_failure_after_successful_renewal_is_bounded(self):
        message = self.run_task([response(OK, ROTATE), response(None, status=401)] * 2, False)
        self.assertEqual(message, main.LOGIN_EXPIRED)

    def test_network_failure_is_not_expiry(self):
        message = self.run_task([response(OK, ROTATE), response(DENIED), requests.Timeout(),
                                 response(None, status=503), response(DENIED)], False)
        self.assertNotIn("重新登录", message)

    def test_unrelated_error_does_not_trigger_renewal(self):
        message = self.run_task([response(OK, ROTATE), response({"succ": 0, "errCode": -2041})], False)
        self.assertIn("-2041", message)
        self.assertNotIn("重新登录", message)

    def test_network_retry_keeps_progress(self):
        self.run_task([response(OK, ROTATE), requests.Timeout(), response(READ)], True)

    def test_expired_skey_is_omitted_on_next_run(self):
        LoginState(SEED, self.directory).accept(response(OK, ROTATE, "wr_rt=refreshed"))
        with patch("time.time", return_value=4_000_000_000):
            self.run_task([response(OK, "wr_skey=tomorrow"), response(READ)], True)
        first = self.post.call_args_list[0].kwargs["cookies"]
        self.assertNotIn("wr_skey", first)
        self.assertEqual(first["wr_rt"], "refreshed")
        self.assertEqual(self.post.call_args.kwargs["cookies"]["wr_skey"], "tomorrow")

    def test_telegram_expiry_notification_with_mocked_transport(self):
        sent = []

        def transport(url, **kwargs):
            if url in (main.RENEW_URL, main.READ_URL):
                return response(DENIED)
            sent.append(kwargs["json"])
            return response({"ok": True})

        self.post.side_effect = transport
        with patch.object(main, "push", push.push), patch.object(push, "TELEGRAM_BOT_TOKEN", "test"), \
                patch.object(push, "TELEGRAM_CHAT_ID", "chat"), self.assertLogs(level="INFO"):
            self.assertEqual(main.main(), 1)
        self.assertEqual(sent, [{"chat_id": "chat", "text": main.LOGIN_EXPIRED}])


if __name__ == "__main__":
    unittest.main()
