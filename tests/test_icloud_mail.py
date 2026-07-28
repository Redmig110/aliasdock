import asyncio
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch

import aiohttp

from hidemyemail_generator.icloud_mail import (
    HiddenMailSender,
    ICloudMailAttachment,
    ICloudMailClient,
    ICloudMailError,
    ICloudMailServices,
    ICloudReplyContext,
    discover_icloud_mail_services,
    resolve_hidden_icloud_senders,
)


class _FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload
        self.json_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    async def json(self, *, content_type=None):
        self.json_calls += 1
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class _FakeSession:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.request_calls = []

    def request(self, method, url, **kwargs):
        self.request_calls.append((method, url, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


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

    async def test_maps_non_json_auth_failure_before_reading_response_body(self):
        response = _FakeResponse(401, ValueError("HTML login page"))
        session = _FakeSession(response)
        self.client._session = session

        with self.assertRaises(ICloudMailError) as context:
            await self.client._request_json(
                "POST",
                "https://p50-mailws.icloud.com/wm/message",
                json={"method": "send"},
            )

        self.assertEqual(context.exception.code, "icloud_session_invalid")
        self.assertEqual(response.json_calls, 0)
        self.assertEqual(len(session.request_calls), 1)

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
        self.assertFalse(request.kwargs["retry_transport_errors"])
        self.assertEqual(request.kwargs["transport_error_code"], "icloud_send_unknown")

    async def test_does_not_retry_send_when_delivery_result_is_unknown(self):
        self.client.resolve_hidden_sender = AsyncMock(
            return_value=self.client._hidden_sender_from_payload(
                {
                    "hme": "hidden@icloud.com",
                    "forwardToEmail": "owner@icloud.com",
                    "recipientMailId": "recipient@example.com",
                    "replyToAddress": "relay@icloud.com",
                    "isActive": True,
                }
            )
        )
        session = _FakeSession(aiohttp.ClientConnectionError("response lost"))
        self.client._session = session

        with self.assertRaises(ICloudMailError) as context:
            await self.client.send_hidden_message(
                recipient="recipient@example.com",
                subject="Hello",
                text_body="Plain body",
            )

        self.assertEqual(context.exception.code, "icloud_send_unknown")
        self.assertEqual(len(session.request_calls), 1)

    async def test_uploads_and_sends_hidden_message_attachment(self):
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
            side_effect=[
                {
                    "status": 201,
                    "uid": "upload-uid",
                    "url": (
                        "/wm/messagepart/notes%20draft.txt"
                        "?guid=cachedpart%3Aattachment-guid"
                    ),
                    "msgPart": {
                        "type": "CoreMail.MessagePart",
                        "guid": "cachedpart:attachment-guid",
                        "datatype": "text/plain",
                        "encoding": "base64",
                        "name": "notes draft.txt",
                        "filename": "notes draft.txt",
                        "url": (
                            "/wm/messagepart/notes%20draft.txt"
                            "?guid=cachedpart%3Aattachment-guid"
                        ),
                        "size": 13,
                    },
                },
                {"jsonrpc": "2.0", "id": "1", "result": {"guid": "sent-1"}},
            ]
        )

        with patch(
            "hidemyemail_generator.icloud_mail.uuid.uuid4",
            return_value="attachment-id",
        ):
            await self.client.send_hidden_message(
                recipient="recipient@example.com",
                subject="Hello",
                text_body="Plain body",
                attachments=[
                    ICloudMailAttachment(
                        filename="notes draft.txt",
                        content_type="text/plain",
                        data=b"Release notes",
                    )
                ],
            )

        upload_request, send_request = self.client._request_json.await_args_list
        upload_url = urlsplit(upload_request.args[1])
        self.assertEqual(upload_request.args[0], "POST")
        self.assertEqual(upload_url.path, "/wm/messagepart")
        self.assertEqual(
            parse_qs(upload_url.query),
            {
                "X-id": ["attachment-id"],
                "X-type": ["text/plain"],
                "X-size": ["13"],
                "X-name": ["notes draft.txt"],
            },
        )
        self.assertEqual(upload_request.kwargs["data"], b"Release notes")
        self.assertEqual(upload_request.kwargs["timeout"].total, 180)
        self.assertFalse(upload_request.kwargs["retry_transport_errors"])
        self.assertEqual(
            upload_request.kwargs["headers"],
            {
                "X-channel": "XHR",
                "Content-Type": "multipart/form-data",
                "X-File-Name": "notes%20draft.txt",
                "X-File-Size": "13",
            },
        )
        attachments = send_request.kwargs["json"]["params"]["attachments"]
        self.assertEqual(
            attachments,
            [
                {
                    "guid": "cachedpart:attachment-guid",
                    "name": "notes draft.txt",
                    "url": (
                        "https://p50-mailws.icloud.com/wm/messagepart/notes%20draft.txt"
                        "?guid=cachedpart%3Aattachment-guid"
                    ),
                    "contentID": "cachedpart:attachment-guid",
                    "size": 13,
                    "mailDropExpirationDate": None,
                    "isMailDropThumbnail": False,
                    "datatype": "text/plain",
                    "contentDisposition": None,
                    "related": None,
                    "mailDropStreamingUrl": None,
                }
            ],
        )

    async def test_rejects_untrusted_attachment_metadata_before_send(self):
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
            return_value={
                "status": 200,
                "msgPart": {
                    "type": "CoreMail.MessagePart",
                    "guid": "cachedpart:attachment-guid",
                    "datatype": "text/plain",
                    "encoding": "base64",
                    "name": "notes.txt",
                    "filename": "notes.txt",
                    "url": "https://attacker.example/attachment",
                    "size": 4,
                },
            }
        )

        with self.assertRaises(ICloudMailError) as context:
            await self.client.send_hidden_message(
                recipient="recipient@example.com",
                subject="Hello",
                text_body="Plain body",
                attachments=[
                    ICloudMailAttachment(
                        filename="notes.txt",
                        content_type="text/plain",
                        data=b"test",
                    )
                ],
            )

        self.assertEqual(context.exception.code, "icloud_attachment_invalid")
        self.client._request_json.assert_awaited_once()

    async def test_rejects_attachment_url_for_a_different_cached_part(self):
        self.client._request_json = AsyncMock(
            return_value={
                "status": 200,
                "uid": "upload-uid",
                "url": "/wm/messagepart/notes.txt?guid=cachedpart%3Aother-guid",
                "msgPart": {
                    "type": "CoreMail.MessagePart",
                    "guid": "cachedpart:attachment-guid",
                    "datatype": "text/plain",
                    "encoding": "base64",
                    "name": "notes.txt",
                    "filename": "notes.txt",
                    "url": "/wm/messagepart/notes.txt?guid=cachedpart%3Aother-guid",
                    "size": 4,
                },
            }
        )

        with self.assertRaises(ICloudMailError) as context:
            await self.client.upload_attachment(
                ICloudMailAttachment(
                    filename="notes.txt",
                    content_type="text/plain",
                    data=b"test",
                )
            )

        self.assertEqual(context.exception.code, "icloud_attachment_invalid")

    async def test_bounds_total_attachment_upload_time(self):
        self.client.resolve_hidden_sender = AsyncMock(
            return_value=self.client._hidden_sender_from_payload(
                {
                    "hme": "hidden@icloud.com",
                    "forwardToEmail": "owner@icloud.com",
                    "recipientMailId": "recipient@example.com",
                    "replyToAddress": "relay@icloud.com",
                    "isActive": True,
                }
            )
        )

        async def delayed_upload(_attachment):
            await asyncio.sleep(1)

        self.client.upload_attachment = AsyncMock(side_effect=delayed_upload)
        with (
            patch(
                "hidemyemail_generator.icloud_mail.ICLOUD_ATTACHMENT_BATCH_TIMEOUT_SECONDS",
                0.001,
            ),
            self.assertRaises(ICloudMailError) as context,
        ):
            await self.client.send_hidden_message(
                recipient="recipient@example.com",
                subject="Hello",
                text_body="Plain body",
                attachments=[
                    ICloudMailAttachment(
                        filename="notes.txt",
                        content_type="text/plain",
                        data=b"test",
                    )
                ],
            )

        self.assertEqual(context.exception.code, "icloud_attachment_timeout")

    async def test_validates_attachment_types_before_resolving_sender(self):
        self.client.resolve_hidden_sender = AsyncMock()

        with self.assertRaises(ValueError):
            await self.client.send_hidden_message(
                recipient="recipient@example.com",
                subject="Hello",
                text_body="Plain body",
                attachments=[object()],
            )

        self.client.resolve_hidden_sender.assert_not_awaited()

    def test_rejects_attachment_filename_that_cannot_be_encoded_as_utf8(self):
        with self.assertRaises(ValueError):
            ICloudMailAttachment(
                filename="\ud800.txt",
                content_type="text/plain",
                data=b"test",
            )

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
