import json
import os
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock, patch

from hidemyemail_generator.inbox import (
    DEFAULT_IMAP_TIMEOUT_SECONDS,
    ImapCapabilityError,
    InboxConfig,
    MessageOperationConflictError,
    MessageOperationUnknownError,
    StaleMessageReferenceError,
    connect_db,
    delete_message,
    extract_verification_code,
    get_address,
    load_config,
    resolve_message_operation,
    save_config,
    sync_inbox,
    update_address_label,
    upsert_address,
    upsert_hme_outbound_route,
)


class InboxConfigTests(unittest.TestCase):
    def test_round_trips_private_inbox_config(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
            junk_folder="Junk",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "inbox_config.json"
            save_config(config, str(path))
            raw = path.read_text(encoding="utf-8")
            loaded = load_config(str(path))

        self.assertEqual(loaded, config)
        self.assertEqual(loaded.trash_folder, "Deleted Messages")
        self.assertEqual(loaded.sent_folder, "Sent Messages")
        self.assertEqual(loaded.junk_folder, "Junk")
        if os.name == "nt":
            self.assertNotIn("app-password", raw)

    def test_old_config_defaults_to_icloud_sent_folder(self):
        data = {
            "host": "imap.mail.me.com",
            "port": 993,
            "username": "person@icloud.com",
            "password": "app-password",
            "folder": "INBOX",
            "trash_folder": "Deleted Messages",
            "use_ssl": True,
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "inbox_config.json"
            path.write_text(json.dumps(data), encoding="utf-8")

            loaded = load_config(str(path))

        self.assertEqual(loaded.sent_folder, "Sent Messages")
        self.assertEqual(loaded.junk_folder, "Junk")

    def test_old_non_icloud_config_disables_sent_folder(self):
        data = {
            "host": "imap.example.com",
            "port": 993,
            "username": "person@example.com",
            "password": "app-password",
            "folder": "INBOX",
            "trash_folder": "Trash",
            "use_ssl": True,
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "inbox_config.json"
            path.write_text(json.dumps(data), encoding="utf-8")

            loaded = load_config(str(path))

        self.assertEqual(loaded.sent_folder, "")
        self.assertEqual(loaded.junk_folder, "")

    def test_old_icloud_config_disables_migrated_junk_on_role_collision(self):
        base = {
            "host": "imap.mail.me.com",
            "port": 993,
            "username": "person@icloud.com",
            "password": "app-password",
            "folder": "INBOX",
            "sent_folder": "Sent Messages",
            "trash_folder": "Deleted Messages",
            "use_ssl": True,
        }
        collisions = {
            "inbox": {"folder": "Junk"},
            "sent": {"sent_folder": "junk"},
            "trash": {"trash_folder": "JUNK"},
        }
        for label, override in collisions.items():
            with self.subTest(role=label), tempfile.TemporaryDirectory() as tmpdir:
                path = Path(tmpdir) / "inbox_config.json"
                path.write_text(json.dumps(base | override), encoding="utf-8")

                loaded = load_config(str(path))

                self.assertEqual(loaded.junk_folder, "")

    def test_rejects_same_inbox_and_sent_folder_in_saved_config(self):
        data = {
            "host": "imap.example.com",
            "port": 993,
            "username": "person@example.com",
            "password": "app-password",
            "folder": "INBOX",
            "sent_folder": "inbox",
            "trash_folder": "Trash",
            "use_ssl": True,
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "inbox_config.json"
            path.write_text(json.dumps(data), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "must be different"):
                load_config(str(path))

    def test_rejects_junk_folder_matching_another_mailbox_role(self):
        base = {
            "host": "imap.example.com",
            "port": 993,
            "username": "person@example.com",
            "password": "app-password",
            "folder": "INBOX",
            "sent_folder": "Sent Messages",
            "trash_folder": "Trash",
            "use_ssl": True,
        }
        for conflicting_folder in ("inbox", "sent messages", "trash"):
            with self.subTest(folder=conflicting_folder), tempfile.TemporaryDirectory() as tmpdir:
                path = Path(tmpdir) / "inbox_config.json"
                path.write_text(
                    json.dumps(base | {"junk_folder": conflicting_folder}),
                    encoding="utf-8",
                )

                with self.assertRaisesRegex(ValueError, "junk folder must be different"):
                    load_config(str(path))

    def test_rejects_invalid_saved_inbox_field_types(self):
        base = {
            "host": "imap.example.com",
            "port": 993,
            "username": "person@example.com",
            "password": "app-password",
            "folder": "INBOX",
            "trash_folder": "Deleted Messages",
            "use_ssl": True,
        }
        cases = {
            "numeric username": {"username": 7},
            "list folder": {"folder": ["INBOX"]},
            "list junk folder": {"junk_folder": ["Junk"]},
            "string ssl": {"use_ssl": "false"},
            "string port": {"port": "993"},
        }
        for label, invalid in cases.items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmpdir:
                path = Path(tmpdir) / "inbox_config.json"
                path.write_text(
                    json.dumps(base | invalid),
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    load_config(str(path))


class AddressLabelTests(unittest.TestCase):
    def test_preserves_local_label_override_during_later_sync(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conn = connect_db(str(Path(tmpdir) / "inbox.db"))
            try:
                upsert_address(
                    conn,
                    "alias@icloud.com",
                    label="Cloud label",
                    source="icloud",
                )

                self.assertTrue(
                    update_address_label(conn, "alias@icloud.com", "Local label")
                )
                upsert_address(
                    conn,
                    "alias@icloud.com",
                    label="Updated cloud label",
                    source="icloud",
                )

                row = get_address(conn, "alias@icloud.com")
                self.assertIsNotNone(row)
                self.assertEqual(row["label"], "Local label")
            finally:
                conn.close()

    def test_cloud_synced_label_allows_later_cloud_updates(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conn = connect_db(str(Path(tmpdir) / "inbox.db"))
            try:
                upsert_address(
                    conn,
                    "alias@icloud.com",
                    label="Cloud label",
                    source="icloud",
                )
                update_address_label(conn, "alias@icloud.com", "Local label")

                self.assertTrue(
                    update_address_label(
                        conn,
                        "alias@icloud.com",
                        "Synced label",
                        locally_overridden=False,
                    )
                )
                upsert_address(
                    conn,
                    "alias@icloud.com",
                    label="Later cloud label",
                    source="icloud",
                )

                row = get_address(conn, "alias@icloud.com")
                self.assertIsNotNone(row)
                self.assertEqual(row["label"], "Later cloud label")
            finally:
                conn.close()

    def test_inbox_discovery_does_not_downgrade_cloud_source(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conn = connect_db(str(Path(tmpdir) / "inbox.db"))
            try:
                upsert_address(
                    conn,
                    "alias@icloud.com",
                    source="icloud",
                )
                upsert_address(
                    conn,
                    "alias@icloud.com",
                    source="inbox",
                )

                row = get_address(conn, "alias@icloud.com")
                self.assertIsNotNone(row)
                self.assertEqual(row["source"], "icloud")
            finally:
                conn.close()

    def test_forced_state_marks_a_trashed_cloud_address_as_used(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conn = connect_db(str(Path(tmpdir) / "inbox.db"))
            try:
                upsert_address(
                    conn,
                    "alias@icloud.com",
                    state="trash",
                    source="icloud",
                )
                upsert_address(
                    conn,
                    "alias@icloud.com",
                    state="used",
                    source="icloud",
                    force_state=True,
                )

                row = get_address(conn, "alias@icloud.com")
                self.assertIsNotNone(row)
                self.assertEqual(row["state"], "used")
                self.assertEqual(row["source"], "icloud")
            finally:
                conn.close()

    def test_historical_sent_discovery_preserves_trashed_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conn = connect_db(str(Path(tmpdir) / "inbox.db"))
            try:
                upsert_address(
                    conn,
                    "alias@icloud.com",
                    state="trash",
                    source="icloud",
                )
                upsert_address(
                    conn,
                    "alias@icloud.com",
                    state="used",
                    source="icloud",
                    note="Seen in sent mailbox",
                )

                row = get_address(conn, "alias@icloud.com")
                self.assertIsNotNone(row)
                self.assertEqual(row["state"], "trash")
            finally:
                conn.close()


class VerificationCodeExtractionTests(unittest.TestCase):
    def test_extracts_chinese_verification_code(self):
        self.assertEqual(
            extract_verification_code(
                "你的 ChatGPT 临时验证码",
                "你的验证码是 937455。请勿告诉他人。",
            ),
            "937455",
        )

    def test_extracts_english_verification_code(self):
        self.assertEqual(
            extract_verification_code(
                "Verify your email",
                "Your verification code is AB12CD.",
            ),
            "AB12CD",
        )

    def test_ignores_year_in_security_notification(self):
        self.assertEqual(
            extract_verification_code(
                "New sign-in to your OpenAI account",
                "A sign-in happened on June 27, 2026.",
            ),
            "",
        )

    def test_ignores_uppercase_words_near_dates(self):
        self.assertEqual(
            extract_verification_code(
                "NGC API paths retiring September 30",
                "NVIDIA account notices can mention 2026 without containing a code.",
            ),
            "",
        )

    def test_ignores_plain_account_numbers(self):
        self.assertEqual(
            extract_verification_code(
                "Security alert for user",
                "Account 1067452334 signed in.",
            ),
            "",
        )


class InboxSyncTests(unittest.TestCase):
    @staticmethod
    def _message_bytes(uid: bytes) -> bytes:
        message = EmailMessage()
        message["From"] = "sender@example.com"
        message["To"] = f"alias-{uid.decode()}@icloud.com"
        message["Subject"] = f"Message {uid.decode()}"
        message.set_content("Your verification code is 123456.")
        return message.as_bytes()

    def test_uses_timeout_and_closes_mailbox_when_login_fails(self):
        config = InboxConfig(
            host="imap.example.com",
            port=993,
            username="person@example.com",
            password="app-password",
        )
        mailbox = Mock()
        mailbox.login.side_effect = RuntimeError("login failed")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ) as constructor:
                with self.assertRaisesRegex(RuntimeError, "login failed"):
                    sync_inbox(config, db_file=db_file, limit=1)

        constructor.assert_called_once_with(
            "imap.example.com",
            993,
            timeout=DEFAULT_IMAP_TIMEOUT_SECONDS,
        )
        mailbox.logout.assert_called_once()

    def test_fetches_unseen_history_in_batches_without_marking_messages_read(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
        )
        mailbox = Mock()
        mailbox.select.return_value = ("OK", [b"3"])
        mailbox.response.return_value = ("UIDVALIDITY", [b"42"])

        def uid(command, *args):
            if command == "search":
                return "OK", [b"20 21 22"]
            if command == "fetch":
                raw_uid = args[0]
                raw_message = self._message_bytes(raw_uid)
                return "OK", [(b"message metadata", raw_message), b")"]
            raise AssertionError(f"Unexpected UID command: {command}")

        mailbox.uid.side_effect = uid

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                first = sync_inbox(config, db_file=db_file, limit=1)
                second = sync_inbox(config, db_file=db_file, limit=1)
                remaining = sync_inbox(config, db_file=db_file, limit=100)

        self.assertEqual([record["uid"] for record in first], ["22"])
        self.assertEqual(first[0]["uid_validity"], "42")
        self.assertEqual([record["uid"] for record in second], ["21"])
        self.assertEqual([record["uid"] for record in remaining], ["20"])
        self.assertEqual(mailbox.select.call_count, 3)
        mailbox.select.assert_called_with("INBOX", readonly=True)
        fetch_calls = [
            call
            for call in mailbox.uid.call_args_list
            if call.args and call.args[0] == "fetch"
        ]
        self.assertEqual(
            [call.args[2] for call in fetch_calls],
            ["(BODY.PEEK[])", "(BODY.PEEK[])", "(BODY.PEEK[])"],
        )

    def test_sent_mailbox_uses_sender_as_hidden_address(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
            folder="Sent Messages",
            sent_folder="Sent Messages",
        )
        message = EmailMessage()
        message["From"] = "hidden-alias@icloud.com"
        message["To"] = "recipient@example.com"
        message["Subject"] = "Sent subject"
        message.set_content("Sent body")
        mailbox = Mock()
        mailbox.select.return_value = ("OK", [b"1"])
        mailbox.response.return_value = ("UIDVALIDITY", [b"42"])

        def uid(command, *args):
            if command == "search":
                return "OK", [b"22"]
            if command == "fetch":
                return "OK", [(b"message metadata", message.as_bytes()), b")"]
            raise AssertionError(f"Unexpected UID command: {command}")

        mailbox.uid.side_effect = uid
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            conn = connect_db(db_file)
            try:
                upsert_address(
                    conn,
                    "hidden-alias@icloud.com",
                    source="icloud",
                )
            finally:
                conn.close()
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                inserted = sync_inbox(config, db_file=db_file, limit=100)
            conn = connect_db(db_file)
            try:
                address = get_address(conn, "hidden-alias@icloud.com")
            finally:
                conn.close()

        self.assertEqual(inserted[0]["hme_address"], "hidden-alias@icloud.com")
        self.assertEqual(inserted[0]["recipients"], "recipient@example.com")
        self.assertIsNone(inserted[0]["code"])
        self.assertIsNotNone(address)
        self.assertEqual(address["state"], "used")
        self.assertEqual(address["source"], "icloud")

    def test_sent_mailbox_does_not_treat_primary_account_as_hidden_address(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
            folder="Sent Messages",
            sent_folder="Sent Messages",
        )
        message = EmailMessage()
        message["From"] = "person@icloud.com"
        message["To"] = "recipient@example.com"
        message["Subject"] = "Sent from primary account"
        message.set_content("Sent body")
        mailbox = Mock()
        mailbox.select.return_value = ("OK", [b"1"])
        mailbox.response.return_value = ("UIDVALIDITY", [b"42"])

        def uid(command, *args):
            if command == "search":
                return "OK", [b"23"]
            if command == "fetch":
                return "OK", [(b"message metadata", message.as_bytes()), b")"]
            raise AssertionError(f"Unexpected UID command: {command}")

        mailbox.uid.side_effect = uid
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            conn = connect_db(db_file)
            try:
                upsert_address(conn, "person@icloud.com", source="icloud")
            finally:
                conn.close()
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                inserted = sync_inbox(config, db_file=db_file, limit=100)

        self.assertEqual(inserted[0]["hme_address"], "")
        self.assertEqual(inserted[0]["sender"], "person@icloud.com")
        self.assertEqual(inserted[0]["recipients"], "recipient@example.com")

    def test_sent_mailbox_resolves_hidden_identity_from_apple_relay(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
            folder="Sent Messages",
            sent_folder="Sent Messages",
        )
        message = EmailMessage()
        message["From"] = "person@icloud.com"
        message["To"] = "recipient_at_example_com_route@icloud.com"
        message["Subject"] = "Sent privately"
        message.set_content("Sent body")
        mailbox = Mock()
        mailbox.select.return_value = ("OK", [b"1"])
        mailbox.response.return_value = ("UIDVALIDITY", [b"42"])

        def uid(command, *args):
            if command == "search":
                return "OK", [b"24"]
            if command == "fetch":
                return "OK", [(b"message metadata", message.as_bytes()), b")"]
            raise AssertionError(f"Unexpected UID command: {command}")

        mailbox.uid.side_effect = uid
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            conn = connect_db(db_file)
            try:
                upsert_hme_outbound_route(
                    conn,
                    "person@icloud.com",
                    "recipient_at_example_com_route@icloud.com",
                    "hidden-alias@icloud.com",
                    "recipient@example.com",
                )
            finally:
                conn.close()
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                inserted = sync_inbox(config, db_file=db_file, limit=100)

        self.assertEqual(inserted[0]["sender"], "person@icloud.com")
        self.assertEqual(inserted[0]["hme_address"], "hidden-alias@icloud.com")
        self.assertEqual(inserted[0]["recipients"], "recipient@example.com")

    def test_hme_route_does_not_cross_owner_boundaries(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
            folder="Sent Messages",
            sent_folder="Sent Messages",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            conn = connect_db(db_file)
            try:
                upsert_hme_outbound_route(
                    conn,
                    "first-owner@icloud.com",
                    "recipient_route@icloud.com",
                    "hidden-alias@icloud.com",
                    "recipient@example.com",
                )
                conn.execute(
                    """
                    INSERT INTO messages(
                        account_key, folder, uid, sender, recipients, subject,
                        received_at, created_at
                    )
                    VALUES (?, ?, '31', 'second-owner@icloud.com',
                            'recipient_route@icloud.com', 'Ordinary sent mail',
                            '2026-07-25T17:12:38+00:00',
                            '2026-07-25T17:12:40+00:00')
                    """,
                    (config.account_key, config.folder),
                )
                conn.commit()
            finally:
                conn.close()

            message = EmailMessage()
            message["From"] = "second-owner@icloud.com"
            message["To"] = "recipient_route@icloud.com"
            message["Subject"] = "Ordinary sent mail"
            message.set_content("Sent body")
            mailbox = Mock()
            mailbox.select.return_value = ("OK", [b"1"])
            mailbox.response.return_value = ("UIDVALIDITY", [b"42"])
            mailbox.uid.side_effect = [
                ("OK", [b"31"]),
                ("OK", [(b"message metadata", message.as_bytes()), b")"]),
            ]
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                sync_inbox(config, db_file=db_file, limit=100)
            conn = connect_db(db_file)
            try:
                row = conn.execute(
                    "SELECT hme_address, recipients FROM messages WHERE uid = '31'"
                ).fetchone()
            finally:
                conn.close()

        self.assertFalse(row["hme_address"])
        self.assertEqual(row["recipients"], "recipient_route@icloud.com")

    def test_route_write_reconciles_an_existing_sent_message(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conn = connect_db(str(Path(tmpdir) / "hidemyemail.db"))
            try:
                conn.execute(
                    """
                    INSERT INTO messages(
                        account_key, folder, uid, sender, recipients, subject,
                        received_at, created_at
                    )
                    VALUES ('sent-account', 'Sent Messages', '41',
                            'owner@icloud.com', 'recipient_route@icloud.com',
                            'Already cached', ?, ?)
                    """,
                    (
                        "2026-07-25T17:12:38+00:00",
                        "2026-07-25T17:12:40+00:00",
                    ),
                )
                conn.commit()

                reconciled = upsert_hme_outbound_route(
                    conn,
                    "owner@icloud.com",
                    "recipient_route@icloud.com",
                    "hidden-alias@icloud.com",
                    "recipient@example.com",
                    account_key="sent-account",
                    folder="Sent Messages",
                )
                row = conn.execute(
                    "SELECT hme_address, recipients FROM messages WHERE uid = '41'"
                ).fetchone()
            finally:
                conn.close()

        self.assertEqual(reconciled, 1)
        self.assertEqual(row["hme_address"], "hidden-alias@icloud.com")
        self.assertEqual(row["recipients"], "recipient@example.com")

    def test_route_write_without_sent_scope_does_not_reconcile_messages(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conn = connect_db(str(Path(tmpdir) / "hidemyemail.db"))
            try:
                for account_key, folder, uid in (
                    ("sent-account", "Sent Messages", "51"),
                    ("other-account", "Sent Messages", "52"),
                    ("sent-account", "INBOX", "53"),
                ):
                    conn.execute(
                        """
                        INSERT INTO messages(
                            account_key, folder, uid, sender, recipients, subject,
                            received_at, created_at
                        )
                        VALUES (?, ?, ?, 'owner@icloud.com',
                                'recipient_route@icloud.com', 'Cached mail', ?, ?)
                        """,
                        (
                            account_key,
                            folder,
                            uid,
                            "2026-07-25T17:12:38+00:00",
                            "2026-07-25T17:12:40+00:00",
                        ),
                    )
                conn.commit()

                reconciled = upsert_hme_outbound_route(
                    conn,
                    "owner@icloud.com",
                    "recipient_route@icloud.com",
                    "hidden-alias@icloud.com",
                    "recipient@example.com",
                )
                rows = conn.execute(
                    """
                    SELECT uid, hme_address, recipients
                    FROM messages
                    ORDER BY uid
                    """
                ).fetchall()
                route = conn.execute(
                    """
                    SELECT hme_address, recipient
                    FROM hme_outbound_routes
                    WHERE owner_address = 'owner@icloud.com'
                      AND relay_address = 'recipient_route@icloud.com'
                    """
                ).fetchone()
            finally:
                conn.close()

        self.assertEqual(reconciled, 0)
        self.assertTrue(all(not row["hme_address"] for row in rows))
        self.assertTrue(
            all(row["recipients"] == "recipient_route@icloud.com" for row in rows)
        )
        self.assertEqual(route["hme_address"], "hidden-alias@icloud.com")
        self.assertEqual(route["recipient"], "recipient@example.com")

    def test_sync_hydrates_full_body_for_existing_preview_row(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
        )
        complete_body = "First line.\n\n" + ("Complete message content. " * 40)
        message = EmailMessage()
        message["From"] = "sender@example.com"
        message["To"] = "alias@icloud.com"
        message["Subject"] = "Existing message"
        message.set_content(complete_body)
        message.add_alternative(
            """
            <html>
              <body>
                <table><tr><td>Complete message content.</td></tr></table>
                <a href="https://example.com/finish">Finish</a>
              </body>
            </html>
            """,
            subtype="html",
        )

        mailbox = Mock()
        mailbox.select.return_value = ("OK", [b"1"])
        mailbox.response.return_value = ("UIDVALIDITY", [b"42"])

        def uid(command, *args):
            if command == "search":
                return "OK", [b"22"]
            if command == "fetch":
                return "OK", [(b"message metadata", message.as_bytes()), b")"]
            raise AssertionError(f"Unexpected UID command: {command}")

        mailbox.uid.side_effect = uid

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            conn = connect_db(db_file)
            try:
                conn.execute(
                    """
                    INSERT INTO messages(
                        account_key, folder, uid, uid_validity, sender, recipients,
                        hme_address, subject, code, body_preview, created_at
                    )
                    VALUES (?, 'INBOX', '22', '42', 'sender@example.com',
                            'alias@icloud.com', 'alias@icloud.com',
                            'Existing message', '', 'Legacy preview', ?)
                    """,
                    (config.account_key, "2026-07-25T00:00:00+00:00"),
                )
                conn.commit()
            finally:
                conn.close()

            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                inserted = sync_inbox(config, db_file=db_file, limit=100)

            conn = connect_db(db_file)
            try:
                stored = conn.execute(
                    """
                    SELECT body_preview, body_text, body_html
                    FROM messages
                    WHERE uid = '22'
                    """
                ).fetchone()
            finally:
                conn.close()

        self.assertEqual(inserted, [])
        self.assertEqual(stored["body_preview"], "Legacy preview")
        self.assertTrue(stored["body_text"].startswith("First line."))
        self.assertGreater(len(stored["body_text"]), 500)
        self.assertIn("<table>", stored["body_html"])
        self.assertIn('href="https://example.com/finish"', stored["body_html"])
        mailbox.uid.assert_any_call("fetch", b"22", "(BODY.PEEK[])")

    def test_sync_stores_reply_routing_and_thread_headers(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
        )
        message = EmailMessage()
        message["From"] = "Service <relay@icloud.com>"
        message["Reply-To"] = "Reply route <reply-route@icloud.com>"
        message["To"] = "hidden@icloud.com"
        message["Subject"] = "Threaded message"
        message["Message-ID"] = "<current@example.com>"
        message["References"] = "<first@example.com> <parent@example.com>"
        message.set_content("Reply to this message.")

        mailbox = Mock()
        mailbox.select.return_value = ("OK", [b"1"])
        mailbox.response.return_value = ("UIDVALIDITY", [b"42"])

        def uid(command, *args):
            if command == "search":
                return "OK", [b"22"]
            if command == "fetch":
                return "OK", [(b"message metadata", message.as_bytes()), b")"]
            raise AssertionError(f"Unexpected UID command: {command}")

        mailbox.uid.side_effect = uid

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                sync_inbox(config, db_file=db_file, limit=100)

            conn = connect_db(db_file)
            try:
                stored = conn.execute(
                    """
                    SELECT reply_to, message_id_header, references_header
                    FROM messages WHERE uid = '22'
                    """
                ).fetchone()
            finally:
                conn.close()

        self.assertEqual(stored["reply_to"], "reply-route@icloud.com")
        self.assertEqual(stored["message_id_header"], "<current@example.com>")
        self.assertEqual(
            stored["references_header"],
            "<first@example.com> <parent@example.com>",
        )

    def test_rebuilds_legacy_message_rows_without_uidvalidity(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
        )
        mailbox = Mock()
        mailbox.select.return_value = ("OK", [b"1"])
        mailbox.response.return_value = ("UIDVALIDITY", [b"42"])

        def uid(command, *args):
            if command == "search":
                return "OK", [b"22"]
            if command == "fetch":
                return "OK", [
                    (b"message metadata", self._message_bytes(args[0])),
                    b")",
                ]
            raise AssertionError(f"Unexpected UID command: {command}")

        mailbox.uid.side_effect = uid

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            conn = connect_db(db_file)
            try:
                conn.execute(
                    """
                    INSERT INTO messages(
                        account_key, folder, uid, uid_validity, subject, created_at
                    )
                    VALUES (?, ?, ?, NULL, ?, ?)
                    """,
                    (
                        config.legacy_account_key,
                        config.folder,
                        "22",
                        "Legacy cache row",
                        "2026-07-25T00:00:00+00:00",
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                inserted = sync_inbox(config, db_file=db_file, limit=100)

            conn = connect_db(db_file)
            try:
                rows = conn.execute(
                    "SELECT uid, uid_validity, subject FROM messages"
                ).fetchall()
            finally:
                conn.close()

        self.assertEqual([record["uid"] for record in inserted], ["22"])
        self.assertEqual(
            [dict(row) for row in rows],
            [{"uid": "22", "uid_validity": "42", "subject": "Message 22"}],
        )

    def test_sync_does_not_remove_message_owned_by_active_delete_operation(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
        )
        mailbox = Mock()
        mailbox.select.return_value = ("OK", [b"0"])
        mailbox.response.return_value = ("UIDVALIDITY", [b"42"])
        mailbox.uid.return_value = ("OK", [b""])

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            conn = connect_db(db_file)
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO messages(
                        account_key, folder, uid, uid_validity, subject, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        config.account_key,
                        config.folder,
                        "22",
                        "42",
                        "Being deleted",
                        "2026-07-25T00:00:00+00:00",
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO message_operations(
                        message_id, action, account_key, source_folder,
                        source_uid_validity, source_uid, state, owner_token,
                        lease_until, updated_at
                    )
                    VALUES (?, 'permanent', ?, ?, '42', '22', 'source_marked',
                            'active-owner', ?, ?)
                    """,
                    (
                        cursor.lastrowid,
                        config.account_key,
                        config.folder,
                        time.time() + 300,
                        "2026-07-25T00:00:00+00:00",
                    ),
                )
                conn.commit()
                message_id = int(cursor.lastrowid)
            finally:
                conn.close()

            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                sync_inbox(config, db_file=db_file, limit=100)

            conn = connect_db(db_file)
            try:
                exists = conn.execute(
                    "SELECT 1 FROM messages WHERE id = ?", (message_id,)
                ).fetchone()
            finally:
                conn.close()

        self.assertIsNotNone(exists)

    def test_rejects_malformed_search_uid_before_changing_local_cache(self):
        config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
        )
        mailbox = Mock()
        mailbox.select.return_value = ("OK", [b"1"])
        mailbox.response.return_value = ("UIDVALIDITY", [b"42"])
        mailbox.uid.return_value = ("OK", [b"\xff22"])

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            conn = connect_db(db_file)
            try:
                conn.execute(
                    """
                    INSERT INTO messages(
                        account_key, folder, uid, uid_validity, subject, created_at
                    )
                    VALUES (?, ?, '22', '42', 'Keep me', ?)
                    """,
                    (
                        config.account_key,
                        config.folder,
                        "2026-07-25T00:00:00+00:00",
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                with self.assertRaisesRegex(RuntimeError, "SEARCH UID"):
                    sync_inbox(config, db_file=db_file, limit=100)

            conn = connect_db(db_file)
            try:
                remaining = conn.execute(
                    "SELECT uid FROM messages WHERE account_key = ?",
                    (config.account_key,),
                ).fetchall()
            finally:
                conn.close()

        self.assertEqual([row["uid"] for row in remaining], ["22"])
        self.assertEqual(mailbox.uid.call_count, 1)

    def test_encodes_configured_mailbox_before_selecting(self):
        cases = {
            "Deleted Messages": '"Deleted Messages"',
            'Folder "One"': '"Folder \\"One\\""',
            "R&D": '"R&-D"',
            "已删除": '"&XfJSIJZk-"',
        }
        for folder, expected_argument in cases.items():
            with self.subTest(folder=folder), tempfile.TemporaryDirectory() as tmpdir:
                config = InboxConfig(
                    host="imap.mail.me.com",
                    port=993,
                    username="person@icloud.com",
                    password="app-password",
                    folder=folder,
                )
                mailbox = Mock()
                mailbox.select.return_value = ("OK", [b"0"])
                mailbox.response.return_value = ("UIDVALIDITY", [b"42"])
                mailbox.uid.return_value = ("OK", [b""])
                with patch(
                    "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                    return_value=mailbox,
                ):
                    sync_inbox(
                        config,
                        db_file=str(Path(tmpdir) / "hidemyemail.db"),
                        limit=100,
                    )
                mailbox.select.assert_called_once_with(expected_argument, readonly=True)


class InboxDeletionTests(unittest.TestCase):
    def setUp(self):
        self.config = InboxConfig(
            host="imap.mail.me.com",
            port=993,
            username="person@icloud.com",
            password="app-password",
            folder="INBOX",
            trash_folder="Deleted Messages",
        )

    def _seed_message(
        self, db_file: str, uid_validity: str = "42", uid: str = "22"
    ) -> int:
        conn = connect_db(db_file)
        try:
            cursor = conn.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, subject, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.config.account_key,
                    self.config.folder,
                    uid,
                    uid_validity,
                    "sender@example.com",
                    "Delete me",
                    "2026-07-25T00:00:00+00:00",
                ),
            )
            conn.commit()
            return int(cursor.lastrowid)
        finally:
            conn.close()

    @staticmethod
    def _mailbox(uid_validity: str = "42") -> Mock:
        mailbox = Mock()
        mailbox.select.return_value = ("OK", [b"1"])

        def response(code):
            if code == "READ-ONLY":
                return "READ-ONLY", [None]
            if code == "UIDVALIDITY":
                return "UIDVALIDITY", [uid_validity.encode("ascii")]
            if code == "COPYUID":
                return "COPYUID", [b"77 22 122"]
            raise AssertionError(f"Unexpected response code: {code}")

        mailbox.response.side_effect = response
        mailbox.capability.return_value = ("OK", [b"IMAP4rev1 UIDPLUS"])
        mailbox.list.return_value = (
            "OK",
            [b'(\\HasNoChildren) "/" "Deleted Messages"'],
        )
        search_results = iter([b"22", b""])

        def uid(command, *args):
            if command == "SEARCH":
                return "OK", [next(search_results)]
            return "OK", [b"completed"]

        mailbox.uid.side_effect = uid
        return mailbox

    @staticmethod
    def _mutation_calls(mailbox: Mock) -> list:
        return [
            call
            for call in mailbox.uid.call_args_list
            if call.args and call.args[0] in {"COPY", "STORE", "EXPUNGE"}
        ]

    @staticmethod
    def _message_exists(db_file: str, message_id: int) -> bool:
        conn = connect_db(db_file)
        try:
            return (
                conn.execute(
                    "SELECT 1 FROM messages WHERE id = ?", (message_id,)
                ).fetchone()
                is not None
            )
        finally:
            conn.close()

    @staticmethod
    def _operation_context(db_file: str, message_id: int) -> dict:
        conn = connect_db(db_file)
        try:
            row = conn.execute(
                """
                SELECT destination_folder, updated_at, state
                FROM message_operations
                WHERE message_id = ?
                """,
                (message_id,),
            ).fetchone()
            return dict(row)
        finally:
            conn.close()

    def test_moves_one_message_to_trash_then_removes_local_record(self):
        mailbox = self._mailbox()
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                result = delete_message(
                    self.config,
                    message_id,
                    action="trash",
                    db_file=db_file,
                )
            exists = self._message_exists(db_file, message_id)

        self.assertEqual(result.action, "trash")
        self.assertFalse(exists)
        mailbox.select.assert_called_once_with("INBOX", readonly=False)
        mailbox.list.assert_called_once_with('""', '"Deleted Messages"')
        self.assertEqual(
            self._mutation_calls(mailbox),
            [
                unittest.mock.call("COPY", "22", '"Deleted Messages"'),
                unittest.mock.call("STORE", "22", "+FLAGS.SILENT", r"(\Deleted)"),
                unittest.mock.call("EXPUNGE", "22"),
            ],
        )
        mailbox.logout.assert_called_once()

    def test_permanently_deletes_only_the_selected_uid(self):
        mailbox = self._mailbox()
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                result = delete_message(
                    self.config,
                    message_id,
                    action="permanent",
                    db_file=db_file,
                )

        self.assertEqual(result.action, "permanent")
        self.assertEqual(
            self._mutation_calls(mailbox),
            [
                unittest.mock.call("STORE", "22", "+FLAGS.SILENT", r"(\Deleted)"),
                unittest.mock.call("EXPUNGE", "22"),
            ],
        )

    def test_permanently_deletes_sent_message_from_same_account(self):
        sent_config = InboxConfig(
            host=self.config.host,
            port=self.config.port,
            username=self.config.username,
            password=self.config.password,
            folder=self.config.sent_folder,
            trash_folder=self.config.trash_folder,
            sent_folder=self.config.sent_folder,
        )
        mailbox = self._mailbox()
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            conn = connect_db(db_file)
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO messages(
                        account_key, folder, uid, uid_validity, sender, subject,
                        created_at
                    )
                    VALUES (?, ?, '22', '42', ?, ?, ?)
                    """,
                    (
                        sent_config.account_key,
                        sent_config.folder,
                        "alias@icloud.com",
                        "Sent message",
                        "2026-07-25T00:00:00+00:00",
                    ),
                )
                conn.commit()
                message_id = int(cursor.lastrowid)
            finally:
                conn.close()

            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                result = delete_message(
                    self.config,
                    message_id,
                    action="permanent",
                    db_file=db_file,
                )

        self.assertEqual(result.folder, "Sent Messages")
        mailbox.select.assert_called_once_with('"Sent Messages"', readonly=False)

    def test_rejects_a_real_read_only_mailbox_response(self):
        mailbox = self._mailbox()

        def response(code):
            if code == "READ-ONLY":
                return "READ-ONLY", [b""]
            if code == "UIDVALIDITY":
                return "UIDVALIDITY", [b"42"]
            raise AssertionError(f"Unexpected response code: {code}")

        mailbox.response.side_effect = response
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                with self.assertRaisesRegex(ImapCapabilityError, "read-only"):
                    delete_message(
                        self.config,
                        message_id,
                        action="permanent",
                        db_file=db_file,
                    )

        mailbox.uid.assert_not_called()

    def test_rejects_stale_uidvalidity_without_mutating_server_or_local_record(self):
        mailbox = self._mailbox(uid_validity="99")
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file, uid_validity="42")
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                with self.assertRaises(StaleMessageReferenceError):
                    delete_message(
                        self.config,
                        message_id,
                        action="permanent",
                        db_file=db_file,
                    )
            exists = self._message_exists(db_file, message_id)

        mailbox.uid.assert_not_called()
        self.assertTrue(exists)

    def test_keeps_local_record_when_server_delete_fails(self):
        mailbox = self._mailbox()
        search_results = iter([b"22"])

        def uid(command, *args):
            if command == "SEARCH":
                return "OK", [next(search_results)]
            if command == "COPY":
                return "OK", [b"copied"]
            if command == "STORE":
                return "NO", [b"store failed"]
            raise AssertionError(f"Unexpected UID command: {command}")

        mailbox.uid.side_effect = uid
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                with self.assertRaisesRegex(RuntimeError, "mark message"):
                    delete_message(
                        self.config,
                        message_id,
                        action="trash",
                        db_file=db_file,
                    )
            exists = self._message_exists(db_file, message_id)

            retry_mailbox = self._mailbox()
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=retry_mailbox,
            ):
                delete_message(
                    self.config,
                    message_id,
                    action="trash",
                    db_file=db_file,
                )

        self.assertTrue(exists)
        self.assertEqual(
            self._mutation_calls(retry_mailbox),
            [
                unittest.mock.call("STORE", "22", "+FLAGS.SILENT", r"(\Deleted)"),
                unittest.mock.call("EXPUNGE", "22"),
            ],
        )

    def test_stops_when_copyuid_is_missing_and_blocks_unsafe_retry(self):
        mailbox = self._mailbox()

        def response(code):
            if code == "READ-ONLY":
                return None, [None]
            if code == "UIDVALIDITY":
                return "UIDVALIDITY", [b"42"]
            if code == "COPYUID":
                return None, [None]
            raise AssertionError(f"Unexpected response code: {code}")

        mailbox.response.side_effect = response

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                with self.assertRaises(MessageOperationUnknownError):
                    delete_message(
                        self.config,
                        message_id,
                        action="trash",
                        db_file=db_file,
                    )

            constructor = Mock()
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                constructor,
            ):
                with self.assertRaises(MessageOperationUnknownError):
                    delete_message(
                        self.config,
                        message_id,
                        action="trash",
                        db_file=db_file,
                    )
            exists = self._message_exists(db_file, message_id)

        self.assertTrue(exists)
        constructor.assert_not_called()
        self.assertEqual(
            self._mutation_calls(mailbox),
            [unittest.mock.call("COPY", "22", '"Deleted Messages"')],
        )

    def test_manual_not_copied_resolution_allows_one_safe_copy_retry(self):
        mailbox = self._mailbox()

        def response(code):
            if code == "READ-ONLY":
                return None, [None]
            if code == "UIDVALIDITY":
                return "UIDVALIDITY", [b"42"]
            if code == "COPYUID":
                return None, [None]
            raise AssertionError(f"Unexpected response code: {code}")

        mailbox.response.side_effect = response
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                with self.assertRaises(MessageOperationUnknownError):
                    delete_message(
                        self.config,
                        message_id,
                        action="trash",
                        db_file=db_file,
                    )

            operation = self._operation_context(db_file, message_id)
            resolve_message_operation(
                self.config,
                message_id,
                resolution="not_copied",
                destination_folder=operation["destination_folder"],
                operation_updated_at=operation["updated_at"],
                db_file=db_file,
            )
            retry_mailbox = self._mailbox()
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=retry_mailbox,
            ):
                delete_message(
                    self.config,
                    message_id,
                    action="trash",
                    db_file=db_file,
                )

        self.assertEqual(
            self._mutation_calls(retry_mailbox),
            [
                unittest.mock.call("COPY", "22", '"Deleted Messages"'),
                unittest.mock.call("STORE", "22", "+FLAGS.SILENT", r"(\Deleted)"),
                unittest.mock.call("EXPUNGE", "22"),
            ],
        )

    def test_manual_copied_resolution_resumes_without_another_copy(self):
        mailbox = self._mailbox()

        def response(code):
            if code == "READ-ONLY":
                return None, [None]
            if code == "UIDVALIDITY":
                return "UIDVALIDITY", [b"42"]
            if code == "COPYUID":
                return None, [None]
            raise AssertionError(f"Unexpected response code: {code}")

        mailbox.response.side_effect = response
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                with self.assertRaises(MessageOperationUnknownError):
                    delete_message(
                        self.config,
                        message_id,
                        action="trash",
                        db_file=db_file,
                    )

            operation = self._operation_context(db_file, message_id)
            resolve_message_operation(
                self.config,
                message_id,
                resolution="copied",
                destination_folder=operation["destination_folder"],
                operation_updated_at=operation["updated_at"],
                db_file=db_file,
            )
            retry_mailbox = self._mailbox()
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=retry_mailbox,
            ):
                delete_message(
                    self.config,
                    message_id,
                    action="trash",
                    db_file=db_file,
                )

        self.assertEqual(
            self._mutation_calls(retry_mailbox),
            [
                unittest.mock.call("STORE", "22", "+FLAGS.SILENT", r"(\Deleted)"),
                unittest.mock.call("EXPUNGE", "22"),
            ],
        )

    def test_manual_resolution_is_bound_to_original_trash_folder_and_version(self):
        original_config = InboxConfig(
            host=self.config.host,
            port=self.config.port,
            username=self.config.username,
            password=self.config.password,
            folder=self.config.folder,
            trash_folder="Old Trash",
            use_ssl=self.config.use_ssl,
        )
        current_config = InboxConfig(
            host=self.config.host,
            port=self.config.port,
            username=self.config.username,
            password=self.config.password,
            folder=self.config.folder,
            trash_folder="INBOX",
            use_ssl=self.config.use_ssl,
        )
        mailbox = self._mailbox()

        def response(code):
            if code == "READ-ONLY":
                return None, [None]
            if code == "UIDVALIDITY":
                return "UIDVALIDITY", [b"42"]
            if code == "COPYUID":
                return None, [None]
            raise AssertionError(f"Unexpected response code: {code}")

        mailbox.response.side_effect = response
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                with self.assertRaises(MessageOperationUnknownError):
                    delete_message(
                        original_config,
                        message_id,
                        action="trash",
                        db_file=db_file,
                    )

            operation = self._operation_context(db_file, message_id)
            self.assertEqual(operation["destination_folder"], "Old Trash")
            with self.assertRaises(MessageOperationConflictError):
                resolve_message_operation(
                    current_config,
                    message_id,
                    resolution="not_copied",
                    destination_folder="INBOX",
                    operation_updated_at=operation["updated_at"],
                    db_file=db_file,
                )

            resolve_message_operation(
                current_config,
                message_id,
                resolution="not_copied",
                destination_folder=operation["destination_folder"],
                operation_updated_at=operation["updated_at"],
                db_file=db_file,
            )
            resolved = self._operation_context(db_file, message_id)

            retry_mailbox = self._mailbox()
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=retry_mailbox,
            ):
                delete_message(
                    current_config,
                    message_id,
                    action="trash",
                    db_file=db_file,
                )

        self.assertEqual(resolved["state"], "claimed")
        self.assertEqual(
            self._mutation_calls(retry_mailbox),
            [
                unittest.mock.call("COPY", "22", '"Old Trash"'),
                unittest.mock.call("STORE", "22", "+FLAGS.SILENT", r"(\Deleted)"),
                unittest.mock.call("EXPUNGE", "22"),
            ],
        )

    def test_reports_existing_different_action_as_operation_conflict(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            conn = connect_db(db_file)
            try:
                conn.execute(
                    """
                    INSERT INTO message_operations(
                        message_id, action, account_key, source_folder,
                        source_uid_validity, source_uid, destination_folder,
                        state, lease_until, updated_at
                    )
                    VALUES (?, 'permanent', ?, ?, '42', '22', NULL,
                            'claimed', 0, ?)
                    """,
                    (
                        message_id,
                        self.config.account_key,
                        self.config.folder,
                        "2026-07-25T00:00:00+00:00",
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            constructor = Mock()
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                constructor,
            ):
                with self.assertRaises(MessageOperationConflictError):
                    delete_message(
                        self.config,
                        message_id,
                        action="trash",
                        db_file=db_file,
                    )

        constructor.assert_not_called()

    def test_accepts_single_element_uid_sets_in_copyuid(self):
        mailbox = self._mailbox()

        def response(code):
            if code == "READ-ONLY":
                return None, [None]
            if code == "UIDVALIDITY":
                return "UIDVALIDITY", [b"42"]
            if code == "COPYUID":
                return "COPYUID", [b"77 22:22 122:122"]
            raise AssertionError(f"Unexpected response code: {code}")

        mailbox.response.side_effect = response
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                result = delete_message(
                    self.config,
                    message_id,
                    action="trash",
                    db_file=db_file,
                )

        self.assertEqual(result.action, "trash")

    def test_non_ascii_copyuid_is_reported_as_unknown_operation(self):
        mailbox = self._mailbox()

        def response(code):
            if code == "READ-ONLY":
                return None, [None]
            if code == "UIDVALIDITY":
                return "UIDVALIDITY", [b"42"]
            if code == "COPYUID":
                return "COPYUID", [b"77 22 \xff"]
            raise AssertionError(f"Unexpected response code: {code}")

        mailbox.response.side_effect = response
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                with self.assertRaises(MessageOperationUnknownError):
                    delete_message(
                        self.config,
                        message_id,
                        action="trash",
                        db_file=db_file,
                    )

    def test_rejects_message_after_port_or_transport_identity_changes(self):
        changed_configs = [
            InboxConfig(
                host=self.config.host,
                port=143,
                username=self.config.username,
                password=self.config.password,
                folder=self.config.folder,
                trash_folder=self.config.trash_folder,
                use_ssl=self.config.use_ssl,
            ),
            InboxConfig(
                host=self.config.host,
                port=self.config.port,
                username=self.config.username,
                password=self.config.password,
                folder=self.config.folder,
                trash_folder=self.config.trash_folder,
                use_ssl=False,
            ),
        ]
        for changed_config in changed_configs:
            with (
                self.subTest(config=changed_config),
                tempfile.TemporaryDirectory() as tmpdir,
            ):
                db_file = str(Path(tmpdir) / "hidemyemail.db")
                message_id = self._seed_message(db_file)
                ssl_constructor = Mock()
                plain_constructor = Mock()
                with (
                    patch(
                        "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                        ssl_constructor,
                    ),
                    patch(
                        "hidemyemail_generator.inbox.imaplib.IMAP4",
                        plain_constructor,
                    ),
                ):
                    with self.assertRaises(StaleMessageReferenceError):
                        delete_message(
                            changed_config,
                            message_id,
                            action="permanent",
                            db_file=db_file,
                        )
                ssl_constructor.assert_not_called()
                plain_constructor.assert_not_called()

    def test_rejects_non_numeric_stored_uid_before_connecting(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file, uid="22,23")
            constructor = Mock()
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                constructor,
            ):
                with self.assertRaises(StaleMessageReferenceError):
                    delete_message(
                        self.config,
                        message_id,
                        action="permanent",
                        db_file=db_file,
                    )

        constructor.assert_not_called()

    def test_keeps_local_record_until_source_uid_is_confirmed_absent(self):
        mailbox = self._mailbox()
        search_results = iter([b"22", b"22"])

        def uid(command, *args):
            if command == "SEARCH":
                return "OK", [next(search_results)]
            return "OK", [b"completed"]

        mailbox.uid.side_effect = uid

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = str(Path(tmpdir) / "hidemyemail.db")
            message_id = self._seed_message(db_file)
            with patch(
                "hidemyemail_generator.inbox.imaplib.IMAP4_SSL",
                return_value=mailbox,
            ):
                with self.assertRaisesRegex(RuntimeError, "still exists"):
                    delete_message(
                        self.config,
                        message_id,
                        action="permanent",
                        db_file=db_file,
                    )
            exists = self._message_exists(db_file, message_id)

        self.assertTrue(exists)


if __name__ == "__main__":
    unittest.main()
