import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

import auth
import setup_totp

ENV = {
    "client_id": "APPID-100",
    "secret_key": "test-secret",
    "redirect_uri": "https://example.test/cb",
    "fy_id": "XY12345",
    "pin": "1234",
    "totp_key": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
}


def reply(status, body):
    response = Mock(status_code=status)
    response.json.return_value = body
    return response


class TotpLoginTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict("os.environ", ENV, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def happy_replies(self):
        return [
            reply(200, {"s": "ok", "request_key": "rk1"}),
            reply(200, {"s": "ok", "request_key": "rk2"}),
            reply(200, {"s": "ok", "data": {"access_token": "session"}}),
            reply(308, {"s": "ok", "Url": "https://example.test/cb?s=ok&auth_code=CODE&state=x"}),
        ]

    def test_full_flow_exchanges_auth_code(self):
        with (
            patch.object(auth.requests, "post", side_effect=self.happy_replies()) as post,
            patch.object(auth, "_current_totp", return_value="123456"),
            patch.object(auth, "exchange_auth_code", return_value={"access_token": "A", "refresh_token": "R"}) as exchange,
        ):
            self.assertEqual(auth.totp_login(), {"access_token": "A", "refresh_token": "R"})
        self.assertEqual(exchange.call_args.args[1], "CODE")
        authorize = post.call_args_list[3]
        self.assertEqual(authorize.kwargs["json"]["app_id"], "APPID")
        self.assertEqual(authorize.kwargs["json"]["appType"], "100")
        self.assertEqual(authorize.kwargs["headers"]["Authorization"], "Bearer session")

    def test_error_names_step_without_secrets(self):
        with (
            patch.object(auth.requests, "post", side_effect=[reply(200, {"s": "ok", "request_key": "rk1"}),
                                                            reply(400, {"s": "error", "code": -1025, "message": "invalid otp"})]),
            patch.object(auth, "_current_totp", return_value="123456"),
        ):
            with self.assertRaises(auth.FyersTotpLoginError) as caught:
                auth.totp_login()
        reason = auth.safe_reason(caught.exception)
        self.assertTrue(reason.startswith("verify_otp:"))
        for secret in ("1234", ENV["totp_key"], "test-secret"):
            self.assertNotIn(secret, reason)

    def test_auto_uses_valid_cache_without_login(self):
        with (
            patch.object(auth, "read_tokens", return_value={"access_token": "ok"}),
            patch.object(auth, "access_token_works", return_value=True),
            patch.object(auth, "totp_login") as login,
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(auth.run_auto(), 0)
        login.assert_not_called()

    def test_auto_uses_totp_before_refresh(self):
        with (
            patch.object(auth, "read_tokens", return_value={"access_token": "old", "refresh_token": "r"}),
            patch.object(auth, "access_token_works", side_effect=[False, True]),
            patch.object(auth, "refresh_access_token") as refresh,
            patch.object(auth, "totp_login", return_value={"access_token": "new", "refresh_token": "r2"}),
            patch.object(auth, "write_tokens") as write,
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(auth.run_auto(), 0)
        refresh.assert_not_called()
        write.assert_called_once_with({"access_token": "new", "refresh_token": "r2"})

    def test_auto_falls_back_to_refresh_when_totp_fails(self):
        with (
            patch.object(auth, "read_tokens", return_value={"access_token": "old", "refresh_token": "r"}),
            patch.object(auth, "access_token_works", side_effect=[False, True]),
            patch.object(auth, "totp_login", side_effect=auth.FyersTotpLoginError("verify_otp", "invalid otp")),
            patch.object(auth, "refresh_access_token", return_value={"access_token": "ref"}),
            patch.object(auth, "write_tokens") as write,
            redirect_stdout(StringIO()) as out,
        ):
            self.assertEqual(auth.run_auto(), 0)
        write.assert_called_once_with({"access_token": "ref", "refresh_token": "r"})
        self.assertIn("verify_otp", out.getvalue())

    def test_trading_credentials_use_totp_before_refresh(self):
        with (
            patch.object(auth, "read_tokens", return_value={"access_token": "old", "refresh_token": "r"}),
            patch.object(auth, "access_token_works", side_effect=[False, True]),
            patch.object(auth, "refresh_access_token") as refresh,
            patch.object(auth, "totp_login", return_value={"access_token": "new"}),
            patch.object(auth, "write_tokens"),
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(auth.trading_credentials(), ("APPID-100", "new"))
        refresh.assert_not_called()

    def test_trading_credentials_without_totp_config_still_raise(self):
        with (
            patch.dict("os.environ", {"totp_key": ""}),
            patch.object(auth, "read_tokens", return_value={"access_token": "old", "refresh_token": "r"}),
            patch.object(auth, "access_token_works", return_value=False),
            patch.object(auth, "refresh_access_token", side_effect=RuntimeError("x")),
            patch.object(auth, "totp_login") as login,
        ):
            with self.assertRaises(auth.FyersAuthenticationError):
                auth.trading_credentials()
        login.assert_not_called()


class SetupEnvTests(unittest.TestCase):
    def test_set_values_replaces_placeholder_and_appends_missing(self):
        lines = ["client_id=APPID-100", "# pin=", "pin=old", "pin=dup"]
        updated = setup_totp.set_values(lines, {"pin": "1111", "fy_id": "XY12345"})
        self.assertEqual(updated[:2], ["client_id=APPID-100", "pin=1111"])
        self.assertNotIn("pin=old", updated)
        self.assertNotIn("pin=dup", updated)
        self.assertIn("fy_id=XY12345", updated)


if __name__ == "__main__":
    unittest.main()
