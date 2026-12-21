from __future__ import annotations
import asyncio
import json
import xml.etree.ElementTree as ET
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from slidge_whatsapp.linking import (
    LinkingError, LinkingSession, RosterRateLimited, install, install_session,
    roster_retry_after, state,
)
from slidge_whatsapp.group import Bookmarks

PNG = b"\x89PNG\r\n\x1a\nfictional"

class LinkingOwnerTests(unittest.IsolatedAsyncioTestCase):
    def session(self):
        session = SimpleNamespace(
            whatsapp=SimpleNamespace(Disconnect=Mock(), PairPhone=Mock(return_value="ABCD-1234")),
            xmpp=SimpleNamespace(login_wrap=AsyncMock()), logged=False, is_logging_in=False,
        )
        return session, LinkingSession(session)

    async def test_start_is_idempotent_and_retires_a_finished_attempt(self):
        session, owner = self.session()
        pending = asyncio.Event()
        session.xmpp.login_wrap = AsyncMock(side_effect=lambda _: pending.wait())

        async def login(_):
            await pending.wait()

        session.xmpp.login_wrap.side_effect = login
        await owner.start("fixture-request")
        attempt = owner.attempt
        await owner.start("fixture-request")
        await owner.start("another-resource")
        self.assertEqual(owner.attempt, attempt)
        await asyncio.sleep(0)
        session.xmpp.login_wrap.assert_awaited_once()
        owner.change("connection_error", "fixture")
        # A finished attempt cannot be reopened by its own token...
        with self.assertRaisesRegex(LinkingError, "stale_request"):
            await owner.start("fixture-request")
        session.whatsapp.Disconnect.assert_not_called()
        # ...and a new request retires it (Disconnect, never Logout) in one round trip.
        await owner.start("new-request")
        session.whatsapp.Disconnect.assert_called_once()
        self.assertNotEqual(owner.attempt, attempt)
        self.assertEqual(owner.phase, "connecting")
        self.assertFalse(hasattr(session.whatsapp, "Logout"))
        await asyncio.sleep(0)
        self.assertEqual(session.xmpp.login_wrap.await_count, 2)
        replacement = owner.attempt
        await owner.cancel(replacement)
        self.assertEqual(owner.phase, "canceled")
        self.assertEqual(session.whatsapp.Disconnect.call_count, 2)
        await owner.cancel(replacement)
        self.assertEqual(session.whatsapp.Disconnect.call_count, 2)

    async def test_failed_cancel_retains_attempt_and_never_logs_out(self):
        session, owner = self.session()
        owner.reserve()
        attempt = owner.attempt
        session.whatsapp.Disconnect.side_effect = RuntimeError("fixture failure")
        with self.assertRaisesRegex(LinkingError, "cancel_failed"):
            await owner.cancel(attempt)
        self.assertEqual(owner.attempt, attempt)
        self.assertEqual(owner.reason, "cancel_failed")
        self.assertFalse(hasattr(session.whatsapp, "Logout"))

    async def test_cancel_rejects_other_attempt_and_authenticated_session(self):
        session, owner = self.session()
        owner.reserve()
        with self.assertRaisesRegex(LinkingError, "stale_attempt"):
            await owner.cancel("other")
        owner.authenticated = True
        with self.assertRaisesRegex(LinkingError, "already_connected"):
            await owner.cancel(owner.attempt)
        session.whatsapp.Disconnect.assert_not_called()

    async def test_phone_waits_for_current_native_ready_and_rejects_expired_qr(self):
        session, owner = self.session()
        owner.reserve()
        task = asyncio.create_task(owner.phone(owner.attempt, "+12025550100"))
        await asyncio.sleep(0)
        session.whatsapp.PairPhone.assert_not_called()
        owner.qr_deadline = owner.clock() + 5
        owner.ready.set()
        self.assertEqual(await task, "ABCD-1234")
        session.whatsapp.PairPhone.assert_called_once_with("+12025550100")
        owner.qr_deadline = 0
        with self.assertRaisesRegex(LinkingError, "expired"):
            await owner.phone(owner.attempt, "+12025550100")

    async def test_qr_rotation_keeps_exact_expiry_and_cancel_ignores_late_qr(self):
        _, owner = self.session()
        owner.clock = lambda: 100.0
        image = SimpleNamespace(save=lambda stream, **_: stream.write(PNG))
        with patch.dict("sys.modules", {"qrcode": SimpleNamespace(make=lambda _: image)}):
            await owner.received_qr(json.dumps({"code": "fictional-one", "ttl": 60}))
            self.assertEqual(owner.qr_deadline, 160)
            await owner.received_qr(json.dumps({"code": "fictional-two", "ttl": 20}))
            self.assertEqual(owner.qr_deadline, 120)
            self.assertEqual(owner.qr_revision, 2)
            self.assertEqual(owner.qr, PNG)
            owner.change("canceled")
            await owner.received_qr(json.dumps({"code": "late", "ttl": 60}))
            self.assertEqual(owner.qr, b"")
            self.assertEqual(owner.phase, "canceled")

    async def test_phone_retry_reuses_code_without_changing_phone(self):
        session, owner = self.session()
        owner.reserve()
        owner.ready.set()
        owner.qr_deadline = owner.clock() + 60
        one = await owner.phone(owner.attempt, "+12025550100")
        two = await owner.phone(owner.attempt, "+12025550100")
        self.assertEqual(one, two)
        session.whatsapp.PairPhone.assert_called_once()
        with self.assertRaisesRegex(LinkingError, "cancel_required"):
            await owner.phone(owner.attempt, "+12025550101")

    async def test_cancel_is_not_blocked_by_phone_readiness_wait(self):
        _, owner = self.session()
        owner.reserve()
        pending = asyncio.create_task(owner.phone(owner.attempt, "+12025550100"))
        await asyncio.sleep(0)
        await asyncio.wait_for(owner.cancel(owner.attempt), 1)
        self.assertEqual(owner.phase, "canceled")
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)

    async def test_sync_failure_does_not_revoke_authenticated_transport(self):
        _, owner = self.session()
        owner.authenticated = True
        owner.change("connected")
        owner.sync_error = True
        snapshot = owner.snapshot()
        self.assertEqual(snapshot["authenticated"], "1")
        self.assertEqual(snapshot["sync"], "error")

    async def test_authentication_wait_has_a_bounded_deadline(self):
        _, owner = self.session()
        owner.reserve()
        owner.clock = lambda: owner.changed_at + 191
        self.assertEqual(owner.snapshot()["phase"], "connecting")  # A read never mutates.
        owner.expire_if_due()
        self.assertEqual(owner.snapshot()["phase"], "connection_error")
        self.assertEqual(owner.reason, "connection_timeout")

    async def test_pair_success_is_not_authentication_and_hooks_are_preserved(self):
        calls = []

        class Session:
            async def login(self):
                return "connected"

            async def on_wa_qr(self, value):
                calls.append("qr")

            async def on_wa_pair(self, value):
                calls.append("persist-device")

            async def on_wa_connect(self, value):
                calls.append("existing-contact-voice-hooks")

            async def logout(self):
                calls.append("existing-logout")

            async def on_wa_logged_out(self, value):
                calls.append("existing-unlinked")

        install_session(Session)
        session = Session()
        await session.on_wa_pair("fictional-device")
        self.assertEqual(state(session).phase, "paired")
        self.assertFalse(state(session).authenticated)
        self.assertEqual(calls, ["persist-device"])
        await session.on_wa_connect(SimpleNamespace(Error="", JID="fixture@example.invalid"))
        self.assertTrue(state(session).authenticated)
        self.assertIn("existing-contact-voice-hooks", calls)
        await session.on_wa_connect(SimpleNamespace(Error="can-link:disconnected", JID=""))
        self.assertFalse(state(session).authenticated)
        self.assertEqual(state(session).phase, "connecting")
        await session.on_wa_logged_out(SimpleNamespace())
        self.assertEqual(state(session).phase, "logged_out")
        self.assertEqual(calls[-1], "existing-unlinked")
        pending = state(session).task = asyncio.create_task(asyncio.Event().wait())
        await session.logout()
        self.assertTrue(pending.cancelled())
        self.assertEqual(calls[-1], "existing-logout")

class LinkingSyncRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def gateway(self, *, authenticated=True, failures=1, contacts_failed=False):
        class Session:
            login = on_wa_qr = on_wa_pair = on_wa_connect = logout = on_wa_logged_out = AsyncMock()

        class Gateway(SimpleNamespace):
            def __getitem__(self, _):
                return SimpleNamespace(add_feature=Mock())

        loop = asyncio.get_running_loop()
        contacts = SimpleNamespace(ready=loop.create_future(), _fill=AsyncMock())
        groups = SimpleNamespace(ready=loop.create_future(), fill=AsyncMock())
        store = SimpleNamespace(session=Mock(return_value=Mock(__enter__=Mock(),
                                                             __exit__=Mock(return_value=False))))
        gateway = Gateway(default_ns="jabber:component:accept", GROUPS=True, store=store,
                          register_handler=Mock())
        session = SimpleNamespace(xmpp=gateway, contacts=contacts, bookmarks=groups,
                                  logged=True, is_logging_in=True, send_gateway_status=Mock())
        owner = state(session)
        owner.authenticated = authenticated
        owner.change("connected" if authenticated else "connecting")
        fill = contacts._fill if contacts_failed else groups.fill
        fill.side_effect = [RuntimeError("fixture groups timeout")] * failures + [None]
        if not contacts_failed:
            contacts.ready.set_result(True)

        async def original(_):
            await fill()
            return "fixture original result"

        gateway.login_wrap = AsyncMock(side_effect=original)
        original_login = gateway.login_wrap
        with patch.dict("sys.modules", {"tools.session": SimpleNamespace(Session=Session)}):
            install(gateway)
        return gateway, session, owner, original_login

    async def test_post_auth_sync_failure_does_not_escape_and_recovers_without_login(self):
        for contacts_failed in (False, True):
            with self.subTest(contacts_failed=contacts_failed):
                gateway, session, owner, original = self.gateway(contacts_failed=contacts_failed)
                sleeps = []

                async def sleep(delay, sleeps=sleeps):
                    sleeps.append(delay)

                with patch("slidge_whatsapp.linking.asyncio.sleep", side_effect=sleep):
                    await gateway.login_wrap(session)
                    self.assertTrue(owner.authenticated)
                    self.assertEqual(owner.snapshot()["sync"], "error")
                    self.assertFalse(session.is_logging_in)
                    await owner.sync_task
                self.assertEqual(sleeps, [30])
                self.assertEqual(owner.snapshot()["sync"], "ready")
                self.assertTrue(session.logged)
                session.send_gateway_status.assert_called_once_with("Logged in", show="chat")
                original.assert_awaited_once()

    async def test_failed_auth_still_raises_without_retry(self):
        gateway, session, owner, _ = self.gateway(authenticated=False)
        with self.assertRaises(RuntimeError):
            await gateway.login_wrap(session)
        self.assertFalse(owner.authenticated)
        self.assertIsNone(getattr(owner, "sync_task", None))
        self.assertFalse(session.is_logging_in)

    async def test_rate_limit_recovers_after_old_budget_with_capped_slow_retries(self):
        gateway, session, owner, original = self.gateway()
        session.bookmarks.fill.side_effect = [
            RuntimeError("failed getting groups: info query returned status 429: rate-overlimit")
        ] * 6 + [None]
        sleep = AsyncMock()
        with patch("slidge_whatsapp.linking.asyncio.sleep", sleep):
            await gateway.login_wrap(session)
            self.assertEqual(owner.snapshot()["sync"], "error")
            await owner.sync_task
        self.assertEqual([c.args[0] for c in sleep.await_args_list],
                         [300, 600, 1200, 1800, 1800, 1800])
        self.assertEqual(owner.snapshot()["sync"], "ready")
        session.contacts._fill.assert_not_awaited()
        self.assertEqual(session.bookmarks.fill.await_count, 7)
        original.assert_awaited_once()

    async def test_rate_limit_preserves_cooldown_and_cancels_on_disconnect(self):
        gateway, session, owner, original = self.gateway()
        session.bookmarks.fill.side_effect = RosterRateLimited(900)
        entered = asyncio.Event()

        async def sleep(delay):
            self.assertEqual(delay, 900)
            entered.set()
            await asyncio.Event().wait()

        with patch("slidge_whatsapp.linking.asyncio.sleep", side_effect=sleep):
            await gateway.login_wrap(session)
            task = owner.sync_task
            owner.retry_sync()
            self.assertIs(owner.sync_task, task)
            await entered.wait()
            self.assertEqual(owner.snapshot()["sync"], "error")
            owner.authenticated = False
            owner.change("connecting", "disconnected")
            await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        self.assertFalse(session.bookmarks.ready.done())
        session.bookmarks.fill.assert_awaited_once()
        original.assert_awaited_once()

    async def test_real_group_fill_recovers_readiness_after_repeated_native_429(self):
        gateway, session, owner, original = self.gateway()
        session.whatsapp = SimpleNamespace(GetGroups=Mock(side_effect=[RuntimeError(
            "failed getting groups: info query returned status 429: rate-overlimit"
        )] * 4 + [["fictional-group"]]))
        session.bookmarks.session = session
        session.bookmarks.add_whatsapp_group = AsyncMock()

        async def fill():
            await Bookmarks.fill(session.bookmarks)

        session.bookmarks.fill.side_effect = fill
        delays = []

        async def sleep(delay):
            self.assertFalse(session.bookmarks.ready.done())
            self.assertEqual(owner.snapshot()["sync"], "error")
            delays.append(delay)
            # Advance only the private cooldown, never the event loop clock.
            session.bookmarks._can_group_retry_at = 0

        with patch("slidge_whatsapp.linking.asyncio.sleep", side_effect=sleep):
            await gateway.login_wrap(session)
            await owner.sync_task
        self.assertEqual(delays, [300, 600, 1200, 1800])
        self.assertEqual(owner.snapshot()["sync"], "ready")
        self.assertEqual(session.whatsapp.GetGroups.call_count, 5)
        session.bookmarks.add_whatsapp_group.assert_awaited_once_with("fictional-group")
        original.assert_awaited_once()

    async def test_only_exact_rate_limit_gets_slow_recovery(self):
        for message in ("status 429: other", "rate-overlimit", "fixture timeout 429"):
            self.assertEqual(roster_retry_after(RuntimeError(message)), 0)

    async def test_snapshot_does_not_acknowledge_failed_or_cancelled_futures(self):
        for failure in ("cancel", "exception", "false"):
            with self.subTest(failure=failure):
                _, session, owner, _ = self.gateway()
                if failure == "cancel":
                    session.bookmarks.ready.cancel()
                elif failure == "exception":
                    session.bookmarks.ready.set_exception(RuntimeError("fixture"))
                else:
                    session.bookmarks.ready.set_result(False)
                self.assertNotEqual(owner.snapshot()["sync"], "ready")

    async def test_retries_are_bounded_and_exhaustion_stays_in_error(self):
        gateway, session, owner, original = self.gateway(failures=4)
        sleep = AsyncMock()
        with patch("slidge_whatsapp.linking.asyncio.sleep", sleep):
            await gateway.login_wrap(session)
            await owner.sync_task
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [30, 60, 120])
        self.assertEqual(session.bookmarks.fill.await_count, 4)
        self.assertEqual(owner.snapshot()["sync"], "error")
        self.assertTrue(owner.authenticated)
        self.assertFalse(session.bookmarks.ready.done())
        original.assert_awaited_once()

    async def test_logout_disconnect_and_new_attempt_cancel_retry_without_relogging(self):
        for action in ("logged_out", "connecting", "new_attempt"):
            with self.subTest(action=action):
                gateway, session, owner, original = self.gateway(failures=4)
                gate = asyncio.Event()
                entered = asyncio.Event()

                async def sleep(_, entered=entered, gate=gate):
                    entered.set()
                    await gate.wait()

                with patch("slidge_whatsapp.linking.asyncio.sleep", side_effect=sleep):
                    await gateway.login_wrap(session)
                    task = owner.sync_task
                    await entered.wait()
                    if action == "new_attempt":
                        owner.reserve()
                    else:
                        owner.authenticated = False
                        owner.change(action)
                    await asyncio.gather(task, return_exceptions=True)
                self.assertTrue(task.cancelled())
                self.assertEqual(session.bookmarks.fill.await_count, 1)
                original.assert_awaited_once()

    async def test_duplicate_failure_shares_one_retry_and_stale_result_cannot_mark_ready(self):
        gateway, session, owner, _ = self.gateway(failures=4)
        gate = asyncio.Event()
        with patch("slidge_whatsapp.linking.asyncio.sleep", side_effect=lambda _: gate.wait()):
            await gateway.login_wrap(session)
            task = owner.sync_task
            await gateway.login_wrap(session)
            self.assertIs(task, owner.sync_task)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        gateway, session, owner, _ = self.gateway()

        async def stale_result():
            owner.attempt = "replacement-attempt"

        with patch("slidge_whatsapp.linking.asyncio.sleep", new_callable=AsyncMock):
            await gateway.login_wrap(session)
            session.bookmarks.fill.side_effect = stale_result
            await owner.sync_task
        self.assertFalse(session.bookmarks.ready.done())
        self.assertTrue(owner.sync_error)

    async def test_cancelled_readiness_is_not_falsely_reported_ready(self):
        gateway, session, owner, _ = self.gateway()
        session.bookmarks.ready.cancel()
        with patch("slidge_whatsapp.linking.asyncio.sleep", new_callable=AsyncMock):
            await gateway.login_wrap(session)
            await owner.sync_task
        self.assertEqual(owner.snapshot()["sync"], "error")

    async def test_successful_login_keeps_original_result_and_has_no_retry(self):
        gateway, session, owner, original = self.gateway(failures=0)
        result = await gateway.login_wrap(session)
        self.assertEqual(result, "fixture original result")
        self.assertIsNone(owner.sync_task)
        self.assertFalse(owner.sync_error)
        original.assert_awaited_once()

class GroupListRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def bookmarks(self):
        session = SimpleNamespace(whatsapp=SimpleNamespace(GetGroups=Mock(return_value=[])))
        owner = state(session)
        owner.authenticated = True
        owner.attempt = "fictional-attempt"
        return SimpleNamespace(session=session, add_whatsapp_group=AsyncMock())

    async def test_duplicate_fill_and_cancelled_waiter_share_native_work(self):
        groups = self.bookmarks()
        entered, release = asyncio.Event(), asyncio.Event()

        async def native(_):
            entered.set()
            await release.wait()
            return ["fictional-group"]

        with patch("slidge_whatsapp.group.asyncio.to_thread", side_effect=native) as worker:
            first = asyncio.create_task(Bookmarks.fill(groups))
            await entered.wait()
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            second = asyncio.create_task(Bookmarks.fill(groups))
            release.set()
            await second
            await Bookmarks.fill(groups)
        worker.assert_awaited_once()
        groups.add_whatsapp_group.assert_awaited_once_with("fictional-group")

    async def test_rate_limit_cooldown_no_extra_queries_and_account_isolation(self):
        groups, other = self.bookmarks(), self.bookmarks()
        groups.session.whatsapp.GetGroups.side_effect = RuntimeError(
            "failed getting groups: info query returned status 429: rate-overlimit")
        for delay in (300, 600, 1200, 1800, 1800):
            groups._can_group_retry_at = 0
            with self.assertRaises(RosterRateLimited) as caught:
                await Bookmarks.fill(groups)
            self.assertEqual(caught.exception.retry_after, delay)
            self.assertFalse(hasattr(groups, "_can_group_filled_until"))
            calls = groups.session.whatsapp.GetGroups.call_count
            with self.assertRaises(RosterRateLimited):
                await Bookmarks.fill(groups)
            self.assertEqual(groups.session.whatsapp.GetGroups.call_count, calls)
        await Bookmarks.fill(other)
        other.session.whatsapp.GetGroups.assert_called_once()
        groups.session.whatsapp.GetGroups.side_effect = None
        groups._can_group_retry_at = 0
        await Bookmarks.fill(groups)
        self.assertEqual(groups._can_group_backoff, 0)
        self.assertEqual(groups._can_group_retry_at, 0)

    async def test_success_cache_expires_and_is_not_reused_by_new_attempt(self):
        groups = self.bookmarks()
        await Bookmarks.fill(groups)
        await Bookmarks.fill(groups)
        self.assertEqual(groups.session.whatsapp.GetGroups.call_count, 1)
        groups._can_group_filled_until = 0
        await Bookmarks.fill(groups)
        self.assertEqual(groups.session.whatsapp.GetGroups.call_count, 2)
        groups.session._can_linking.attempt = "fictional-new-attempt"
        await Bookmarks.fill(groups)
        self.assertEqual(groups.session.whatsapp.GetGroups.call_count, 3)

    async def test_cancelled_attempt_cannot_apply_native_result_or_cache_success(self):
        for action in ("disconnect", "new_attempt"):
            with self.subTest(action=action):
                groups = self.bookmarks()

                async def native(_, groups=groups, action=action):
                    if action == "disconnect":
                        groups.session._can_linking.authenticated = False
                    else:
                        groups.session._can_linking.attempt = "replacement"
                    return ["fictional-group"]

                with patch("slidge_whatsapp.group.asyncio.to_thread", side_effect=native):
                    with self.assertRaisesRegex(RuntimeError, "Roster session changed"):
                        await Bookmarks.fill(groups)
                groups.add_whatsapp_group.assert_not_awaited()
                self.assertFalse(hasattr(groups, "_can_group_filled_until"))

    async def test_unrelated_failure_keeps_its_type_and_does_not_start_cooldown(self):
        groups = self.bookmarks()
        groups.session.whatsapp.GetGroups.side_effect = ValueError("fictional error")
        with self.assertRaisesRegex(ValueError, "fictional error"):
            await Bookmarks.fill(groups)
        self.assertFalse(hasattr(groups, "_can_group_retry_at"))


class LinkingHardeningTests(unittest.IsolatedAsyncioTestCase):
    """Behaviour added with the client contract: hints, phone errors, cancel races."""

    def session(self):
        sent = []
        xmpp = SimpleNamespace(
            login_wrap=AsyncMock(), boundjid=SimpleNamespace(bare="whatsapp.example.invalid"),
        )

        def make_message(**kwargs):
            message = SimpleNamespace(xml=ET.Element("message"), kwargs=kwargs)
            message.send = lambda: sent.append(message)
            return message

        xmpp.make_message = make_message
        session = SimpleNamespace(
            whatsapp=SimpleNamespace(Disconnect=Mock(), PairPhone=Mock(return_value="ABCD-1234")),
            xmpp=xmpp, logged=False, is_logging_in=False,
            user_jid=SimpleNamespace(bare="owner@example.invalid"),
        )
        return session, LinkingSession(session), sent

    async def test_changes_send_one_debounced_bodyless_hint_without_secrets(self):
        _, owner, sent = self.session()
        owner.reserve()
        owner.change("needs_qr")
        owner.qr = PNG
        await asyncio.sleep(0)
        self.assertEqual(len(sent), 1)
        message = sent[0]
        self.assertEqual(message.kwargs["mto"], "owner@example.invalid")
        self.assertEqual(message.kwargs["mtype"], "normal")
        tags = [child.tag for child in message.xml]
        self.assertIn("{urn:can:whatsapp:linking:1}state", tags)
        self.assertIn("{urn:xmpp:hints}no-store", tags)
        self.assertIn("{urn:xmpp:hints}no-permanent-store", tags)
        self.assertIsNone(message.xml.find("body"))
        state_el = message.xml.find("{urn:can:whatsapp:linking:1}state")
        self.assertEqual(state_el.get("attempt"), owner.attempt)
        self.assertEqual(set(state_el.attrib), {"version", "attempt", "revision"})

    async def test_invalid_phone_is_rejected_before_touching_the_attempt(self):
        session, owner, _ = self.session()
        owner.reserve()
        for bad in ("", "12345", "+52 55 0000 0000", "+1234567890123456", "abc1234567"):
            with self.assertRaisesRegex(LinkingError, "invalid_phone"):
                await owner.phone(owner.attempt, bad)
        session.whatsapp.PairPhone.assert_not_called()
        self.assertEqual(owner.phase, "connecting")

    async def test_phone_on_ended_or_paired_attempt_fails_immediately(self):
        _, owner, _ = self.session()
        owner.reserve()
        owner.change("paired")
        with self.assertRaisesRegex(LinkingError, "already_paired"):
            await asyncio.wait_for(owner.phone(owner.attempt, "+12025550100"), 1)
        owner.change("connection_error", "fixture")
        with self.assertRaisesRegex(LinkingError, "attempt_ended"):
            await asyncio.wait_for(owner.phone(owner.attempt, "+12025550100"), 1)

    async def test_rejected_number_keeps_live_attempt_and_allows_another_number(self):
        session, owner, _ = self.session()
        owner.reserve()
        owner.change("needs_qr")
        owner.ready.set()
        owner.qr_deadline = owner.clock() + 60
        attempt = owner.attempt
        session.whatsapp.PairPhone.side_effect = RuntimeError("fixture rejection")
        with self.assertRaisesRegex(LinkingError, "phone_pair_failed"):
            await owner.phone(attempt, "+12025550100")
        self.assertEqual((owner.attempt, owner.phase), (attempt, "needs_qr"))
        session.whatsapp.PairPhone.side_effect = None
        self.assertEqual(await owner.phone(attempt, "+12025550101"), "ABCD-1234")
        self.assertEqual(owner.phase, "needs_pair_code")

    async def test_pair_during_cancel_is_reported_and_new_qr_is_not_implied(self):
        calls = []

        class Session:
            async def login(self):
                return "connected"

            async def on_wa_qr(self, value):
                pass

            async def on_wa_pair(self, value):
                calls.append("persist-device")

            async def on_wa_connect(self, value):
                pass

            async def logout(self):
                pass

            async def on_wa_logged_out(self, value):
                pass

        install_session(Session)
        session = Session()
        owner = state(session)
        owner.reserve()
        owner.change("canceled")
        await session.on_wa_pair("fictional-device")
        self.assertEqual((owner.phase, owner.reason), ("canceled", "paired_after_cancel"))
        self.assertEqual(calls, ["persist-device"])

    async def test_manual_sync_requires_connection_and_only_retries_on_error(self):
        _, owner, _ = self.session()
        with self.assertRaisesRegex(LinkingError, "not_connected"):
            owner.request_sync()
        owner.authenticated = True
        owner.change("connected")
        owner.request_sync()
        self.assertIsNone(owner.sync_task)
        owner.sync_error = True
        with patch.object(owner, "retry_sync") as retry:
            owner.request_sync()
        retry.assert_called_once_with(delays=(0,))


class PostLinkSyncTests(unittest.IsolatedAsyncioTestCase):
    """Post-link sync audit: E2, E3, E8, P1, P4, M4 and the history contract (E1/M1)."""

    def owner(self, clock=None):
        loop = asyncio.get_running_loop()
        session = SimpleNamespace(
            contacts=SimpleNamespace(ready=loop.create_future(), _fill=AsyncMock()),
            bookmarks=SimpleNamespace(ready=loop.create_future(), fill=AsyncMock()),
            xmpp=SimpleNamespace(GROUPS=True), user_jid=SimpleNamespace(bare="owner@example.invalid"),
            send_gateway_status=Mock(), is_logging_in=False,
        )
        owner = LinkingSession(session, clock=clock) if clock else LinkingSession(session)
        session._can_linking = owner
        return session, owner

    async def test_manual_retry_and_each_failure_are_announced_with_remaining_cooldown(self):
        now = [1000.0]
        session, owner = self.owner(clock=lambda: now[0])
        owner.attempt = "fictional-attempt"
        owner.authenticated = True
        owner.change("connected")
        session.contacts.ready.set_result(True)
        owner.sync_error = True
        owner._set_rate_limit(900)
        gate, entered, sleeps = asyncio.Event(), asyncio.Event(), []

        async def sleep(delay):
            # The patch replaces asyncio.sleep globally: never call it from the test.
            sleeps.append(delay)
            entered.set()
            await gate.wait()

        revision = owner.revision
        with patch("slidge_whatsapp.linking.asyncio.sleep", side_effect=sleep):
            now[0] += 600  # The cooldown already ran for 10 of its 15 minutes.
            owner.request_sync()
            await entered.wait()
            self.assertGreater(owner.revision, revision)  # The request is never silent.
            self.assertEqual(sleeps, [300])  # Only what remains, never the whole 900 s.
            snap = owner.snapshot()
            self.assertEqual(snap["sync"], "error")
            self.assertEqual(snap["sync_retry_in"], "300")
            revision = owner.revision
            session.bookmarks.fill.side_effect = RuntimeError("fixture groups timeout")
            gate.set()
            await owner.sync_task
        self.assertGreater(owner.revision, revision)  # The failed attempt is visible.
        self.assertEqual(owner.snapshot()["sync_reason"], "failed")

    async def test_disconnect_during_first_sync_is_retried_on_reconnect(self):
        calls = []

        class Session:
            async def login(self):
                return "connected"

            async def on_wa_qr(self, value): ...
            async def on_wa_pair(self, value): ...
            async def on_wa_connect(self, value):
                calls.append("connect")
            async def logout(self): ...
            async def on_wa_logged_out(self, value): ...

        install_session(Session)
        loop = asyncio.get_running_loop()
        session = Session()
        session.contacts = SimpleNamespace(ready=loop.create_future())
        session.contacts.ready.set_result(True)
        session.bookmarks = SimpleNamespace(ready=loop.create_future())
        session.xmpp = SimpleNamespace(GROUPS=True)
        session.is_logging_in = True
        owner = state(session)
        owner.reserve()
        with patch.object(owner, "retry_sync") as retry:
            await session.on_wa_connect(SimpleNamespace(Error="", JID="15550001111@s.whatsapp.net"))
            retry.assert_not_called()  # The running login_wrap owns the first fill.
            await session.on_wa_connect(SimpleNamespace(Error="can-link:disconnected", JID=""))
            session.is_logging_in = False  # The interrupted login_wrap has returned.
            await session.on_wa_connect(SimpleNamespace(Error="", JID="15550001111@s.whatsapp.net"))
            retry.assert_called_once_with()
        self.assertTrue(owner.sync_error)
        self.assertEqual(owner.snapshot()["sync"], "error")  # Manual retry is available.

    async def test_interrupted_first_sync_is_pending_not_a_failed_login(self):
        class Gateway(SimpleNamespace):
            def __getitem__(self, _):
                return SimpleNamespace(add_feature=Mock())

        session, owner = self.owner()
        owner.reserve()
        owner.connected_attempt = owner.attempt  # Native Connect arrived for this attempt.

        async def original(_):
            owner.authenticated = False  # Then the transport dropped mid-fill.
            raise RuntimeError("Roster session changed")

        gateway = Gateway(default_ns="jabber:component:accept", GROUPS=True,
                          register_handler=Mock(), login_wrap=AsyncMock(side_effect=original))
        session.logged = True
        install(gateway)
        result = await gateway.login_wrap(session)
        self.assertIn("pendiente", result)
        self.assertTrue(owner.sync_error)
        self.assertNotEqual(owner.reason, "login_failed")

    async def test_success_hint_identity_and_gateway_without_groups(self):
        _, owner = self.owner()
        self.assertEqual(owner.snapshot().get("identity"), None)
        first = linking_identity(owner.session, "15550001111@s.whatsapp.net")
        again = linking_identity(owner.session, "15550001111:7@s.whatsapp.net")
        other = linking_identity(owner.session, "15550002222@s.whatsapp.net")
        self.assertEqual(first, again)  # Device suffixes do not change the account.
        self.assertNotEqual(first, other)
        self.assertNotIn("15550001111", first)
        owner.authenticated, owner.identity = True, first
        owner.change("connected")
        self.assertEqual(owner.snapshot()["identity"], first)
        owner.session.contacts.ready.set_result(True)
        owner.session.xmpp.GROUPS = False
        owner.session.bookmarks = None
        self.assertEqual(owner.snapshot()["sync"], "ready")

    async def test_successful_login_sends_a_ready_hint(self):
        class Gateway(SimpleNamespace):
            def __getitem__(self, _):
                return SimpleNamespace(add_feature=Mock())

        session, owner = self.owner()
        owner.authenticated = True
        gateway = Gateway(default_ns="jabber:component:accept", GROUPS=True,
                          register_handler=Mock(), login_wrap=AsyncMock(return_value="ok"))
        install(gateway)
        revision = owner.revision
        with patch.object(owner, "notify") as notify:
            self.assertEqual(await gateway.login_wrap(session), "ok")
        notify.assert_called_once_with()
        self.assertGreater(owner.revision, revision)


class HistoryContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_unread_summary_parsing_is_strict(self):
        from slidge_whatsapp.history_state import parse_unread_summary

        def receipt(kind, *ids):
            return SimpleNamespace(Kind=kind, MessageIDs=list(ids))

        self.assertEqual(parse_unread_summary(receipt(100, "can-unread:1:3:0")), (3, False))
        self.assertEqual(parse_unread_summary(receipt(100, "can-unread:1:0:1")), (0, True))
        for bad in (receipt(2, "can-unread:1:3:0"), receipt(100, "can-unread:1:x:0"),
                    receipt(100, "can-unread:1:3:2"), receipt(100), receipt(100, "a", "b")):
            self.assertIsNone(parse_unread_summary(bad))

    async def test_history_scope_marks_only_history_stanzas_and_summary_is_forwarded(self):
        from slidge import can_history
        from slidge.core.mixins.message_maker import MessageMaker
        from slidge_whatsapp import history_state
        from slixmpp import JID, Message

        seen = []

        class Session:
            async def on_wa_message(self, message):
                seen.append(can_history.active())

            async def on_wa_receipt(self, receipt):
                seen.append(("receipt", receipt.Kind))

        history_state.install(Session)
        session = Session()
        await session.on_wa_message(SimpleNamespace(IsHistory=True))
        await session.on_wa_message(SimpleNamespace(IsHistory=False))
        self.assertEqual(seen, [True, False])
        self.assertFalse(can_history.active())

        maker = SimpleNamespace(
            jid=JID("15550001111@whatsapp.example.invalid"), _can_send_carbon=False,
            xmpp=SimpleNamespace(Message=Message), mtype="chat",
            _set_msg_id=lambda *_: None, _add_delay=lambda *_: None,
        )
        tag = f"{{{can_history.NAMESPACE}}}history"
        token = can_history.scope(True)
        try:
            marked = MessageMaker._make_message(maker, mbody="fixture")
        finally:
            can_history.reset(token)
        live = MessageMaker._make_message(maker, mbody="fixture")
        self.assertEqual(len(marked.xml.findall(tag)), 1)
        self.assertIsNone(live.xml.find(tag))

        sent = []
        with patch.object(history_state, "chat_jid_for", AsyncMock(return_value="c@x.invalid")), \
                patch.object(history_state, "send_unread_summary",
                             side_effect=lambda *a: sent.append(a[1:])):
            await session.on_wa_receipt(SimpleNamespace(
                Kind=100, MessageIDs=["can-unread:1:4:0"], Chat=SimpleNamespace(IsGroup=False)))
            await session.on_wa_receipt(SimpleNamespace(Kind=100, MessageIDs=["junk"]))
            await session.on_wa_receipt(SimpleNamespace(Kind=2, MessageIDs=["m1"]))
        self.assertEqual(sent, [("c@x.invalid", 4, False, False)])
        # A malformed summary is dropped; a real receipt still reaches the original.
        self.assertEqual(seen[-1], ("receipt", 2))
        self.assertEqual(sum(1 for s in seen if isinstance(s, tuple)), 1)

    async def test_reactions_carry_the_whatsapp_date(self):
        from datetime import UTC, datetime, timedelta

        from slidge.core.mixins.message_text import TextMessageMixin
        from slidge_whatsapp.session import Session
        from slixmpp import JID, Message
        from slixmpp.plugins.xep_0203.stanza import Delay
        from slixmpp.plugins.xep_0334.stanza import Store
        from slixmpp.xmlstream import register_stanza_plugin

        register_stanza_plugin(Message, Delay)
        register_stanza_plugin(Message, Store)
        old = int(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp())
        recent = int((datetime.now(UTC) - timedelta(seconds=5)).timestamp())

        class Actor(TextMessageMixin):
            jid = JID("15550001111@whatsapp.example.invalid")
            mtype = "chat"
            is_participant = False
            USE_STANZA_ID = _can_send_carbon = False
            session = SimpleNamespace(user=SimpleNamespace(preferences={}))

            def __init__(self, strip):
                self.STRIP_SHORT_DELAY = strip
                self.sent = []
                self.xmpp = SimpleNamespace(
                    Message=Message, boundjid=JID("whatsapp.example.invalid"),
                    plugin={"xep_0444": SimpleNamespace(set_reactions=Mock())})

            def _legacy_to_xmpp(self, legacy_id):
                return [legacy_id]

            def _send(self, stanza, **kwargs):
                self.sent.append((stanza, kwargs))

        def reaction(stamp, body="x", me=False):
            return SimpleNamespace(ID="target", Body=body, Timestamp=stamp,
                                   Actor=SimpleNamespace(IsMe=me))

        async def deliver(message, strip=False):
            actor = Actor(strip)
            await Session.on_wa_msg_reaction(object.__new__(Session), message, actor, None)
            (stanza, kwargs), = actor.sent
            self.assertNotIn("when", kwargs)
            self.assertEqual(kwargs["carbon"], message.Actor.IsMe)
            delay = stanza.xml.find("{urn:xmpp:delay}delay")
            return None if delay is None else datetime.fromisoformat(
                delay.get("stamp").replace("Z", "+00:00"))

        expected = datetime.fromtimestamp(old, tz=UTC)
        for strip in (False, True):
            self.assertEqual(await deliver(reaction(old), strip), expected)
            # A removal and an own reaction are dated too.
            self.assertEqual(await deliver(reaction(old, body="", me=True), strip), expected)
            # Without a WhatsApp date none is invented.
            self.assertIsNone(await deliver(reaction(0), strip))
        # Live: rooms keep the exact date, 1:1 chats omit short delays as for messages.
        self.assertEqual(await deliver(reaction(recent)), datetime.fromtimestamp(recent, tz=UTC))
        self.assertIsNone(await deliver(reaction(recent), strip=True))

    async def test_own_direct_read_is_also_sent_offline_deliverable(self):
        import xml.etree.ElementTree as ET

        from slidge_whatsapp import history_state
        from slixmpp import JID, Message

        READ = 7
        seen = []

        class Session:
            async def on_wa_message(self, message):
                pass

            async def on_wa_receipt(self, receipt):
                seen.append(receipt.Kind)

        history_state.install(Session, READ)
        session = Session()
        contact = SimpleNamespace(jid=JID("15550001111@whatsapp.example.invalid"),
                                  _legacy_to_xmpp=lambda legacy: [f"xmpp-{legacy}"])
        session.contacts = SimpleNamespace(by_legacy_id=AsyncMock(return_value=contact))
        session.user_jid = JID("fixture@example.invalid/res")
        session.xmpp = SimpleNamespace(
            boundjid=JID("whatsapp.example.invalid"),
            make_message=lambda **kw: Message(),
        )

        def receipt(kind=READ, me=True, group=False, ids=("m1",), jid="1555@s.whatsapp.net"):
            return SimpleNamespace(Kind=kind, MessageIDs=list(ids),
                                   Actor=SimpleNamespace(IsMe=me),
                                   Chat=SimpleNamespace(JID=jid, IsGroup=group))

        payloads = []
        with patch.object(history_state, "send_own_read",
                          side_effect=lambda *a: payloads.append(a[1:])):
            await session.on_wa_receipt(receipt())
            # Contacts' reads, groups (synced through XEP-0490) and deliveries are not own reads.
            await session.on_wa_receipt(receipt(me=False))
            await session.on_wa_receipt(receipt(group=True))
            await session.on_wa_receipt(receipt(kind=1))
            await session.on_wa_receipt(receipt(ids=[f"m{i}" for i in range(15)]))
        self.assertEqual(seen, [READ, READ, READ, 1, READ])  # The original always runs.
        self.assertEqual(payloads[0], ("15550001111@whatsapp.example.invalid", "xmpp-m1"))
        self.assertEqual(len(payloads), 1 + history_state.MAX_READ_IDS)
        self.assertEqual(payloads[-1][1], "xmpp-m14")

        # A failure while forwarding never breaks the original receipt handling.
        session.contacts.by_legacy_id = AsyncMock(side_effect=RuntimeError("fixture"))
        await session.on_wa_receipt(receipt())
        self.assertEqual(seen[-1], READ)

        message = Message()
        session.xmpp.make_message = lambda **kw: message
        message.send = Mock()
        history_state.send_own_read(session, "c@whatsapp.example.invalid", "xmpp-m1")
        node = message.xml.find(f"{{{history_state.READ_NAMESPACE}}}read")
        self.assertEqual(node.attrib, {"chat": "c@whatsapp.example.invalid", "id": "xmpp-m1"})
        self.assertEqual(message["body"], "")
        self.assertIsNotNone(message.xml.find("{urn:xmpp:hints}no-permanent-store"))
        self.assertIsNone(message.xml.find("{urn:xmpp:hints}no-store"))  # Offline must keep it.
        message.send.assert_called_once_with()
        self.assertTrue(ET.tostring(message.xml))

    async def test_individual_chats_do_not_wait_for_the_group_list(self):
        from slidge.core.session import BaseSession
        from slidge_whatsapp.readiness import event_requires_groups, stanza_requires_groups
        from slixmpp import JID, Message

        wa = SimpleNamespace(EventContact=1, EventPresence=2, EventMessage=3, EventReceipt=4,
                             EventChatState=5, EventAvatar=6, EventCall=7, EventGroup=8)
        chat = lambda group: SimpleNamespace(Chat=SimpleNamespace(IsGroup=group))  # noqa: E731
        for group in (False, True):
            event = SimpleNamespace(Message=chat(group), Receipt=chat(group),
                                    ChatState=chat(group), Avatar=SimpleNamespace(IsGroup=group))
            for kind in (3, 4, 5, 6):
                self.assertEqual(event_requires_groups(kind, event, wa), group)
        self.assertFalse(event_requires_groups(1, None, wa))
        self.assertFalse(event_requires_groups(2, None, wa))
        self.assertTrue(event_requires_groups(8, None, wa))
        self.assertTrue(event_requires_groups(99, None, wa))
        call = SimpleNamespace(Call=SimpleNamespace(Actor=SimpleNamespace(LID="")))
        self.assertFalse(event_requires_groups(7, call, wa))

        direct = Message(sto=JID("15550001111@whatsapp.example.invalid"), stype="chat")
        room = Message(sto=JID("#120363000000000001@whatsapp.example.invalid"), stype="chat")
        muc = Message(sto=JID("x@whatsapp.example.invalid"), stype="groupchat")
        self.assertFalse(stanza_requires_groups(direct))
        self.assertTrue(stanza_requires_groups(room))
        self.assertTrue(stanza_requires_groups(muc))

        loop = asyncio.get_running_loop()
        fake = SimpleNamespace(ready=loop.create_future(),
                               contacts=SimpleNamespace(ready=loop.create_future()),
                               bookmarks=SimpleNamespace(ready=loop.create_future()))
        fake.ready.set_result(True)
        fake.contacts.ready.set_result(True)
        await BaseSession.wait_for_ready(fake, 0.01, groups=False)  # Does not block.
        with self.assertRaises(Exception):
            await BaseSession.wait_for_ready(fake, 0.01)


def linking_identity(session, jid):
    from slidge_whatsapp.linking import account_identity

    return account_identity(session, jid)


if __name__ == "__main__":
    unittest.main()
