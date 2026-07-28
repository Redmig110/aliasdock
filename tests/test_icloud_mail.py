import unittest
from unittest.mock import AsyncMock, patch

from hidemyemail_generator.icloud_mail import (
    HiddenMailSender,
    ICloudMailClient,
    ICloudMailError,
    ICloudMailServices,
    ICloudReplyContext,
    discover_icloud_mail_services,
    resolve_hidden_icloud_senders,
)


class ICloudMailServiceDiscoveryTests(unittest.TestCase):
    def test_discovers_account_specific_mail_services(self):
        services = discover_icloud_mail_services(
            {
                "dsInfo": {"dsid": "123456"},
                "webservices": {
                    "mail": {"url": "https://p50-mailws.icloud.com:443"},
                    "premiummailsettings": {
                        "url": "https://p118-maildomainws.icloud.com"
                    },
                },
            },
            "global",
        )

        self.assertEqual(services.dsid, "123456")
        self.assertEqual(services.mail_base_url, "https://p50-mailws.icloud.com")
        self.assertEqual(
            services.premium_mail_settings_base_url,
            "https://p118-maildomainws.icloud.com",
        )

    def test_rejects_untrusted_service_hosts(self):
        with self.assertRaisesRegex(ICloudMailError, "trusted iCloud host"):
            discover_icloud_mail_services(
                {
                    "dsInfo": {"dsid": "123456"},
                    "webservices": {
                        "mail": {"url": "https://attacker.example/mail"},
                        "premiummailsettings": {
                            "url": "https://p118-maildomainws.icloud.com"
                        },
                    },
                },
                "global",
            )


class ICloudMailClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.services = ICloudMailServices(
            mail_base_url="https://p50-mailws.icloud.com",
            premium_mail_settings_base_url=("https://p118-maildomainws.icloud.com"),
            dsid="123456",
        )
        self.client = ICloudMailClient(
            "X-APPLE-WEBAUTH-USER=test",
            "global",
            self.services,
            client_id="client-id",
        )

    async def test_resolves_or_registers_a_hidden_sender_for_recipient(self):
        self.client._request_json = AsyncMock(
            return_value={
                "success": True,
                "result": {
                    "hme": {
                        "hme": "hidden@icloud.com",
                        "forwardToEmail": "owner@icloud.com",
                        "recipientMailId": "recipient@example.com",
                        "replyToAddress": "relay@icloud.com",
                        "createTimestamp": 42,
                        "isActive": True,
                    }
                },
            }
        )

        sender = await self.client.resolve_hidden_sender("recipient@example.com")

        self.assertEqual(sender.address, "hidden@icloud.com")
        self.assertEqual(sender.forward_to_address, "owner@icloud.com")
        self.assertEqual(sender.recipient_address, "recipient@example.com")
        self.assertEqual(sender.reply_to_address, "relay@icloud.com")
        self.assertTrue(sender.reused_existing)
        self.client._request_json.assert_awaited_once_with(
            "POST",
            "https://p118-maildomainws.icloud.com/v1/hme/mail/fetchOrRegister",
            json={"recipientEmailId": "recipient@example.com"},
        )

    async def test_sends_new_message_from_server_resolved_hidden_address(self):
        self.client.resolve_hidden_sender = AsyncMock(
            return_value=self.client._hidden_sender_from_payload(
                {
                    "hme": "hidden@icloud.com",
                    "forwardToEmail": "owner@icloud.com",
                    "recipientMailId": "recipient@example.com",
                    "replyToAddress": "relay@icloud.com",
                    "createTimestamp": 42,
                    "isActive": True,
                }
            )
        )
        self.client._request_json = AsyncMock(
            return_value={"jsonrpc": "2.0", "id": "1", "result": {"guid": "sent-1"}}
        )

        delivery = await self.client.send_hidden_message(
            recipient="recipient@example.com",
            subject="Hello",
            text_body="Plain body",
            html_body="<p>Plain <strong>body</strong></p>",
        )

        self.assertEqual(delivery.sender, "hidden@icloud.com")
        self.assertEqual(delivery.recipient, "recipient@example.com")
        self.assertEqual(delivery.relay_address, "relay@icloud.com")
        self.assertEqual(delivery.owner_address, "owner@icloud.com")
        request = self.client._request_json.await_args
        self.assertEqual(
            request.args[:2], ("POST", "https://p50-mailws.icloud.com/wm/message")
        )
        rpc = request.kwargs["json"]
        self.assertEqual(rpc["method"], "send")
        self.assertEqual(rpc["params"]["from"], "owner@icloud.com")
        self.assertEqual(rpc["params"]["to"], "relay@icloud.com")
        self.assertEqual(rpc["params"]["recents"], "recipient@example.com")
        self.assertEqual(rpc["params"]["textBody"], "Plain body")
        self.assertEqual(rpc["params"]["body"], "<p>Plain <strong>body</strong></p>")
        self.assertTrue(rpc["params"]["isHME"])
        self.assertEqual(rpc["params"]["attachments"], [])

    async def test_rejects_hidden_route_for_a_different_recipient(self):
        self.client._request_json = AsyncMock(
            return_value={
                "success": True,
                "result": {
                    "hme": {
                        "hme": "hidden@icloud.com",
                        "forwardToEmail": "owner@icloud.com",
                        "recipientMailId": "different@example.com",
                        "replyToAddress": "relay@icloud.com",
                        "createTimestamp": 42,
                        "isActive": True,
                    }
                },
            }
        )

        with self.assertRaisesRegex(ICloudMailError, "different recipient"):
            await self.client.resolve_hidden_sender("recipient@example.com")

    async def test_rejects_send_when_hidden_address_changes_after_preview(self):
        self.client.resolve_hidden_sender = AsyncMock(
            return_value=self.client._hidden_sender_from_payload(
                {
                    "hme": "changed@icloud.com",
                    "forwardToEmail": "owner@icloud.com",
                    "recipientMailId": "recipient@example.com",
                    "replyToAddress": "relay@icloud.com",
                    "createTimestamp": 42,
                    "isActive": True,
                }
            )
        )
        self.client._request_json = AsyncMock()

        with self.assertRaises(ICloudMailError) as context:
            await self.client.send_hidden_message(
                recipient="recipient@example.com",
                subject="Hello",
                text_body="Plain body",
                expected_sender="previewed@icloud.com",
            )

        self.assertEqual(context.exception.code, "icloud_sender_changed")
        self.client._request_json.assert_not_awaited()

    async def test_uses_requested_recipient_when_provider_omits_recipient_mail_id(self):
        self.client._request_json = AsyncMock(
            return_value={
                "success": True,
                "result": {
                    "hme": {
                        "hme": "hidden@icloud.com",
                        "forwardToEmail": "owner@icloud.com",
                        "recipientMailId": "",
                        "replyToAddress": "relay@icloud.com",
                        "createTimestamp": 42,
                        "isActive": True,
                    }
                },
            }
        )

        route = await self.client.resolve_hidden_sender("recipient@example.com")

        self.assertEqual(route.recipient_address, "recipient@example.com")

    async def test_sends_reply_with_provider_thread_headers(self):
        self.client.resolve_hidden_sender = AsyncMock(
            return_value=self.client._hidden_sender_from_payload(
                {
                    "hme": "hidden@icloud.com",
                    "forwardToEmail": "owner@icloud.com",
                    "recipientMailId": "sender@example.com",
                    "replyToAddress": "relay@icloud.com",
                    "createTimestamp": 42,
                    "isActive": True,
                }
            )
        )
        self.client._request_json = AsyncMock(
            return_value={"jsonrpc": "2.0", "id": "1", "result": {}}
        )

        await self.client.send_hidden_message(
            recipient="sender@example.com",
            subject="Re: Hello",
            text_body="Reply body",
            reply=ICloudReplyContext(
                message_guid="message:INBOX/27",
                message_id="<current@example.com>",
                references=("<first@example.com>", "<current@example.com>"),
                expected_sender="hidden@icloud.com",
            ),
        )

        params = self.client._request_json.await_args.kwargs["json"]["params"]
        self.assertEqual(params["from"], "owner@icloud.com")
        self.assertEqual(params["to"], "relay@icloud.com")
        self.assertEqual(params["recents"], "sender@example.com")
        self.assertEqual(params["mode"], "reply")
        self.assertEqual(params["msgGuid"], "message:INBOX/27")
        self.assertEqual(params["headerInReplyTo"], ["<current@example.com>"])
        self.assertEqual(
            params["headerReferences"],
            ["<first@example.com>", "<current@example.com>"],
        )

    async def test_rejects_reply_when_icloud_resolves_a_different_hidden_address(self):
        self.client.resolve_hidden_sender = AsyncMock(
            return_value=self.client._hidden_sender_from_payload(
                {
                    "hme": "different@icloud.com",
                    "forwardToEmail": "owner@icloud.com",
                    "recipientMailId": "sender@example.com",
                    "replyToAddress": "relay@icloud.com",
                    "createTimestamp": 42,
                    "isActive": True,
                }
            )
        )
        self.client._request_json = AsyncMock()

        with self.assertRaisesRegex(ICloudMailError, "does not match"):
            await self.client.send_hidden_message(
                recipient="sender@example.com",
                subject="Re: Hello",
                text_body="Reply body",
                reply=ICloudReplyContext(
                    message_guid="message:INBOX/27",
                    expected_sender="hidden@icloud.com",
                ),
            )

        self.client._request_json.assert_not_awaited()

    async def test_bulk_route_resolution_reuses_one_client_and_skips_failures(self):
        routes = [
            HiddenMailSender(
                address="first-hidden@icloud.com",
                forward_to_address="owner@icloud.com",
                recipient_address="first@example.com",
                reply_to_address="first-relay@icloud.com",
                active=True,
                reused_existing=True,
            ),
            ICloudMailError("Route unavailable"),
            HiddenMailSender(
                address="second-hidden@icloud.com",
                forward_to_address="owner@icloud.com",
                recipient_address="second@example.com",
                reply_to_address="second-relay@icloud.com",
                active=True,
                reused_existing=True,
            ),
        ]
        account_info = {
            "dsInfo": {"dsid": "123456"},
            "webservices": {
                "mail": {"url": "https://p50-mailws.icloud.com"},
                "premiummailsettings": {"url": "https://p118-maildomainws.icloud.com"},
            },
        }

        with patch("hidemyemail_generator.icloud_mail.ICloudMailClient") as client_type:
            client = client_type.return_value
            client.__aenter__.return_value = client
            client.resolve_hidden_sender = AsyncMock(side_effect=routes)

            resolved = await resolve_hidden_icloud_senders(
                "X-APPLE-WEBAUTH-USER=test",
                "global",
                account_info,
                recipients=[
                    "first@example.com",
                    "broken@example.com",
                    "second@example.com",
                    "FIRST@example.com",
                ],
            )

        self.assertEqual(
            [route.address for route in resolved],
            ["first-hidden@icloud.com", "second-hidden@icloud.com"],
        )
        client_type.assert_called_once()
        self.assertEqual(client.resolve_hidden_sender.await_count, 3)
        self.assertCountEqual(
            [call.args[0] for call in client.resolve_hidden_sender.await_args_list],
            ["first@example.com", "broken@example.com", "second@example.com"],
        )


if __name__ == "__main__":
    unittest.main()
