import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hidemyemail_generator.outbox import (
    DEFAULT_SMTP_TIMEOUT_SECONDS,
    SmtpAttachment,
    SmtpConfig,
    SmtpDelivery,
    check_smtp_connection,
    load_smtp_config,
    save_smtp_config,
    send_smtp_message,
)


class SmtpConfigTests(unittest.TestCase):
    def test_round_trips_private_smtp_config(self):
        config = SmtpConfig(
            host="smtp.mail.me.com",
            port=587,
            username="person@icloud.com",
            password="app-password",
            security="starttls",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "smtp_config.json"
            save_smtp_config(config, path)
            raw = path.read_text(encoding="utf-8")
            loaded = load_smtp_config(path)

        self.assertEqual(loaded, config)
        if os.name == "nt":
            self.assertNotIn("app-password", raw)


class SmtpDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.config = SmtpConfig(
            host="smtp.mail.me.com",
            port=587,
            username="person@icloud.com",
            password="app-password",
            security="starttls",
        )

    def test_checks_starttls_connection_and_closes_client(self):
        client = Mock()

        with patch(
            "hidemyemail_generator.outbox.smtplib.SMTP", return_value=client
        ) as constructor:
            check_smtp_connection(self.config)

        constructor.assert_called_once_with(
            "smtp.mail.me.com",
            587,
            timeout=DEFAULT_SMTP_TIMEOUT_SECONDS,
        )
        self.assertEqual(client.ehlo.call_count, 2)
        client.starttls.assert_called_once()
        client.login.assert_called_once_with("person@icloud.com", "app-password")
        client.quit.assert_called_once()

    def test_closes_client_when_starttls_fails(self):
        client = Mock()
        client.starttls.side_effect = RuntimeError("TLS failed")

        with patch("hidemyemail_generator.outbox.smtplib.SMTP", return_value=client):
            with self.assertRaisesRegex(RuntimeError, "TLS failed"):
                check_smtp_connection(self.config)

        client.quit.assert_called_once()
        client.login.assert_not_called()

    def test_sends_plain_text_and_keeps_bcc_out_of_headers(self):
        client = Mock()
        client.send_message.return_value = {}

        with patch("hidemyemail_generator.outbox.smtplib.SMTP", return_value=client):
            delivery = send_smtp_message(
                self.config,
                to=["recipient@example.com"],
                cc=["copy@example.com"],
                bcc=["hidden@example.com"],
                subject="Status update",
                body="Delivery complete.",
            )

        message = client.send_message.call_args.args[0]
        recipients = client.send_message.call_args.kwargs["to_addrs"]
        self.assertIsInstance(delivery, SmtpDelivery)
        self.assertTrue(delivery.message_id.startswith("<"))
        self.assertEqual(delivery.accepted, 3)
        self.assertEqual(delivery.rejected, 0)
        self.assertEqual(message["From"], "person@icloud.com")
        self.assertEqual(message["To"], "recipient@example.com")
        self.assertEqual(message["Cc"], "copy@example.com")
        self.assertIsNone(message["Bcc"])
        self.assertTrue(message["Message-ID"].endswith("@icloud.com>"))
        self.assertEqual(
            recipients,
            ["recipient@example.com", "copy@example.com", "hidden@example.com"],
        )
        self.assertIn("Delivery complete.", message.get_content())
        client.quit.assert_called_once()

    def test_reports_partially_refused_recipients(self):
        client = Mock()
        client.send_message.return_value = {
            "blocked@example.com": (550, b"Mailbox unavailable")
        }

        with patch("hidemyemail_generator.outbox.smtplib.SMTP", return_value=client):
            delivery = send_smtp_message(
                self.config,
                to=["accepted@example.com", "blocked@example.com"],
                subject="Status update",
                body="Delivery complete.",
            )

        self.assertEqual(delivery.accepted, 1)
        self.assertEqual(delivery.rejected, 1)
        self.assertEqual(delivery.rejected_addresses, ("blocked@example.com",))

    def test_sends_html_alternative_and_attachments(self):
        client = Mock()
        client.send_message.return_value = {}
        attachments = [
            SmtpAttachment(
                filename="notes.txt",
                content_type="text/plain",
                data=b"Release notes",
            ),
            SmtpAttachment(
                filename="pixel.png",
                content_type="image/png",
                data=b"\x89PNG\r\n",
            ),
        ]

        with patch("hidemyemail_generator.outbox.smtplib.SMTP", return_value=client):
            send_smtp_message(
                self.config,
                to=["recipient@example.com"],
                subject="Rich update",
                body="Delivery complete.",
                html_body="<p>Delivery <strong>complete</strong>.</p>",
                attachments=attachments,
            )

        message = client.send_message.call_args.args[0]
        plain_part = message.get_body(preferencelist=("plain",))
        html_part = message.get_body(preferencelist=("html",))
        attached_parts = list(message.iter_attachments())

        self.assertIsNotNone(plain_part)
        self.assertIsNotNone(html_part)
        self.assertIn("Delivery complete.", plain_part.get_content())
        self.assertIn("<strong>complete</strong>", html_part.get_content())
        self.assertEqual(
            [part.get_filename() for part in attached_parts],
            ["notes.txt", "pixel.png"],
        )
        self.assertEqual(
            [part.get_content_type() for part in attached_parts],
            ["text/plain", "image/png"],
        )
        self.assertEqual(attached_parts[0].get_payload(decode=True), b"Release notes")
        self.assertEqual(attached_parts[1].get_payload(decode=True), b"\x89PNG\r\n")

    def test_rejects_unsafe_attachment_metadata(self):
        with self.assertRaisesRegex(ValueError, "filename"):
            SmtpAttachment(
                filename="../secret.txt",
                content_type="text/plain",
                data=b"secret",
            )
        with self.assertRaisesRegex(ValueError, "content type"):
            SmtpAttachment(
                filename="notes.txt",
                content_type="text/plain; charset=utf-8",
                data=b"notes",
            )

    def test_uses_implicit_tls_for_ssl_mode(self):
        config = SmtpConfig(
            host="smtp.example.com",
            port=465,
            username="person@example.com",
            password="app-password",
            security="ssl",
        )
        client = Mock()

        with patch(
            "hidemyemail_generator.outbox.smtplib.SMTP_SSL", return_value=client
        ) as constructor:
            check_smtp_connection(config)

        constructor.assert_called_once()
        client.starttls.assert_not_called()
        client.login.assert_called_once_with("person@example.com", "app-password")
        client.quit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
