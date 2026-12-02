"""Synthetic login/submit failures only; no remote traffic or real credentials."""
import copy
import unittest
from unittest.mock import Mock

import runner
from test_runner import job, ProxyFlow
from test_password_login import PasswordOfferProxy


class LoginSessionTests(unittest.TestCase):
    def test_actual_login_authorize_403_returns_session_retry_without_submit(self):
        task = self.task()
        events = []
        with ProxyFlow(task) as fixture:
            original_reply = fixture.reply
            def reply(role, method, url, headers, raw):
                if role == "child" and url.path == "/authorize":
                    return 403, {"error": {"code": "proxy_exit_unavailable"}}, {}
                return original_reply(role, method, url, headers, raw)
            fixture.reply = reply
            result = runner.execute(task, checkpoint=lambda method, *args: events.append(method))
            self.assertFalse(fixture.errors)
            self.assertFalse(any("export_and_deactivate" in path for _, _, path, *_ in fixture.records))
        self.assertEqual(result["code"], "login_proxy_session_failed")
        self.assertEqual(result["evidence"]["stage"], "authorize")
        self.assertEqual(events.count("login"), 1)
        self.assertNotIn("child_proxy_network_failure", events)

    def task(self, recovery=True):
        task = job()
        task.update(step="invited", child_proxy_vendor="iproyal", child_proxy_session_ref="12345678",
                    child_proxy="http://fixture:secret_country-ph_session-12345678_lifetime-1h@gateway.invalid:80")
        task["settings"].update(max_attempts=3, recovery={"enabled": recovery})
        return task

    def test_actual_authorize_403_with_response_markers_is_still_a_session_retry(self):
        task, events = self.task(), []
        with ProxyFlow(task) as fixture:
            original_reply = fixture.reply
            def reply(role, method, url, headers, raw):
                if role == "child" and url.path == "/authorize":
                    return 403, {"error": {"message": "just a moment cf-chl- challenge-platform"}}, {"cf-mitigated": "challenge"}
                return original_reply(role, method, url, headers, raw)
            fixture.reply = reply
            result = runner.execute(task, checkpoint=lambda method, *args: events.append(method))
            self.assertFalse(fixture.errors)
            self.assertFalse(any("export_and_deactivate" in path for _, _, path, *_ in fixture.records))
        self.assertEqual(result["code"], "login_proxy_session_failed")
        self.assertEqual(result["http_status"], 403)
        self.assertTrue(result["evidence"]["challenge"])
        self.assertNotIn("child_proxy_network_failure", events)

    def error(self, status=403, code="chatgpt_authorize_failed", retryable=True):
        return runner.core.upstream.LoginFlowError("fixture", code=code, status=status, retryable=retryable)

    def run_login(self, task, failures, *, markers=None, headers=None, ack_error=False, export_error=None, last_status=403):
        attempts, events, flows = [], [], []
        sleep, mother = Mock(), Mock()

        def checkpoint(method, params=None):
            events.append((method, copy.deepcopy(params)))
            if method == "child_login_session_retry" and ack_error:
                raise runner.core.StopProtocol()
            return {}

        def factory(_, payload):
            index = len(attempts)
            attempts.append(payload["proxy"])
            flow = Mock(last_stage="oauth_authorize", last_status=last_status,
                        first_failed_request={"body_markers": markers or [], "headers": headers or {}}, _login_step_evidence=None)
            flow.login.side_effect = failures[index] if index < len(failures) else None
            flow.login.return_value = {"access_token": "fixture"}
            if export_error:
                flow.submit_export.side_effect = export_error
            else:
                def export(_):
                    for method in ("merge_v2_ready", "merge_v2_submitting", "merge_v2_accepted"):
                        runner.core.bridge.call(method, team_id="target-team", user_id="child-user")
                    return {"success": True}
                flow.submit_export.side_effect = export
            flows.append(flow)
            return flow

        result = runner.execute(task, checkpoint=checkpoint, login_factory=factory,
                                mother_factory=lambda _: mother, sleep=sleep)
        return result, attempts, events, flows, sleep, mother

    def test_scheduled_retry_returns_typed_login_failure_without_replaying(self):
        result, attempts, events, flows, sleep, mother = self.run_login(self.task(), [self.error()])
        self.assertEqual(result["code"], "login_proxy_session_failed")
        self.assertEqual(result["http_status"], 403)
        self.assertEqual(result["evidence"]["stage"], "authorize")
        self.assertTrue(result["retryable"])
        self.assertEqual(len(attempts), 1)
        self.assertNotIn("child_proxy_network_failure", [m for m, _ in events])
        flows[0].submit_export.assert_not_called()
        sleep.assert_not_called()
        mother.invite.assert_not_called()

    def test_local_retry_renews_before_login_and_success_reuses_that_session(self):
        task = self.task(False)
        result, attempts, events, flows, sleep, _ = self.run_login(task, [self.error(), self.error()], markers=["cf-chl-"])
        self.assertTrue(result["ok"])
        self.assertEqual(len(set(attempts)), 3)
        self.assertTrue(all("_country-ph_session-" in url and "_lifetime-1h@" in url for url in attempts))
        self.assertEqual(sleep.call_args_list, [((5,),), ((5,),)])
        renewals = [p for m, p in events if m == "child_login_session_retry"]
        self.assertEqual(len(renewals), 2)
        self.assertEqual(renewals[1]["child_proxy_previous_ref"], renewals[0]["child_proxy_next_ref"])
        self.assertEqual(task["child_proxy"], attempts[-1])
        self.assertEqual(task["child_proxy_session_ref"], renewals[-1]["child_proxy_next_ref"])
        self.assertTrue(all(p["diagnostic"]["evidence"]["challenge"] for p in renewals))
        self.assertNotIn("child_proxy_network_failure", [m for m, _ in events])
        for flow in flows[:-1]:
            flow.submit_export.assert_not_called()
        flows[-1].submit_export.assert_called_once()

    def test_local_retry_exhaustion_does_not_allocate_an_unused_session(self):
        result, attempts, events, _, sleep, _ = self.run_login(self.task(False), [self.error()] * 3, headers={"cf-mitigated": "challenge"})
        self.assertFalse(result["ok"])
        self.assertEqual(len(set(attempts)), 3)
        self.assertEqual([m for m, _ in events].count("child_login_session_retry"), 2)
        self.assertEqual(sleep.call_count, 2)

    def test_lost_renewal_ack_never_uses_old_or_unacknowledged_endpoint(self):
        result, attempts, events, flows, _, _ = self.run_login(self.task(False), [self.error()], ack_error=True)
        self.assertEqual(result["code"], "protocol_failed")
        self.assertEqual(len(attempts), 1)
        self.assertEqual([m for m, _ in events].count("child_login_session_retry"), 1)
        flows[0].submit_export.assert_not_called()

    def test_response_markers_and_reason_do_not_block_scheduled_403_session_retry(self):
        for markers, headers, reason in [
            (["cf-chl-", "challenge-platform", "just a moment"], {}, "chatgpt_authorize_failed"),
            (["access denied"], {}, "chatgpt_authorize_failed"),
            ([], {"cf-mitigated": "challenge"}, "chatgpt_authorize_failed"),
            ([], {}, "passkey_or_challenge"),
            ([], {}, "login_auth_failed"),
        ]:
            with self.subTest(markers=markers, headers=headers, reason=reason):
                result, attempts, events, flows, _, _ = self.run_login(
                    self.task(), [self.error(code=reason)], markers=markers, headers=headers)
                self.assertEqual(result["code"], "login_proxy_session_failed")
                self.assertEqual(result["http_status"], 403)
                self.assertTrue(result["retryable"])
                self.assertEqual(bool(result["evidence"].get("challenge")), bool(markers or headers))
                self.assertEqual(len(attempts), 1)
                flows[0].submit_export.assert_not_called()
                self.assertNotIn("child_proxy_network_failure", [m for m, _ in events])

    def test_explicit_terminal_errors_and_non403_keep_existing_rules(self):
        for error, markers in [
            (self.error(401, "login_auth_failed"), None),
            (self.error(429, "chatgpt_rate_limited"), None),
            (self.error(403, "account_disabled", False), None),
            (self.error(403, "incorrect_password", False), None),
            (self.error(403, "passkey_or_challenge", False), None),
        ]:
            with self.subTest(code=error.code, markers=markers):
                result, attempts, events, _, _, _ = self.run_login(self.task(), [error], markers=markers)
                self.assertNotEqual(result["code"], "login_proxy_session_failed")
                self.assertEqual(len(attempts), 1)
                self.assertNotIn("child_login_session_retry", [m for m, _ in events])

    def test_export_error_with_stale_login_stage_does_not_renew(self):
        result, attempts, events, _, _, _ = self.run_login(self.task(), [], markers=["cf-chl-"], export_error=self.error())
        self.assertNotEqual(result["code"], "login_proxy_session_failed")
        self.assertEqual(len(attempts), 1)
        self.assertNotIn("child_login_session_retry", [m for m, _ in events])

    def test_connect_403_during_login_does_not_globally_cool_provider(self):
        error = runner.core.requests.exceptions.ProxyError("CONNECT tunnel failed, response 403", code=56)
        result, attempts, events, _, _, _ = self.run_login(self.task(), [error])
        self.assertEqual(result["code"], "login_proxy_session_failed")
        self.assertEqual(result["evidence"]["proxy_http_status"], 403)
        self.assertNotIn("child_proxy_network_failure", [m for m, _ in events])

    def phone_error(self):
        return self.error(0, "phone_verification_skipped", False)

    def test_phone_after_password_or_mfa_uses_scheduled_retry_with_original_evidence(self):
        for stage in ("password", "mfa"):
            with self.subTest(stage=stage):
                task, events = self.task(), []
                task["settings"].update(query_personal_plan=False)
                with PasswordOfferProxy(task) as fixture:
                    reply = fixture.reply
                    def phone_reply(role, method, url, headers, raw):
                        response = reply(role, method, url, headers, raw)
                        if url.path == f"/api/accounts/{stage}/verify":
                            return 200, {"page": {"type": "phone_verification"}}, {}
                        return response
                    fixture.reply = phone_reply
                    result = runner.execute(task, checkpoint=lambda method, *args: events.append(method))
                    self.assertFalse(fixture.errors)
                    self.assertFalse(any("export_and_deactivate" in p for _, _, p, *_ in fixture.records))
                self.assertEqual(result["code"], "login_proxy_session_failed")
                self.assertTrue(result["retryable"])
                self.assertEqual(result["http_status"], 200)
                self.assertEqual(result["evidence"]["reason"], "phone_verification_skipped")
                self.assertEqual(events.count("login"), 1)
                self.assertNotIn("child_proxy_network_failure", events)

    def test_phone_local_retry_persists_new_session_before_success(self):
        task = self.task(False)
        result, attempts, events, flows, sleep, mother = self.run_login(task, [self.phone_error()], last_status=200)
        self.assertTrue(result["ok"])
        self.assertEqual(len(set(attempts)), 2)
        renewals = [p for m, p in events if m == "child_login_session_retry"]
        self.assertEqual(len(renewals), 1)
        self.assertEqual(renewals[0]["diagnostic"]["evidence"]["reason"], "phone_verification_skipped")
        self.assertEqual(renewals[0]["diagnostic"]["http_status"], 200)
        self.assertEqual(task["child_proxy"], attempts[-1])
        flows[0].submit_export.assert_not_called()
        flows[1].submit_export.assert_called_once()
        sleep.assert_called_once_with(5)
        mother.invite.assert_not_called()
        self.assertNotIn("child_proxy_network_failure", [m for m, _ in events])

    def test_phone_local_retry_respects_budget_and_ack_failure(self):
        for ack_error in (False, True):
            with self.subTest(ack_error=ack_error):
                result, attempts, events, flows, sleep, _ = self.run_login(
                    self.task(False), [self.phone_error()] * 3, ack_error=ack_error, last_status=200)
                self.assertFalse(result["ok"])
                self.assertEqual(len(set(attempts)), 1 if ack_error else 3)
                self.assertEqual([m for m, _ in events].count("child_login_session_retry"), 1 if ack_error else 2)
                self.assertEqual(sleep.call_count, 1 if ack_error else 2)
                self.assertEqual(result["code"], "protocol_failed" if ack_error else "login_proxy_session_failed")
                for flow in flows:
                    flow.submit_export.assert_not_called()

    def test_phone_error_outside_login_does_not_start_session_retry(self):
        result, attempts, events, _, _, _ = self.run_login(self.task(), [], export_error=self.phone_error())
        self.assertNotEqual(result["code"], "login_proxy_session_failed")
        self.assertEqual(len(attempts), 1)
        self.assertNotIn("child_login_session_retry", [m for m, _ in events])


if __name__ == "__main__":
    unittest.main()
