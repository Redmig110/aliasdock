import threading
import unittest
from unittest.mock import MagicMock, patch

from hidemyemail_generator.inbox import InboxConfig
from hidemyemail_generator.inbox import InboxSyncCancelledError
from hidemyemail_generator.inbox_push import (
    ImapIdleUnsupportedError,
    InboxPushService,
    InboxPushSyncError,
    open_idle_mailbox,
    wait_for_idle_change,
)


class FakeIdleMailbox:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.sock = object()
        self.sent = []
        self.tagged_commands = {}
        self.command_completions = []

    def _new_tag(self):
        tag = b"A001"
        self.tagged_commands[tag] = None
        return tag

    def send(self, value):
        self.sent.append(value)

    def _get_response(self):
        return next(self.responses)

    def _check_bye(self):
        return None

    def _command_complete(self, name, tag):
        self.command_completions.append((name, tag))
        return "OK", [b"IDLE completed"]


class ImapIdleProtocolTests(unittest.TestCase):
    def test_detects_exists_and_completes_idle(self):
        mailbox = FakeIdleMailbox([None, b"* 12 EXISTS"])

        changed = wait_for_idle_change(
            mailbox,
            threading.Event(),
            threading.Event(),
            renew_seconds=30,
            selector=lambda read, _write, _error, _timeout: (read, [], []),
        )

        self.assertTrue(changed)
        self.assertEqual(mailbox.sent, [b"A001 IDLE\r\n", b"DONE\r\n"])
        self.assertEqual(mailbox.command_completions, [("IDLE", b"A001")])

    def test_renews_idle_without_reporting_a_change(self):
        mailbox = FakeIdleMailbox([None])

        changed = wait_for_idle_change(
            mailbox,
            threading.Event(),
            threading.Event(),
            renew_seconds=0,
        )

        self.assertFalse(changed)
        self.assertEqual(mailbox.sent[-1], b"DONE\r\n")

    def test_wake_request_completes_idle_without_reporting_server_change(self):
        mailbox = FakeIdleMailbox([None])
        wake_event = threading.Event()
        wake_event.set()

        changed = wait_for_idle_change(
            mailbox,
            threading.Event(),
            threading.Event(),
            wake_event=wake_event,
            renew_seconds=30,
            selector=lambda *_args: self.fail("selector should not be called"),
        )

        self.assertFalse(changed)
        self.assertEqual(mailbox.sent[-1], b"DONE\r\n")

    def test_detects_change_arriving_before_idle_continuation(self):
        mailbox = FakeIdleMailbox([b"* 13 EXISTS", None])

        changed = wait_for_idle_change(
            mailbox,
            threading.Event(),
            threading.Event(),
            renew_seconds=30,
            selector=lambda *_args: self.fail("selector should not be called"),
        )

        self.assertTrue(changed)
        self.assertEqual(mailbox.sent[-1], b"DONE\r\n")

    def test_rejects_server_without_idle_capability(self):
        config = InboxConfig(
            host="imap.example.com",
            port=993,
            username="person@example.com",
            password="app-password",
        )
        mailbox = MagicMock()
        mailbox.capability.return_value = ("OK", [b"IMAP4rev1 UIDPLUS"])

        with patch(
            "hidemyemail_generator.inbox_push.imaplib.IMAP4_SSL",
            return_value=mailbox,
        ):
            with self.assertRaises(ImapIdleUnsupportedError):
                open_idle_mailbox(config)

        mailbox.login.assert_called_once_with(
            "person@example.com",
            "app-password",
        )
        mailbox.logout.assert_called_once()
        mailbox.select.assert_not_called()


class InboxPushServiceTests(unittest.TestCase):
    def setUp(self):
        self.config = InboxConfig(
            host="imap.example.com",
            port=993,
            username="person@example.com",
            password="private-app-password",
            junk_folder="Junk",
        )

    def test_initial_sync_and_idle_change_publish_updates(self):
        events = []
        mailbox = MagicMock()
        sync_folders = []

        def sync_runner(config, **_kwargs):
            sync_folders.append(config.folder)
            return [{"id": 1}] if len(sync_folders) == 1 else []

        service = InboxPushService(
            "inbox.json",
            "mail.db",
            events.append,
            sync_limit=10,
            config_loader=lambda _path: self.config,
            sync_runner=sync_runner,
            mailbox_factory=lambda _config: mailbox,
        )

        idle_calls = 0

        def idle_waiter(_mailbox, stop_event, _reconnect_event, **_kwargs):
            nonlocal idle_calls
            idle_calls += 1
            if idle_calls == 1:
                return True
            stop_event.set()
            return False

        service._idle_waiter = idle_waiter
        service._run()

        update_events = [event for event in events if event["type"] == "inbox_updated"]
        self.assertEqual(
            [(event["reason"], event["inserted"]) for event in update_events],
            [("connected", 1), ("idle", 0)],
        )
        self.assertEqual(
            sync_folders,
            ["INBOX", "Sent Messages", "Junk"] * 2,
        )
        self.assertEqual(update_events[0]["inboxInserted"], 1)
        self.assertEqual(update_events[0]["sentInserted"], 0)
        self.assertEqual(update_events[0]["junkInserted"], 0)
        self.assertIn(
            "connected",
            [event.get("status") for event in events],
        )
        self.assertEqual(events[-1]["status"], "stopped")
        mailbox.logout.assert_called_once()

    def test_requested_outbound_sync_wakes_idle_and_updates_all_mailboxes(self):
        events = []
        sync_folders = []
        mailbox = MagicMock()
        service = InboxPushService(
            "inbox.json",
            "mail.db",
            events.append,
            config_loader=lambda _path: self.config,
            sync_runner=lambda config, **_kwargs: (
                sync_folders.append(config.folder) or []
            ),
            mailbox_factory=lambda _config: mailbox,
        )
        idle_calls = 0

        def idle_waiter(_mailbox, stop_event, _reconnect_event, **_kwargs):
            nonlocal idle_calls
            idle_calls += 1
            if idle_calls == 1:
                service.request_sync(reason="outbound")
                return False
            stop_event.set()
            return False

        service._idle_waiter = idle_waiter
        service._run()

        update_events = [event for event in events if event["type"] == "inbox_updated"]
        self.assertEqual(
            [event["reason"] for event in update_events],
            ["connected", "outbound"],
        )
        self.assertEqual(
            sync_folders,
            ["INBOX", "Sent Messages", "Junk"] * 2,
        )

    def test_periodic_full_sync_updates_sent_and_junk_without_idle_change(self):
        events = []
        sync_folders = []
        mailbox = MagicMock()
        clock = iter([0.0, 0.0, 2.0, 2.0])
        service = InboxPushService(
            "inbox.json",
            "mail.db",
            events.append,
            full_sync_seconds=1.0,
            config_loader=lambda _path: self.config,
            sync_runner=lambda config, **_kwargs: (
                sync_folders.append(config.folder) or []
            ),
            mailbox_factory=lambda _config: mailbox,
            monotonic=lambda: next(clock, 2.0),
        )
        idle_calls = 0

        def idle_waiter(_mailbox, stop_event, _reconnect_event, **_kwargs):
            nonlocal idle_calls
            idle_calls += 1
            if idle_calls == 1:
                return False
            stop_event.set()
            return False

        service._idle_waiter = idle_waiter
        service._run()

        update_events = [event for event in events if event["type"] == "inbox_updated"]
        self.assertEqual(
            [event["reason"] for event in update_events],
            ["connected", "poll"],
        )
        self.assertEqual(
            sync_folders,
            ["INBOX", "Sent Messages", "Junk"] * 2,
        )

    def test_drain_sync_repeats_until_batch_is_short(self):
        events = []
        batches = iter([[{"id": 1}, {"id": 2}], [{"id": 3}]])
        service = InboxPushService(
            "inbox.json",
            "mail.db",
            events.append,
            sync_runner=lambda *_args, **_kwargs: next(batches),
        )

        inserted = service.sync_once(
            self.config,
            2,
            reason="idle",
            drain=True,
        )

        self.assertEqual([row["id"] for row in inserted], [1, 2, 3])
        self.assertEqual(events[-1]["inserted"], 3)

    def test_configured_mailbox_sync_uses_one_config_and_one_update_event(self):
        events = []
        config_loads = []
        sync_calls = []

        def load_latest(path):
            config_loads.append(path)
            return self.config

        def sync_runner(config, **kwargs):
            sync_calls.append((config.folder, kwargs))
            return [{"folder": config.folder}]

        service = InboxPushService(
            "inbox.json",
            "mail.db",
            events.append,
            config_loader=load_latest,
            sync_runner=sync_runner,
        )

        result = service.sync_mailboxes_configured(100, reason="manual")

        self.assertEqual(config_loads, ["inbox.json"])
        self.assertEqual(
            [folder for folder, _kwargs in sync_calls],
            ["INBOX", "Sent Messages", "Junk"],
        )
        self.assertTrue(all(call["cancel_check"] for _folder, call in sync_calls))
        self.assertTrue(all(call["mailbox_observer"] for _folder, call in sync_calls))
        self.assertEqual(len(result.inbox), 1)
        self.assertEqual(len(result.sent), 1)
        self.assertEqual(len(result.junk), 1)
        self.assertIsNone(result.sent_error)
        self.assertIsNone(result.junk_error)
        self.assertEqual(
            [event["type"] for event in events],
            ["inbox_updated"],
        )
        self.assertEqual(events[0]["inserted"], 3)
        self.assertEqual(events[0]["inboxInserted"], 1)
        self.assertEqual(events[0]["sentInserted"], 1)
        self.assertEqual(events[0]["junkInserted"], 1)

    def test_configured_mailbox_sync_treats_sent_failure_as_partial_success(self):
        events = []

        def sync_runner(config, **_kwargs):
            if config.folder == "Sent Messages":
                raise RuntimeError("Sent folder is unavailable")
            return [{"folder": config.folder}]

        service = InboxPushService(
            "inbox.json",
            "mail.db",
            events.append,
            config_loader=lambda _path: self.config,
            sync_runner=sync_runner,
        )

        result = service.sync_mailboxes_configured(100, reason="manual")

        self.assertEqual(len(result.inbox), 1)
        self.assertEqual(result.sent, [])
        self.assertEqual(len(result.junk), 1)
        self.assertEqual(result.sent_error, "Sent folder is unavailable")
        self.assertIsNone(result.junk_error)
        self.assertEqual(events[0]["inserted"], 2)
        self.assertEqual(events[0]["junkInserted"], 1)
        self.assertEqual(events[0]["sentError"], "Sent folder is unavailable")

    def test_configured_mailbox_sync_treats_junk_failure_as_partial_success(self):
        events = []

        def sync_runner(config, **_kwargs):
            if config.folder == "Junk":
                raise RuntimeError("Junk folder is unavailable")
            return [{"folder": config.folder}]

        service = InboxPushService(
            "inbox.json",
            "mail.db",
            events.append,
            config_loader=lambda _path: self.config,
            sync_runner=sync_runner,
        )

        result = service.sync_mailboxes_configured(100, reason="manual")

        self.assertEqual(len(result.inbox), 1)
        self.assertEqual(len(result.sent), 1)
        self.assertEqual(result.junk, [])
        self.assertIsNone(result.sent_error)
        self.assertEqual(result.junk_error, "Junk folder is unavailable")
        self.assertEqual(events[0]["inserted"], 2)
        self.assertEqual(events[0]["junkError"], "Junk folder is unavailable")

    def test_configured_mailbox_sync_skips_disabled_sent_folder(self):
        config = InboxConfig(
            host="imap.example.com",
            port=993,
            username="person@example.com",
            password="app-password",
            sent_folder="",
            junk_folder="",
        )
        folders = []
        service = InboxPushService(
            "inbox.json",
            "mail.db",
            lambda _event: None,
            config_loader=lambda _path: config,
            sync_runner=lambda current, **_kwargs: folders.append(current.folder) or [],
        )

        result = service.sync_mailboxes_configured(100, reason="manual")

        self.assertEqual(folders, ["INBOX"])
        self.assertEqual(result.sent, [])
        self.assertIsNone(result.sent_error)
        self.assertEqual(result.junk, [])
        self.assertIsNone(result.junk_error)

    def test_password_is_redacted_from_status_errors(self):
        service = InboxPushService("inbox.json", "mail.db", lambda _event: None)

        detail = service._safe_error(
            RuntimeError("login failed: private-app-password"),
            self.config,
        )

        self.assertNotIn("private-app-password", detail)
        self.assertIn("***", detail)

    def test_configured_sync_redacts_password_from_actual_config(self):
        latest_config = InboxConfig(
            host="imap.example.com",
            port=993,
            username="latest@example.com",
            password="latest-private-password",
        )

        def sync_runner(_config, **_kwargs):
            raise RuntimeError("server echoed latest-private-password")

        service = InboxPushService(
            "inbox.json",
            "mail.db",
            lambda _event: None,
            config_loader=lambda _path: latest_config,
            sync_runner=sync_runner,
        )

        with self.assertRaises(InboxPushSyncError) as context:
            service.sync_configured(10, reason="manual")

        self.assertNotIn("latest-private-password", str(context.exception))
        self.assertIn("***", str(context.exception))

    def test_reconfigure_interrupts_active_mailbox(self):
        service = InboxPushService("inbox.json", "mail.db", lambda _event: None)
        idle_mailbox = MagicMock()
        sync_mailbox = MagicMock()
        service._set_idle_mailbox(idle_mailbox)
        service._set_sync_mailbox(sync_mailbox)

        service.request_reconnect()

        self.assertTrue(service._reconnect_event.is_set())
        idle_mailbox.shutdown.assert_called_once()
        sync_mailbox.shutdown.assert_called_once()

    def test_reconfigure_uses_new_config_and_database_paths(self):
        loaded_paths = []
        synced_databases = []
        events = []

        def config_loader(path):
            loaded_paths.append(path)
            return self.config

        def sync_runner(_config, **kwargs):
            synced_databases.append(kwargs["db_file"])
            return []

        service = InboxPushService(
            "primary/inbox.json",
            "primary/mail.db",
            events.append,
            event_scope="primary",
            config_loader=config_loader,
            sync_runner=sync_runner,
        )

        service.sync_configured(10, reason="primary")
        service.reconfigure(
            "secondary/inbox.json",
            "secondary/mail.db",
            event_scope="secondary",
        )
        service.sync_configured(10, reason="secondary")

        self.assertEqual(
            loaded_paths,
            ["primary/inbox.json", "secondary/inbox.json"],
        )
        self.assertEqual(
            synced_databases,
            ["primary/mail.db", "secondary/mail.db"],
        )
        self.assertEqual(
            [event["accountId"] for event in events],
            ["primary", "secondary"],
        )
        self.assertTrue(service._reconnect_event.is_set())

    def test_stop_interrupts_active_sync_and_waits_for_thread(self):
        sync_started = threading.Event()
        sync_interrupted = threading.Event()

        class SyncMailbox:
            def shutdown(self):
                sync_interrupted.set()

        sync_mailbox = SyncMailbox()

        def sync_runner(_config, **kwargs):
            observer = kwargs["mailbox_observer"]
            observer(sync_mailbox)
            sync_started.set()
            try:
                self.assertTrue(sync_interrupted.wait(2))
                if kwargs["cancel_check"]():
                    raise InboxSyncCancelledError("cancelled")
                return []
            finally:
                observer(None)

        service = InboxPushService(
            "inbox.json",
            "mail.db",
            lambda _event: None,
            config_loader=lambda _path: self.config,
            sync_runner=sync_runner,
            mailbox_factory=lambda _config: MagicMock(),
        )
        service.start()
        self.assertTrue(sync_started.wait(2))

        service.stop(timeout=2)

        self.assertTrue(sync_interrupted.is_set())
        self.assertFalse(service.running)

    def test_stop_timeout_is_reported(self):
        sync_started = threading.Event()
        release_sync = threading.Event()

        def sync_runner(_config, **_kwargs):
            sync_started.set()
            release_sync.wait(2)
            raise InboxSyncCancelledError("cancelled")

        service = InboxPushService(
            "inbox.json",
            "mail.db",
            lambda _event: None,
            config_loader=lambda _path: self.config,
            sync_runner=sync_runner,
            mailbox_factory=lambda _config: MagicMock(),
        )
        service.start()
        self.assertTrue(sync_started.wait(2))

        try:
            with self.assertRaises(TimeoutError):
                service.stop(timeout=0.01)
        finally:
            release_sync.set()
            service.stop(timeout=2)

    def test_reconfigure_discards_connection_from_old_generation(self):
        old_config = self.config
        new_config = InboxConfig(
            host="imap.example.com",
            port=993,
            username="new@example.com",
            password="new-password",
        )
        current_config = [old_config]
        old_connect_started = threading.Event()
        release_old_connect = threading.Event()
        sync_users = []

        def mailbox_factory(config):
            if config is old_config:
                old_connect_started.set()
                self.assertTrue(release_old_connect.wait(2))
            return MagicMock()

        def sync_runner(config, **_kwargs):
            sync_users.append(config.username)
            return []

        def idle_waiter(_mailbox, stop_event, _reconnect_event, **_kwargs):
            stop_event.set()
            return False

        service = InboxPushService(
            "inbox.json",
            "mail.db",
            lambda _event: None,
            config_loader=lambda _path: current_config[0],
            sync_runner=sync_runner,
            mailbox_factory=mailbox_factory,
            idle_waiter=idle_waiter,
        )
        service.start()
        self.assertTrue(old_connect_started.wait(2))

        current_config[0] = new_config
        service.request_reconnect()
        release_old_connect.set()
        service._thread.join(2)
        service.stop(timeout=2)

        self.assertEqual(sync_users, ["new@example.com"] * 2)
