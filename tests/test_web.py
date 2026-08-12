import asyncio
import base64
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner

from hidemyemail_generator.inbox import (
    InboxConfig,
    MessageDeletion,
    MessageOperationConflictError,
    MessageOperationInProgressError,
    MessageOperationUnknownError,
    StaleMessageReferenceError,
    connect_db,
    get_address,
    load_config,
    save_config,
    upsert_address,
    upsert_hme_outbound_route,
)
from hidemyemail_generator.icloud_mail import (
    HiddenMailSender,
    HiddenMailSenderResult,
    ICloudMailAttachment,
    ICloudMailDelivery,
    ICloudMailError,
)
from hidemyemail_generator.inbox_push import MailboxSyncResult
from hidemyemail_generator.main import load_cookie_context
from hidemyemail_generator.outbox import (
    SmtpAttachment,
    SmtpDelivery,
    SmtpInlineImage,
    load_smtp_config,
)
from hidemyemail_generator.web import (
    ICLOUD_ACCOUNT_RUNTIME_LOCK_KEY,
    ICLOUD_ACCOUNT_STORE_KEY,
    INBOX_EVENT_BROKER_KEY,
    ApiError,
    InboxEventBroker,
    ICloudAccountStore,
    WebConfig,
    _fetch_remote_message_image,
    _resolve_public_image_host,
    create_app,
    handle_events,
    main as web_main,
)


class FakeHideMyEmail:
    generated = 0
    listed_rows = []
    deactivated = []
    deleted = []
    updated_metadata = []

    def __init__(self, cookies: str, region: str, maildomain_host: str = ""):
        self.cookies = cookies
        self.region = region
        self.maildomain_host = maildomain_host

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return None

    async def generate_email(self) -> dict:
        type(self).generated += 1
        email = f"alias-{type(self).generated}@icloud.com"
        return {"success": True, "result": {"hme": email}}

    async def reserve_email(self, email: str, label: str, note: str) -> dict:
        return {"success": True, "result": {"hme": email}}

    async def list_email(self) -> dict:
        return {"success": True, "result": {"hmeEmails": type(self).listed_rows}}

    async def deactivate_email(self, anonymous_id: str) -> dict:
        type(self).deactivated.append(anonymous_id)
        return {"success": True, "result": {"message": "success"}}

    async def delete_email(self, anonymous_id: str) -> dict:
        type(self).deleted.append(anonymous_id)
        return {"success": True, "result": {"message": "success"}}

    async def update_email_metadata(
        self, anonymous_id: str, label: str, note: str | None = None
    ) -> dict:
        payload = {"anonymousId": anonymous_id, "label": label}
        if note is not None:
            payload["note"] = note
        type(self).updated_metadata.append(payload)
        for row in type(self).listed_rows:
            if row.get("anonymousId") == anonymous_id:
                row["label"] = label
                if note is not None:
                    row["note"] = note
        return {"success": True, "result": {"message": "success"}}


class WebApplicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tempdir.name)
        self.config = WebConfig.from_data_dir(self.data_dir)
        self.client = TestClient(
            TestServer(create_app(self.config, enable_inbox_push=False))
        )
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tempdir.cleanup()

    def _save_inbox_config(
        self,
        *,
        username: str = "person@example.com",
        sent_folder: str = "Sent Messages",
        junk_folder: str = "Junk",
    ) -> InboxConfig:
        config = InboxConfig(
            host="imap.example.com",
            port=993,
            username=username,
            password="app-password",
            folder="INBOX",
            sent_folder=sent_folder,
            junk_folder=junk_folder,
            trash_folder="Trash",
            use_ssl=True,
        )
        save_config(config, str(self.config.inbox_config_file))
        return config

    async def test_serves_dashboard_with_security_headers(self):
        response = await self.client.get("/")

        self.assertEqual(response.status, 200)
        self.assertIn("text/html", response.headers["Content-Type"])
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])
        page = await response.text()
        self.assertIn("<title>IC-VeilMail | 本地控制台</title>", page)
        self.assertIn("<strong>IC-VeilMail</strong>", page)
        self.assertIn('data-lucide="cloud"', page)
        self.assertNotIn('data-lucide="shield-check"', page)
        self.assertIn("/assets/favicon.svg?v=2.0.0-42", page)
        self.assertIn('id="smtp-config-form"', page)
        self.assertIn('id="compose-dialog"', page)
        self.assertIn('id="compose-rich-body"', page)
        self.assertIn('id="compose-attachment-input"', page)
        self.assertIn('id="compose-inline-image-input"', page)
        self.assertIn('id="compose-inline-image-button"', page)
        self.assertIn('id="compose-transport-smtp"', page)
        self.assertIn('id="compose-transport-icloud"', page)
        self.assertIn(">自动隐藏</button>", page)
        self.assertIn("发送时由 Apple 创建或复用", page)
        self.assertIn('id="icloud-send-confirm-dialog"', page)
        self.assertIn('id="icloud-send-confirm-address"', page)
        self.assertIn('id="icloud-send-confirm-attachments"', page)
        self.assertIn('id="generate-mode-reserve"', page)
        self.assertIn('id="generate-mode-mail-route"', page)
        self.assertIn('id="generate-recipient"', page)
        self.assertNotIn("iCloud 自动匹配", page)
        self.assertIn('id="message-detail-reply-button"', page)
        self.assertIn('id="message-detail-address-label"', page)
        self.assertIn('id="message-detail-sender-label"', page)
        self.assertIn('id="message-detail-time-label"', page)
        self.assertIn('id="message-detail-view-html"', page)
        self.assertIn('id="message-detail-view-text"', page)
        self.assertIn('id="message-detail-images-button"', page)
        self.assertIn('id="message-detail-images-label"', page)
        self.assertIn('data-lucide="image"', page)
        self.assertIn('id="message-detail-html"', page)
        self.assertIn(
            'sandbox="allow-scripts allow-popups allow-popups-to-escape-sandbox"',
            page,
        )
        self.assertIn('referrerpolicy="no-referrer"', page)
        self.assertIn("0 / 10 个 · 正文图片 0 · 0 B / 14 MB", page)
        self.assertIn('id="imap-trash-folder"', page)
        self.assertIn('id="imap-sent-folder"', page)
        self.assertIn('id="imap-junk-folder"', page)
        self.assertNotIn('value="Sent Messages" required', page)
        self.assertIn('data-mailbox="inbox"', page)
        self.assertIn('data-mailbox="sent"', page)
        self.assertIn('data-mailbox="junk"', page)
        self.assertIn('id="message-resolution-dialog"', page)
        self.assertIn('id="message-detail-dialog"', page)
        self.assertIn("/assets/app.css?v=2.0.0-52", page)
        self.assertIn("/assets/app.js?v=2.0.0-49", page)
        self.assertIn('id="message-search"', page)
        self.assertIn('aria-label="搜索邮件"', page)
        self.assertIn('id="select-all-messages"', page)
        self.assertIn('id="select-all-messages-mobile"', page)
        self.assertIn('id="message-batch-actions"', page)
        self.assertIn('id="batch-trash-button"', page)
        self.assertIn('id="batch-permanent-button"', page)
        self.assertIn('id="inbox-push-status"', page)
        self.assertIn('<th scope="col">操作</th>', page)
        self.assertIn('class="table-surface addresses-table-surface"', page)
        self.assertIn('class="icon-button sidebar-theme-button"', page)
        self.assertIn('class="stacked-form imap-settings-form"', page)
        self.assertIn('id="address-label-dialog"', page)
        self.assertIn('id="address-label-form"', page)
        self.assertIn('id="address-label-local-button"', page)
        self.assertIn('id="address-label-save-button"', page)
        self.assertIn("仅本地", page)
        self.assertIn("同步 iCloud", page)
        self.assertIn('data-view="dashboard" aria-label="概览" title="概览"', page)
        self.assertIn('data-view="addresses" aria-label="地址" title="地址"', page)
        self.assertIn('data-view="inbox" aria-label="收件台" title="收件台"', page)
        self.assertIn('data-view="settings" aria-label="设置" title="设置"', page)
        self.assertIn('id="icloud-account-select"', page)
        self.assertIn('id="manage-accounts-button"', page)
        self.assertIn('id="account-manager-dialog"', page)
        self.assertIn('id="account-create-form"', page)

    async def test_serves_generic_cloud_favicon(self):
        response = await self.client.get("/assets/favicon.svg")

        self.assertEqual(response.status, 200)
        self.assertIn("image/svg+xml", response.headers["Content-Type"])
        icon = await response.text()
        self.assertIn("lucide-cloud", icon)
        self.assertNotIn("lucide-shield-check", icon)

    async def test_ui_styles_preserve_responsive_quality_contracts(self):
        response = await self.client.get("/assets/app.css")

        self.assertEqual(response.status, 200)
        stylesheet = await response.text()
        self.assertRegex(
            stylesheet,
            r"(?s)\.copy-button\s*\{[^}]*width:\s*44px;[^}]*height:\s*44px;",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)\.message-subject-button\s*\{[^}]*min-height:\s*44px;",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)@media \(max-width: 900px\).*?"
            r"\.addresses-table-surface \.data-table\s*\{[^}]*min-width:\s*0;",
        )
        self.assertIn("repeat(auto-fit, minmax(220px, 1fr))", stylesheet)
        self.assertRegex(
            stylesheet,
            r"(?s)\.trash-message-button\s*\{[^}]*color:\s*var\(--amber\);",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)\.delete-button\s*\{[^}]*color:\s*var\(--danger\);",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)\.sidebar-footer\s*\{[^}]*display:\s*grid;",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)\.compose-inline-image-remove\s*\{[^}]*"
            r"width:\s*44px;[^}]*height:\s*44px;",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)#cookie-content\s*\{[^}]*min-height:\s*196px;",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)\.settings-grid\s*\{[^}]*align-items:\s*stretch;",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)@media \(min-width: 1161px\).*?"
            r"\.settings-section-icloud\s*\{[^}]*"
            r"grid-template-rows:\s*auto minmax\(0,\s*1fr\) auto;.*?"
            r"\.settings-section-icloud #cookie-content\s*\{[^}]*flex:\s*1;",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)select option\s*\{[^}]*background-color:\s*"
            r"var\(--surface-raised\);[^}]*color:\s*var\(--text\);",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)\.generator-form\s*\{[^}]*align-content:\s*start;",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)\.generation-output\s*\{[^}]*max-height:\s*"
            r"clamp\(420px,\s*55vh,\s*620px\);[^}]*"
            r"overscroll-behavior:\s*contain;[^}]*"
            r"scrollbar-gutter:\s*stable;",
        )
        self.assertRegex(
            stylesheet,
            r"(?s)\.imap-settings-form\s*\{[^}]*grid-template-columns:\s*"
            r"repeat\(2,\s*minmax\(0,\s*1fr\)\);",
        )

        response = await self.client.get("/assets/app.js")
        self.assertEqual(response.status, 200)
        script = await response.text()
        self.assertIn("/api/addresses/label", script)
        self.assertIn("/api/icloud/addresses/label", script)
        self.assertIn("theme-toggle-label", script)
        self.assertIn("handleComposeEditorPaste", script)
        self.assertIn("handleComposeEditorDrop", script)
        self.assertIn("body.inlineImages = inlineImages", script)
        self.assertIn(
            "body.attachments = await serializeComposeAttachments(attachmentFiles)",
            script,
        )
        self.assertIn("state.composeInlineImageReads", script)
        self.assertIn("attachmentsUnchanged", script)
        self.assertIn(
            '{ attachmentFiles: attachments, transport: "icloud", preview }',
            script,
        )
        self.assertIn("remove.disabled = state.smtpSending", script)
        self.assertIn("result.reusedExistingAddress", script)
        self.assertIn("loadAddresses().catch", script)
        self.assertIn("statusLoadRequestId", script)
        self.assertIn("addressLoadRequestId", script)
        self.assertIn("邮件已发送，本地记录失败", script)
        self.assertIn('params.set("box", state.mailbox)', script)
        self.assertIn('sentMailbox ? "隐私发件地址"', script)
        self.assertNotIn("sentMailbox ? row.hme_address || row.sender", script)
        self.assertIn("MESSAGE_VIEWER_URL", script)
        self.assertIn("ic-veilmail:viewer-ready", script)
        self.assertIn("ic-veilmail:viewer-rendered", script)
        self.assertIn("ic-veilmail:render-message", script)
        self.assertIn("messageDetailRemoteImages", script)
        self.assertIn("messageDetailRemoteImageCount", script)
        self.assertIn("&remote=1", script)
        self.assertIn("imageProxyBase: `/api/messages/${encodeURIComponent", script)
        self.assertIn("发件方可能获知图片已打开", script)
        self.assertIn("detail?.body_html?.trim()", script)
        self.assertIn("/api/generate/mail-routes", script)
        self.assertIn("/api/icloud/mail/preview", script)
        self.assertIn("expectedSender: preview.sender", script)
        self.assertIn("cc: smtpMode ?", script)
        self.assertIn("scheduleOutboundMailboxSync", script)
        self.assertIn("OUTBOUND_SYNC_RETRY_DELAYS", script)
        self.assertIn("runOutboundMailboxSync", script)
        self.assertIn("generated-route-state", script)
        self.assertIn('reused ? "复用" : "新建"', script)
        self.assertIn('request.headers["X-IC-VeilMail-Account"]', script)
        self.assertIn("switchAccount(accountId)", script)
        self.assertIn("resetAccountScopedState()", script)
        self.assertIn("/api/accounts/active", script)
        self.assertIn("/api/events?account=", script)
        self.assertIn("accountEpoch", script)
        self.assertIn("accountMutationCount", script)
        self.assertIn("resetGeneratedOutput", script)
        self.assertIn("state.smtpSendRequestId += 1", script)
        self.assertIn("state.inboxEventSource?.close()", script)
        self.assertRegex(
            script,
            r"(?s)async function openReplyFromRow\(row\).*?"
            r"captureAccountContext\(\).*?isCurrentAccountContext\(context\)",
        )
        self.assertRegex(
            script,
            r"(?s)async function refreshInboxFromPush\(\).*?"
            r"captureAccountContext\(\).*?isCurrentAccountContext\(context\)",
        )

    async def test_serves_isolated_message_viewer_with_restricted_policy(self):
        response = await self.client.get("/assets/message-viewer.html")

        self.assertEqual(response.status, 200)
        policy = response.headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", policy)
        self.assertIn("script-src 'self'", policy)
        self.assertIn("style-src 'unsafe-inline'", policy)
        self.assertIn("img-src data:;", policy)
        self.assertNotIn("img-src data: https:", policy)
        self.assertIn("connect-src 'none'", policy)
        self.assertIn("frame-src 'none'", policy)
        self.assertNotIn("script-src 'unsafe-inline'", policy)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        page = await response.text()
        self.assertIn("/assets/message-viewer.js?v=2.0.0-43", page)

        response = await self.client.get("/assets/message-viewer.html?remote=1")
        remote_policy = response.headers["Content-Security-Policy"]
        self.assertIn("img-src data: 'self'", remote_policy)
        self.assertNotIn("img-src data: https:", remote_policy)
        self.assertNotIn("img-src data: http:", remote_policy)

        response = await self.client.get("/assets/message-viewer.js")
        script = await response.text()
        self.assertEqual(response.status, 200)
        self.assertIn("event.source !== window.parent", script)
        self.assertIn('document.createElement("template")', script)
        self.assertIn("document.write(result.html)", script)
        self.assertIn(
            "allowRemoteImages: event.data.allowRemoteImages === true", script
        )
        self.assertIn("normalizeImageSource", script)
        self.assertIn("normalizeImageProxyBase", script)
        self.assertIn("proxyRemoteImage", script)
        self.assertIn("isTrackingPixel", script)
        self.assertIn("remoteImageCount", script)
        self.assertIn("blockedRemoteImageCount", script)
        self.assertIn(
            'const imagePolicy = remoteImagesEnabled ? "data: \'self\'" : "data:"',
            script,
        )
        self.assertIn("img:not([src]) { display: none !important; }", script)
        self.assertIn("@media (max-width: 600px)", script)
        self.assertIn("body * { box-sizing: border-box !important", script)
        self.assertIn("overflow-x: auto !important", script)
        self.assertIn("overflow-wrap: anywhere !important", script)

    async def test_status_initializes_empty_local_store(self):
        response = await self.client.get("/api/status")
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["counts"]["addresses"], 0)
        self.assertFalse(payload["data"]["cookie"]["configured"])
        self.assertFalse(payload["data"]["inbox"]["configured"])
        self.assertFalse(payload["data"]["smtp"]["configured"])
        self.assertEqual(payload["data"]["inboxPush"]["status"], "disabled")
        self.assertEqual(payload["data"]["accounts"]["activeId"], "default")
        self.assertEqual(payload["data"]["accounts"]["maxAccounts"], 5)
        self.assertEqual(
            payload["data"]["accounts"]["accounts"],
            [
                {
                    "id": "default",
                    "label": "主账户",
                    "region": "global",
                    "appleId": "",
                    "displayName": "",
                    "configured": False,
                    "protected": True,
                }
            ],
        )

    async def test_account_check_retries_transient_icloud_connection_failure(self):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        account = {
            "dsInfo": {
                "appleId": "person@example.com",
                "fullName": "Example Person",
                "isHideMyEmailFeatureAvailable": True,
            },
            "userPartition": 42,
            "detectedMaildomainHost": "p42-maildomainws.icloud.com",
        }
        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(
                    side_effect=[
                        aiohttp.ClientConnectionError("connection reset"),
                        account,
                    ]
                ),
            ) as account_fetch,
            patch(
                "hidemyemail_generator.web.asyncio.sleep",
                new=AsyncMock(),
            ) as retry_sleep,
        ):
            response = await self.client.post(
                "/api/account/check",
                json={"region": "global"},
            )

        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["appleId"], "person@example.com")
        self.assertEqual(account_fetch.await_count, 2)
        retry_sleep.assert_awaited_once_with(0.4)

    async def test_account_check_maps_persistent_icloud_connection_failure(self):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(
                    side_effect=aiohttp.ClientConnectionError("connection reset")
                ),
            ) as account_fetch,
            patch(
                "hidemyemail_generator.web.asyncio.sleep",
                new=AsyncMock(),
            ) as retry_sleep,
        ):
            response = await self.client.post(
                "/api/account/check",
                json={"region": "global"},
            )

        payload = await response.json()
        self.assertEqual(response.status, 502)
        self.assertEqual(payload["error"]["code"], "icloud_account_unavailable")
        self.assertEqual(payload["error"]["message"], "无法连接 iCloud，请检查网络后重试")
        self.assertEqual(account_fetch.await_count, 3)
        self.assertEqual(retry_sleep.await_count, 2)

    async def test_account_check_does_not_retry_cookie_read_failure(self):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(side_effect=PermissionError("access denied")),
            ) as account_fetch,
            patch(
                "hidemyemail_generator.web.asyncio.sleep",
                new=AsyncMock(),
            ) as retry_sleep,
        ):
            response = await self.client.post(
                "/api/account/check",
                json={"region": "global"},
            )

        payload = await response.json()
        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "cookie_unreadable")
        account_fetch.assert_awaited_once()
        retry_sleep.assert_not_awaited()

    async def test_creates_account_and_keeps_cookie_address_and_message_data_isolated(self):
        primary_cookie = "X-APPLE-WEBAUTH-USER=primary; session=one"
        secondary_cookie = "X-APPLE-WEBAUTH-USER=secondary; session=two"
        self.config.cookie_file.write_text(primary_cookie, encoding="utf-8")
        primary_db = connect_db(str(self.config.db_file))
        try:
            upsert_address(primary_db, "primary@icloud.com", label="Primary")
            primary_db.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, recipients,
                    hme_address, subject, body_preview, created_at
                )
                VALUES ('primary-key', 'INBOX', '1', '1', 'sender@example.com',
                        'primary@icloud.com', 'primary@icloud.com', 'Primary mail',
                        'Primary body', '2026-08-08T00:00:00+00:00')
                """
            )
            primary_db.commit()
        finally:
            primary_db.close()

        response = await self.client.post(
            "/api/accounts",
            json={"label": "工作账户", "region": "china"},
        )
        payload = await response.json()
        self.assertEqual(response.status, 201)
        secondary_id = payload["data"]["account"]["id"]
        self.assertEqual(payload["data"]["activeId"], secondary_id)
        account_headers = {"X-IC-VeilMail-Account": secondary_id}

        response = await self.client.get("/api/status", headers=account_headers)
        secondary_status = (await response.json())["data"]
        self.assertEqual(secondary_status["region"], "china")
        self.assertEqual(secondary_status["counts"]["addresses"], 0)
        self.assertEqual(secondary_status["counts"]["messages"], 0)
        self.assertFalse(secondary_status["cookie"]["configured"])

        response = await self.client.put(
            "/api/cookie",
            headers=account_headers,
            json={"content": f"Cookie: {secondary_cookie}", "region": "china"},
        )
        self.assertEqual(response.status, 200)
        secondary_dir = self.data_dir / "accounts" / secondary_id
        self.assertEqual(
            load_cookie_context(str(secondary_dir / "cookies.txt"), "china")[0],
            secondary_cookie,
        )
        self.assertEqual(self.config.cookie_file.read_text(encoding="utf-8"), primary_cookie)

        secondary_db = connect_db(str(secondary_dir / "hidemyemail.db"))
        try:
            upsert_address(secondary_db, "secondary@icloud.com", label="Secondary")
        finally:
            secondary_db.close()

        response = await self.client.get("/api/addresses", headers=account_headers)
        secondary_addresses = (await response.json())["data"]["items"]
        self.assertEqual(
            [row["email"] for row in secondary_addresses],
            ["secondary@icloud.com"],
        )

        response = await self.client.get(
            "/api/addresses",
            headers={"X-IC-VeilMail-Account": "default"},
        )
        primary_addresses = (await response.json())["data"]["items"]
        self.assertEqual(
            [row["email"] for row in primary_addresses],
            ["primary@icloud.com"],
        )

    async def test_updates_persists_switches_and_deletes_secondary_accounts(self):
        response = await self.client.post(
            "/api/accounts",
            json={"label": "临时账户", "region": "global"},
        )
        created = (await response.json())["data"]["account"]
        account_id = created["id"]
        account_dir = self.data_dir / "accounts" / account_id
        self.assertTrue(account_dir.is_dir())

        response = await self.client.patch(
            f"/api/accounts/{account_id}",
            json={"label": "工作账户", "region": "china"},
        )
        updated = (await response.json())["data"]["account"]
        self.assertEqual(updated["label"], "工作账户")
        self.assertEqual(updated["region"], "china")

        response = await self.client.put(
            "/api/accounts/active",
            json={"id": "default"},
        )
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["data"]["activeId"], "default")

        registry = json.loads(
            (self.data_dir / "icloud_accounts.json").read_text(encoding="utf-8")
        )
        persisted = next(item for item in registry["accounts"] if item["id"] == account_id)
        self.assertEqual(persisted["label"], "工作账户")
        self.assertEqual(persisted["region"], "china")
        self.assertEqual(registry["activeAccountId"], "default")

        response = await self.client.delete(f"/api/accounts/{account_id}")
        self.assertEqual(response.status, 200)
        self.assertFalse(account_dir.exists())

        response = await self.client.delete("/api/accounts/default")
        payload = await response.json()
        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "protected_account")

    async def test_rejects_unknown_account_header_and_more_than_five_accounts(self):
        response = await self.client.get(
            "/api/status",
            headers={"X-IC-VeilMail-Account": "missing"},
        )
        payload = await response.json()
        self.assertEqual(response.status, 404)
        self.assertEqual(payload["error"]["code"], "account_not_found")

        for index in range(2, 6):
            response = await self.client.post(
                "/api/accounts",
                json={"label": f"账户 {index}", "region": "global"},
            )
            self.assertEqual(response.status, 201)

        response = await self.client.post(
            "/api/accounts",
            json={"label": "账户 6", "region": "global"},
        )
        payload = await response.json()
        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "account_limit_reached")

    async def test_registry_write_failures_do_not_commit_in_memory_state(self):
        store = self.client.server.app[ICLOUD_ACCOUNT_STORE_KEY]

        with patch(
            "hidemyemail_generator.web.write_private_json",
            side_effect=OSError("disk unavailable"),
        ):
            with self.assertRaises(OSError):
                store.create("失败账户", "global")

        self.assertEqual(store.snapshot()["activeId"], "default")
        self.assertEqual(len(store.snapshot()["accounts"]), 1)
        accounts_dir = self.data_dir / "accounts"
        self.assertFalse(
            accounts_dir.exists() and any(accounts_dir.iterdir()),
            "failed create must not leave account data behind",
        )

        created = store.create("工作账户", "global")
        original_label = created.label
        with patch(
            "hidemyemail_generator.web.write_private_json",
            side_effect=OSError("disk unavailable"),
        ):
            with self.assertRaises(OSError):
                store.update(created.id, label="不应提交")
            self.assertEqual(store.require(created.id).label, original_label)

            with self.assertRaises(OSError):
                store.activate("default")
            self.assertEqual(store.snapshot()["activeId"], created.id)

            with self.assertRaises(OSError):
                store.delete(created.id)
            self.assertEqual(store.snapshot()["activeId"], created.id)
            self.assertTrue((accounts_dir / created.id).exists())

    async def test_startup_reconciles_account_deletion_tombstones(self):
        store = self.client.server.app[ICLOUD_ACCOUNT_STORE_KEY]
        created = store.create("恢复账户", "global")
        account_dir = self.data_dir / "accounts" / created.id
        recovery_tombstone = account_dir.with_name(
            f".deleted-{created.id}-deadbeef"
        )
        account_dir.rename(recovery_tombstone)

        recovered = ICloudAccountStore(self.config)

        self.assertEqual(recovered.require(created.id).label, "恢复账户")
        self.assertTrue(account_dir.is_dir())
        self.assertFalse(recovery_tombstone.exists())

        recovered.delete(created.id)
        cleanup_tombstone = account_dir.with_name(
            f".deleted-{created.id}-cafebabe"
        )
        cleanup_tombstone.mkdir(parents=True)
        (cleanup_tombstone / "pending.txt").write_text("pending", encoding="utf-8")

        ICloudAccountStore(self.config)

        self.assertFalse(cleanup_tombstone.exists())

    async def test_rejects_linked_accounts_root(self):
        external_dir = self.data_dir / "external-accounts"
        external_dir.mkdir()
        accounts_dir = self.data_dir / "accounts"
        try:
            accounts_dir.symlink_to(external_dir, target_is_directory=True)
        except OSError:
            with patch.object(
                ICloudAccountStore,
                "_is_linked_directory",
                return_value=True,
            ):
                with self.assertRaises(RuntimeError):
                    ICloudAccountStore(self.config)
            return

        with self.assertRaises(RuntimeError):
            ICloudAccountStore(self.config)
        self.assertEqual(list(external_dir.iterdir()), [])

    async def test_account_lifecycle_requests_are_serialized(self):
        first = (
            await (await self.client.post(
                "/api/accounts",
                json={"label": "账户一", "region": "global"},
            )).json()
        )["data"]["account"]["id"]
        second = (
            await (await self.client.post(
                "/api/accounts",
                json={"label": "账户二", "region": "global"},
            )).json()
        )["data"]["account"]["id"]
        store = self.client.server.app[ICLOUD_ACCOUNT_STORE_KEY]
        self.assertIsInstance(
            self.client.server.app[ICLOUD_ACCOUNT_RUNTIME_LOCK_KEY], asyncio.Lock
        )
        real_activate = store.activate
        first_entered = threading.Event()
        second_entered = threading.Event()
        release_first = threading.Event()

        def controlled_activate(account_id):
            if account_id == first:
                first_entered.set()
                if not release_first.wait(2):
                    raise TimeoutError("test did not release first activation")
            elif account_id == second:
                second_entered.set()
            return real_activate(account_id)

        with patch.object(store, "activate", side_effect=controlled_activate):
            first_task = asyncio.create_task(
                self.client.put("/api/accounts/active", json={"id": first})
            )
            self.assertTrue(await asyncio.to_thread(first_entered.wait, 2))
            second_task = asyncio.create_task(
                self.client.put("/api/accounts/active", json={"id": second})
            )
            await asyncio.sleep(0.05)
            self.assertFalse(second_entered.is_set())
            release_first.set()
            first_response, second_response = await asyncio.gather(first_task, second_task)

        self.assertEqual(first_response.status, 200)
        self.assertEqual(second_response.status, 200)
        self.assertEqual(store.snapshot()["activeId"], second)
        self.assertEqual(
            self.client.server.app[INBOX_EVENT_BROKER_KEY].snapshot()["accountId"],
            second,
        )

    async def test_push_manual_sync_uses_requested_account_paths(self):
        push_service = MagicMock()
        push_service.sync_mailboxes_once.return_value = MailboxSyncResult(
            inbox=[], sent=[], junk=[]
        )
        with patch(
            "hidemyemail_generator.web.InboxPushService",
            return_value=push_service,
        ):
            client = TestClient(TestServer(create_app(self.config)))
            await client.start_server()
            try:
                response = await client.post(
                    "/api/accounts",
                    json={"label": "工作账户", "region": "global"},
                )
                account_id = (await response.json())["data"]["account"]["id"]
                account_dir = self.data_dir / "accounts" / account_id
                inbox_config = InboxConfig(
                    host="imap.work.example",
                    port=993,
                    username="work@example.com",
                    password="work-password",
                    folder="INBOX",
                    sent_folder="Sent",
                    junk_folder="Junk",
                    trash_folder="Trash",
                    use_ssl=True,
                )
                save_config(inbox_config, str(account_dir / "inbox_config.json"))
                await client.put("/api/accounts/active", json={"id": "default"})
                push_service.reset_mock()

                response = await client.post(
                    "/api/inbox/sync",
                    headers={"X-IC-VeilMail-Account": account_id},
                    json={"limit": 25},
                )

                self.assertEqual(response.status, 200)
                push_service.sync_mailboxes_once.assert_called_once_with(
                    inbox_config,
                    25,
                    reason="manual",
                    db_file=str(account_dir / "hidemyemail.db"),
                    event_scope=account_id,
                )
                push_service.sync_mailboxes_configured.assert_not_called()
            finally:
                await client.close()

    async def test_active_delete_failure_restores_push_runtime(self):
        push_service = MagicMock()
        with patch(
            "hidemyemail_generator.web.InboxPushService",
            return_value=push_service,
        ):
            client = TestClient(TestServer(create_app(self.config)))
            await client.start_server()
            try:
                response = await client.post(
                    "/api/accounts",
                    json={"label": "工作账户", "region": "global"},
                )
                account_id = (await response.json())["data"]["account"]["id"]
                account_dir = self.data_dir / "accounts" / account_id
                push_service.reset_mock()

                with patch.object(
                    Path,
                    "rename",
                    side_effect=PermissionError("directory is busy"),
                ):
                    response = await client.delete(f"/api/accounts/{account_id}")

                self.assertEqual(response.status, 500)
                self.assertEqual(
                    client.server.app[ICLOUD_ACCOUNT_STORE_KEY].snapshot()["activeId"],
                    account_id,
                )
                self.assertTrue(account_dir.exists())
                self.assertEqual(push_service.reconfigure.call_count, 2)
                self.assertEqual(
                    push_service.reconfigure.call_args_list[-1].kwargs["event_scope"],
                    account_id,
                )
            finally:
                await client.close()

    async def test_event_broker_filters_events_by_account(self):
        broker = InboxEventBroker(enabled=True, active_account_id="default")
        default_queue = broker.subscribe("default")
        secondary_queue = broker.subscribe("0123456789abcdef")

        broker.publish(
            {
                "type": "inbox_updated",
                "accountId": "default",
                "inserted": 1,
            }
        )

        self.assertEqual(default_queue.get_nowait()["accountId"], "default")
        self.assertTrue(secondary_queue.empty())

        broker.publish(
            {
                "type": "inbox_updated",
                "accountId": "0123456789abcdef",
                "inserted": 2,
            }
        )
        self.assertEqual(
            secondary_queue.get_nowait()["accountId"], "0123456789abcdef"
        )
        self.assertTrue(default_queue.empty())

        broker.reset("0123456789abcdef")
        inactive = default_queue.get_nowait()
        self.assertEqual(inactive["status"], "inactive")
        self.assertEqual(inactive["accountId"], "default")

        broker.publish(
            {
                "type": "inbox_status",
                "status": "connected",
                "accountId": "default",
            }
        )
        self.assertTrue(default_queue.empty())

    async def test_event_stream_sends_status_and_inbox_updates(self):
        response = await self.client.get("/api/events")

        self.assertEqual(response.status, 200)
        self.assertIn("text/event-stream", response.headers["Content-Type"])
        initial_event = await self._read_sse_event(response)
        self.assertEqual(initial_event["type"], "inbox_status")
        self.assertEqual(initial_event["status"], "disabled")

        broker = self.client.server.app[INBOX_EVENT_BROKER_KEY]
        broker.publish(
            {
                "type": "inbox_updated",
                "reason": "idle",
                "inserted": 2,
                "at": "2026-07-25T00:00:00+00:00",
            }
        )
        update_event = await self._read_sse_event(response)

        self.assertEqual(update_event["type"], "inbox_updated")
        self.assertEqual(update_event["reason"], "idle")
        self.assertEqual(update_event["inserted"], 2)
        self.assertEqual(update_event["accountId"], "default")
        response.close()

    async def test_event_stream_rejects_unknown_account(self):
        response = await self.client.get("/api/events?account=missing")

        self.assertEqual(response.status, 404)
        payload = await response.json()
        self.assertEqual(payload["error"]["code"], "account_not_found")

    async def test_event_stream_unsubscribes_when_prepare_fails(self):
        broker = InboxEventBroker(enabled=True)
        store = MagicMock()
        store.resolve_id.return_value = "default"
        request = MagicMock()
        request.headers = {}
        request.query = {}
        request.app = {
            ICLOUD_ACCOUNT_STORE_KEY: store,
            INBOX_EVENT_BROKER_KEY: broker,
        }

        with patch.object(
            web.StreamResponse,
            "prepare",
            new=AsyncMock(side_effect=ConnectionResetError),
        ):
            response = await handle_events(request)

        self.assertIsInstance(response, web.StreamResponse)
        self.assertEqual(len(broker._subscribers), 0)

    async def test_push_service_starts_stops_and_reloads_saved_config(self):
        push_service = MagicMock()
        with patch(
            "hidemyemail_generator.web.InboxPushService",
            return_value=push_service,
        ):
            client = TestClient(TestServer(create_app(self.config)))
            await client.start_server()
            try:
                push_service.start.assert_called_once()
                response = await client.put(
                    "/api/inbox/config",
                    json={
                        "host": "imap.example.com",
                        "port": 993,
                        "username": "person@example.com",
                        "password": "app-password",
                        "folder": "INBOX",
                        "trashFolder": "Deleted Messages",
                        "useSsl": True,
                    },
                )
                self.assertEqual(response.status, 200)
                push_service.reconfigure.assert_called_once_with(
                    self.config.inbox_config_file,
                    self.config.db_file,
                    event_scope="default",
                )

                response = await client.post(
                    "/api/accounts",
                    json={"label": "工作账户", "region": "global"},
                )
                account = (await response.json())["data"]["account"]
                account_dir = self.data_dir / "accounts" / account["id"]
                self.assertEqual(push_service.reconfigure.call_count, 2)
                push_service.reconfigure.assert_called_with(
                    account_dir / "inbox_config.json",
                    account_dir / "hidemyemail.db",
                    event_scope=account["id"],
                )
            finally:
                await client.close()

        push_service.stop.assert_called_once()

    async def _read_sse_event(self, response):
        event_name = None
        data = None
        while data is None:
            line = await asyncio.wait_for(response.content.readline(), timeout=2)
            self.assertTrue(line)
            text = line.decode("utf-8").strip()
            if text.startswith("event:"):
                event_name = text.split(":", 1)[1].strip()
            elif text.startswith("data:"):
                data = json.loads(text.split(":", 1)[1].strip())
        self.assertEqual(data["type"], event_name)
        return data

    async def test_searches_messages_across_mail_metadata(self):
        active_config = self._save_inbox_config()
        conn = connect_db(str(self.config.db_file))
        try:
            conn.executemany(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, recipients,
                    hme_address, subject, code, body_preview, created_at
                )
                VALUES (?, 'INBOX', ?, '42', ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        active_config.account_key,
                        "1",
                        "billing@example.com",
                        "person@example.com",
                        "alias-one@icloud.com",
                        "Your checkout receipt",
                        "",
                        "Order completed",
                        "2026-07-25T00:00:00+00:00",
                    ),
                    (
                        active_config.account_key,
                        "2",
                        "security@example.com",
                        "security-user@example.com",
                        "alias-two@icloud.com",
                        "Login alert",
                        "824913",
                        "Security notice",
                        "2026-07-25T00:01:00+00:00",
                    ),
                    (
                        active_config.account_key,
                        "3",
                        "updates@example.com",
                        "percent_user@example.com",
                        "alias-three@icloud.com",
                        "Usage reached 100%",
                        "",
                        "Monthly usage summary",
                        "2026-07-25T00:02:00+00:00",
                    ),
                ],
            )
            message_id = conn.execute(
                "SELECT id FROM messages WHERE uid = '2'"
            ).fetchone()["id"]
            conn.execute(
                """
                INSERT INTO message_operations(
                    message_id, action, account_key, source_folder,
                    source_uid_validity, source_uid, destination_folder,
                    state, lease_until, updated_at
                )
                VALUES (?, 'trash', ?, 'INBOX', '42', '2',
                        'Old Trash', 'copy_unknown', 0, ?)
                """,
                (
                    message_id,
                    active_config.account_key,
                    "2026-07-25T00:03:00+00:00",
                ),
            )
            conn.commit()
        finally:
            conn.close()

        searches = {
            "checkout": "Your checkout receipt",
            "security-user@example.com": "Login alert",
            "alias-two@icloud.com": "Login alert",
            "824913": "Login alert",
            "completed": "Your checkout receipt",
            "%": "Usage reached 100%",
            "_user": "Usage reached 100%",
        }
        for query, expected_subject in searches.items():
            with self.subTest(query=query):
                response = await self.client.get("/api/messages", params={"q": query})
                payload = await response.json()

                self.assertEqual(response.status, 200)
                self.assertEqual(payload["data"]["total"], 1)
                self.assertEqual(
                    payload["data"]["items"][0]["subject"], expected_subject
                )
                if query == "alias-two@icloud.com":
                    item = payload["data"]["items"][0]
                    self.assertEqual(item["operation_action"], "trash")
                    self.assertEqual(item["operation_state"], "copy_unknown")
                    self.assertEqual(item["operation_destination_folder"], "Old Trash")
                    self.assertEqual(
                        item["operation_updated_at"],
                        "2026-07-25T00:03:00+00:00",
                    )

    async def test_returns_full_body_only_from_message_detail_endpoint(self):
        active_config = self._save_inbox_config()
        full_body = "First line\n\nSecond line\n<script>alert('blocked')</script>"
        full_html = (
            "<html><body><table><tr><td>First line</td></tr></table>"
            '<a href="https://example.com/finish">Finish</a>'
            '<script>alert("blocked")</script></body></html>'
        )
        conn = connect_db(str(self.config.db_file))
        try:
            cursor = conn.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, reply_to,
                    recipients, hme_address, subject, code, body_preview, body_text,
                    body_html,
                    received_at, created_at
                )
                VALUES (?, 'INBOX', 'detail-1', '42',
                        'sender@example.com', 'relay@icloud.com', 'person@example.com',
                        'alias@icloud.com', 'Complete message', '824913',
                        'First line Second line', ?, ?, ?, ?)
                """,
                (
                    active_config.account_key,
                    full_body,
                    full_html,
                    "2026-07-25T00:01:00+00:00",
                    "2026-07-25T00:01:00+00:00",
                ),
            )
            message_id = cursor.lastrowid
            legacy_cursor = conn.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, recipients,
                    hme_address, subject, code, body_preview, created_at
                )
                VALUES (?, 'INBOX', 'detail-2', '42',
                        'legacy@example.com', 'person@example.com',
                        'alias@icloud.com', 'Legacy message', '',
                        'Only the saved preview', ?)
                """,
                (
                    active_config.account_key,
                    "2026-07-25T00:02:00+00:00",
                ),
            )
            legacy_message_id = legacy_cursor.lastrowid
            conn.commit()
        finally:
            conn.close()

        response = await self.client.get("/api/messages", params={"limit": 10})
        listing = await response.json()
        listed_item = next(
            item for item in listing["data"]["items"] if item["id"] == message_id
        )
        self.assertNotIn("body", listed_item)
        self.assertNotIn("body_text", listed_item)
        self.assertNotIn("body_html", listed_item)

        response = await self.client.get("/api/messages", params={"q": "blocked"})
        search_result = await response.json()
        self.assertEqual(search_result["data"]["total"], 1)
        self.assertEqual(search_result["data"]["items"][0]["id"], message_id)

        response = await self.client.get(f"/api/messages/{message_id}")
        detail = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(detail["data"]["body"], full_body)
        self.assertEqual(detail["data"]["body_html"], full_html)
        self.assertTrue(detail["data"]["body_complete"])
        self.assertEqual(detail["data"]["recipients"], "person@example.com")
        self.assertEqual(detail["data"]["reply_recipient"], "sender@example.com")

        response = await self.client.get(f"/api/messages/{legacy_message_id}")
        legacy_detail = await response.json()
        self.assertEqual(legacy_detail["data"]["body"], "Only the saved preview")
        self.assertEqual(legacy_detail["data"]["body_html"], "")
        self.assertFalse(legacy_detail["data"]["body_complete"])

        response = await self.client.get("/api/messages/9223372036854775807")
        missing = await response.json()
        self.assertEqual(response.status, 404)
        self.assertEqual(missing["error"]["code"], "message_not_found")

    async def test_proxies_only_images_declared_by_the_current_message(self):
        active_config = self._save_inbox_config()
        allowed_url = "https://cdn.example.com/logo.png?campaign=mail&v=1"
        tracker_url = "https://tracker.example.com/open.gif?id=123"
        body_html = (
            '<img src="https://cdn.example.com/logo.png?campaign=mail&amp;v=1" '
            'width="112" height="33" alt="Logo">'
            '<img src="https://tracker.example.com/open.gif?id=123" '
            'width="1" height="1" alt="">'
        )
        conn = connect_db(str(self.config.db_file))
        try:
            cursor = conn.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, recipients,
                    hme_address, subject, body_preview, body_text, body_html,
                    received_at, created_at
                )
                VALUES (?, 'INBOX', 'image-detail-1', '42',
                        'sender@example.com', 'person@example.com',
                        'alias@icloud.com', 'Remote images', 'Preview', 'Body',
                        ?, ?, ?)
                """,
                (
                    active_config.account_key,
                    body_html,
                    "2026-07-25T00:01:00+00:00",
                    "2026-07-25T00:01:00+00:00",
                ),
            )
            message_id = int(cursor.lastrowid)
            conn.commit()
        finally:
            conn.close()

        fetcher = AsyncMock(return_value=(b"\x89PNG\r\n", "image/png"))
        with patch(
            "hidemyemail_generator.web._fetch_remote_message_image",
            new=fetcher,
        ):
            response = await self.client.get(
                f"/api/messages/{message_id}/image",
                params={"url": allowed_url},
            )
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "image/png")
            self.assertEqual(
                response.headers["Cross-Origin-Resource-Policy"],
                "cross-origin",
            )
            self.assertEqual(await response.read(), b"\x89PNG\r\n")
            fetcher.assert_awaited_once_with(allowed_url)

            for blocked_url, expected_status in (
                ("https://cdn.example.com/not-in-message.png", 403),
                (tracker_url, 403),
                ("http://cdn.example.com/logo.png", 400),
            ):
                with self.subTest(url=blocked_url):
                    response = await self.client.get(
                        f"/api/messages/{message_id}/image",
                        params={"url": blocked_url},
                    )
                    self.assertEqual(response.status, expected_status)
            self.assertEqual(fetcher.await_count, 1)

    async def test_remote_image_resolution_rejects_private_addresses(self):
        with self.assertRaises(ApiError) as context:
            await _resolve_public_image_host("127.0.0.1")
        self.assertEqual(context.exception.status, 403)
        self.assertEqual(context.exception.code, "remote_image_forbidden")

        private_record = (
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            ("10.0.0.5", 443),
        )
        with patch(
            "hidemyemail_generator.web.socket.getaddrinfo",
            return_value=[private_record],
        ):
            with self.assertRaises(ApiError):
                await _resolve_public_image_host("images.example.com")

        fake_ip_record = (
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            ("198.18.0.95", 443),
        )
        with patch(
            "hidemyemail_generator.web.socket.getaddrinfo",
            return_value=[fake_ip_record],
        ):
            addresses = await _resolve_public_image_host("images.example.com")
        self.assertEqual(str(addresses[0]), "198.18.0.95")

        with self.assertRaises(ApiError):
            await _resolve_public_image_host("198.18.0.95")

    async def test_remote_image_fetch_retries_only_transport_failures(self):
        transient_error = ApiError(
            502,
            "Remote image could not be loaded",
            "remote_image_unavailable",
        )
        transient_error.__cause__ = aiohttp.ClientConnectionError("temporary")
        fetch_once = AsyncMock(side_effect=[transient_error, (b"image", "image/png")])
        with patch(
            "hidemyemail_generator.web._fetch_remote_message_image_once",
            new=fetch_once,
        ):
            result = await _fetch_remote_message_image(
                "https://images.example.com/logo.png"
            )
        self.assertEqual(result, (b"image", "image/png"))
        self.assertEqual(fetch_once.await_count, 2)

        permanent_error = ApiError(
            415,
            "Remote resource is not a supported image",
            "remote_image_type_unsupported",
        )
        fetch_once = AsyncMock(side_effect=permanent_error)
        with patch(
            "hidemyemail_generator.web._fetch_remote_message_image_once",
            new=fetch_once,
        ):
            with self.assertRaises(ApiError):
                await _fetch_remote_message_image(
                    "https://images.example.com/not-an-image"
                )
        self.assertEqual(fetch_once.await_count, 1)

    async def test_missing_or_invalid_inbox_config_hides_cached_messages(self):
        conn = connect_db(str(self.config.db_file))
        try:
            cursor = conn.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, sender, subject, body_preview,
                    created_at
                )
                VALUES ('stale-account', 'INBOX', 'stale-1',
                        'sender@example.com', 'Cached message', 'Private body', ?)
                """,
                ("2026-07-25T00:01:00+00:00",),
            )
            message_id = int(cursor.lastrowid)
            conn.commit()
        finally:
            conn.close()

        for invalid_config in (None, "{not-json"):
            if invalid_config is not None:
                self.config.inbox_config_file.write_text(
                    invalid_config,
                    encoding="utf-8",
                )

            with self.subTest(invalid_config=invalid_config):
                response = await self.client.get("/api/messages")
                listing = await response.json()
                self.assertEqual(response.status, 200)
                self.assertEqual(listing["data"]["total"], 0)

                response = await self.client.get(f"/api/messages/{message_id}")
                detail = await response.json()
                self.assertEqual(response.status, 404)
                self.assertEqual(detail["error"]["code"], "message_not_found")

    async def test_previews_exact_hidden_address_for_tagged_recipient(self):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        route = HiddenMailSender(
            address="hidden@icloud.com",
            forward_to_address="person@icloud.com",
            recipient_address="upie070+fijvj@gmail.com",
            reply_to_address="tagged_route@icloud.com",
            active=True,
            reused_existing=False,
        )
        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(return_value={"validated": True}),
            ),
            patch(
                "hidemyemail_generator.web.resolve_hidden_icloud_sender",
                new=AsyncMock(return_value=route),
            ) as resolver,
        ):
            response = await self.client.post(
                "/api/icloud/mail/preview",
                json={
                    "to": "upie070+fijvj@gmail.com",
                    "region": "global",
                },
            )

        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["sender"], "hidden@icloud.com")
        self.assertEqual(
            payload["data"]["recipient"],
            "upie070+fijvj@gmail.com",
        )
        self.assertFalse(payload["data"]["reusedExistingAddress"])
        self.assertEqual(
            resolver.await_args.kwargs["recipient"],
            "upie070+fijvj@gmail.com",
        )

    async def test_hidden_send_requires_preview_confirmation(self):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        with patch(
            "hidemyemail_generator.web.fetch_account_info",
            new=AsyncMock(),
        ) as account_fetch:
            response = await self.client.post(
                "/api/icloud/mail/send",
                json={
                    "to": "recipient@example.com",
                    "subject": "Hello",
                    "body": "Hi",
                },
            )

        payload = await response.json()
        self.assertEqual(response.status, 409)
        self.assertEqual(
            payload["error"]["code"],
            "icloud_sender_confirmation_required",
        )
        account_fetch.assert_not_awaited()

    async def test_sends_with_hidden_address_from_saved_cookie(self):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        account_info = {
            "dsInfo": {"dsid": "123456"},
            "webservices": {
                "mail": {"url": "https://p50-mailws.icloud.com"},
                "premiummailsettings": {"url": "https://p118-maildomainws.icloud.com"},
            },
        }
        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(return_value=account_info),
            ),
            patch(
                "hidemyemail_generator.web.send_hidden_icloud_message",
                new=AsyncMock(
                    return_value=ICloudMailDelivery(
                        sender="hidden@icloud.com",
                        recipient="upie070+fijvj@gmail.com",
                        message_id="sent-guid",
                        reused_existing=False,
                        relay_address="recipient_route@icloud.com",
                        owner_address="person@icloud.com",
                    )
                ),
            ) as sender,
        ):
            response = await self.client.post(
                "/api/icloud/mail/send",
                json={
                    "to": "upie070+fijvj@gmail.com",
                    "cc": "",
                    "bcc": "",
                    "subject": "Status update",
                    "body": "Delivery complete.",
                    "htmlBody": "<p>Delivery <strong>complete</strong>.</p>",
                    "expectedSender": "hidden@icloud.com",
                },
            )

        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["sender"], "hidden@icloud.com")
        self.assertEqual(payload["data"]["transport"], "icloud")
        self.assertFalse(payload["data"]["reusedExistingAddress"])
        self.assertTrue(payload["data"]["addressRecorded"])
        self.assertNotIn("private", str(payload))
        self.assertEqual(
            sender.await_args.kwargs["recipient"],
            "upie070+fijvj@gmail.com",
        )
        self.assertEqual(
            sender.await_args.kwargs["expected_sender"], "hidden@icloud.com"
        )
        self.assertIsNone(sender.await_args.kwargs["reply"])
        conn = connect_db(str(self.config.db_file))
        try:
            address = get_address(conn, "hidden@icloud.com")
            self.assertIsNotNone(address)
            self.assertEqual(address["state"], "used")
            self.assertEqual(address["source"], "icloud")
            route = conn.execute(
                """
                SELECT hme_address, recipient
                FROM hme_outbound_routes
                WHERE owner_address = 'person@icloud.com'
                  AND relay_address = 'recipient_route@icloud.com'
                """
            ).fetchone()
            self.assertIsNotNone(route)
            self.assertEqual(route["hme_address"], "hidden@icloud.com")
            self.assertEqual(route["recipient"], "upie070+fijvj@gmail.com")
        finally:
            conn.close()

    async def test_hidden_address_reply_uses_server_stored_route_and_sender(self):
        active_config = self._save_inbox_config()
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        conn = connect_db(str(self.config.db_file))
        try:
            cursor = conn.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, reply_to,
                    recipients, hme_address, subject, message_id_header,
                    references_header, body_preview, body_text, created_at
                )
                VALUES (?, 'INBOX', '27', '42',
                        'original-sender@example.com', 'relay@icloud.com',
                        'hidden@icloud.com',
                        'hidden@icloud.com', 'Original subject',
                        '<current@example.com>', '<first@example.com>',
                        'Original body', 'Original body', ?)
                """,
                (
                    active_config.account_key,
                    "2026-07-25T00:01:00+00:00",
                ),
            )
            message_id = int(cursor.lastrowid)
            conn.commit()
        finally:
            conn.close()

        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(return_value={"validated": True}),
            ),
            patch(
                "hidemyemail_generator.web.send_hidden_icloud_message",
                new=AsyncMock(
                    return_value=ICloudMailDelivery(
                        sender="hidden@icloud.com",
                        recipient="original-sender@example.com",
                        message_id="sent-guid",
                        reused_existing=True,
                    )
                ),
            ) as sender,
        ):
            response = await self.client.post(
                "/api/icloud/mail/send",
                json={
                    "to": "spoofed@example.com",
                    "replyMessageId": message_id,
                    "subject": "Re: Edited subject",
                    "body": "Reply body",
                    "expectedSender": "hidden@icloud.com",
                },
            )

        self.assertEqual(response.status, 200)
        call = sender.await_args.kwargs
        self.assertEqual(call["recipient"], "original-sender@example.com")
        self.assertEqual(call["reply"].expected_sender, "hidden@icloud.com")
        self.assertEqual(call["reply"].message_guid, "message:INBOX/27")
        self.assertEqual(call["reply"].message_id, "<current@example.com>")
        self.assertEqual(
            call["reply"].references,
            ("<first@example.com>", "<current@example.com>"),
        )

    async def test_hidden_address_reply_resolves_apple_relay_to_original_recipient(
        self,
    ):
        active_config = self._save_inbox_config()
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        relay_address = "marketing_at_example_com_route@icloud.com"
        conn = connect_db(str(self.config.db_file))
        try:
            upsert_hme_outbound_route(
                conn,
                "person@example.com",
                relay_address,
                "hidden@icloud.com",
                "marketing@example.com",
            )
            cursor = conn.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, reply_to,
                    recipients, hme_address, subject, message_id_header,
                    body_preview, body_text, created_at
                )
                VALUES (?, 'INBOX', 'relay-reply', '42', ?, '', '',
                        'hidden@icloud.com', 'Re: Original subject',
                        '<relay-reply@example.com>', 'Original body',
                        'Original body', ?)
                """,
                (
                    active_config.account_key,
                    relay_address,
                    "2026-07-27T08:26:21+00:00",
                ),
            )
            message_id = int(cursor.lastrowid)
            conn.commit()
        finally:
            conn.close()

        detail_response = await self.client.get(f"/api/messages/{message_id}")
        detail = await detail_response.json()
        self.assertEqual(detail_response.status, 200)
        self.assertEqual(detail["data"]["reply_recipient"], "marketing@example.com")

        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(return_value={"validated": True}),
            ),
            patch(
                "hidemyemail_generator.web.send_hidden_icloud_message",
                new=AsyncMock(
                    return_value=ICloudMailDelivery(
                        sender="hidden@icloud.com",
                        recipient="marketing@example.com",
                        message_id="sent-guid",
                        reused_existing=True,
                    )
                ),
            ) as sender,
        ):
            response = await self.client.post(
                "/api/icloud/mail/send",
                json={
                    "to": relay_address,
                    "replyMessageId": message_id,
                    "subject": "Re: Original subject",
                    "body": "Reply body",
                    "expectedSender": "hidden@icloud.com",
                },
            )

        self.assertEqual(response.status, 200)
        self.assertEqual(
            sender.await_args.kwargs["recipient"],
            "marketing@example.com",
        )
        self.assertEqual(
            sender.await_args.kwargs["reply"].expected_sender,
            "hidden@icloud.com",
        )

    async def test_hidden_address_reply_rejects_cached_message_from_other_account(self):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "sentFolder": "Sent Messages",
                "trashFolder": "Trash",
                "useSsl": True,
            },
        )
        other_config = InboxConfig(
            host="imap.example.com",
            port=993,
            username="other@example.com",
            password="other-password",
            sent_folder="Sent Messages",
            trash_folder="Trash",
        )
        conn = connect_db(str(self.config.db_file))
        try:
            cursor = conn.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, recipients,
                    hme_address, subject, body_preview, created_at
                )
                VALUES (?, 'INBOX', '91', '42', 'sender@example.com',
                        'hidden@icloud.com', 'hidden@icloud.com',
                        'Other account message', 'Body', ?)
                """,
                (
                    other_config.account_key,
                    "2026-07-25T00:01:00+00:00",
                ),
            )
            message_id = int(cursor.lastrowid)
            conn.commit()
        finally:
            conn.close()

        with patch(
            "hidemyemail_generator.web.fetch_account_info",
            new=AsyncMock(),
        ) as account_fetch:
            response = await self.client.post(
                "/api/icloud/mail/send",
                json={
                    "replyMessageId": message_id,
                    "subject": "Re: Other account message",
                    "body": "Reply body",
                },
            )
        payload = await response.json()

        self.assertEqual(response.status, 404)
        self.assertEqual(payload["error"]["code"], "message_not_found")
        account_fetch.assert_not_awaited()

    async def test_hidden_send_success_survives_local_address_write_failure(self):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(return_value={"validated": True}),
            ),
            patch(
                "hidemyemail_generator.web.send_hidden_icloud_message",
                new=AsyncMock(
                    return_value=ICloudMailDelivery(
                        sender="hidden@icloud.com",
                        recipient="recipient@example.com",
                        message_id="sent-guid",
                        reused_existing=False,
                    )
                ),
            ),
            patch(
                "hidemyemail_generator.web._record_outbound_hidden_address",
                side_effect=OSError("disk unavailable"),
            ),
        ):
            response = await self.client.post(
                "/api/icloud/mail/send",
                json={
                    "to": "recipient@example.com",
                    "subject": "Status update",
                    "body": "Delivery complete.",
                    "expectedSender": "hidden@icloud.com",
                },
            )

        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["messageId"], "sent-guid")
        self.assertFalse(payload["data"]["addressRecorded"])

    async def test_hidden_address_send_requires_cookie_and_one_recipient(self):
        response = await self.client.post(
            "/api/icloud/mail/send",
            json={"to": "recipient@example.com", "subject": "Hello", "body": "Hi"},
        )
        payload = await response.json()
        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "cookie_missing")

        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test",
            encoding="utf-8",
        )
        response = await self.client.post(
            "/api/icloud/mail/send",
            json={
                "to": "first@example.com, second@example.com",
                "subject": "Hello",
                "body": "Hi",
            },
        )
        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "hme_single_recipient")

    async def test_hidden_address_send_accepts_attachments_and_rejects_inline_images(
        self,
    ):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test",
            encoding="utf-8",
        )
        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(return_value={"validated": True}),
            ),
            patch(
                "hidemyemail_generator.web.send_hidden_icloud_message",
                new=AsyncMock(
                    return_value=ICloudMailDelivery(
                        sender="hidden@icloud.com",
                        recipient="recipient@example.com",
                        message_id="sent-guid",
                        reused_existing=True,
                    )
                ),
            ) as sender,
        ):
            response = await self.client.post(
                "/api/icloud/mail/send",
                json={
                    "to": "recipient@example.com",
                    "subject": "Hello",
                    "body": "Hi",
                    "expectedSender": "hidden@icloud.com",
                    "attachments": [
                        {
                            "name": "notes.txt",
                            "type": "text/plain",
                            "data": "dGVzdA==",
                        }
                    ],
                },
            )
        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(
            sender.await_args.kwargs["attachments"],
            [
                ICloudMailAttachment(
                    filename="notes.txt",
                    content_type="text/plain",
                    data=b"test",
                )
            ],
        )

        response = await self.client.post(
            "/api/icloud/mail/send",
            json={
                "to": "recipient@example.com",
                "subject": "Hello",
                "body": "Hi",
                "htmlBody": '<p>Hi</p><img src="cid:image@example.com">',
            },
        )
        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "hme_attachments_unsupported")

    async def test_hidden_address_send_rejects_invalid_attachment_before_icloud(self):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test",
            encoding="utf-8",
        )
        with patch(
            "hidemyemail_generator.web.fetch_account_info",
            new=AsyncMock(),
        ) as account_fetch:
            response = await self.client.post(
                "/api/icloud/mail/send",
                json={
                    "to": "recipient@example.com",
                    "subject": "Hello",
                    "body": "Hi",
                    "expectedSender": "hidden@icloud.com",
                    "attachments": [
                        {
                            "name": "notes.txt",
                            "type": "text/plain",
                            "data": "not-base64!",
                        }
                    ],
                },
            )

        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_attachment")
        account_fetch.assert_not_awaited()

    async def test_inbox_config_response_masks_password_and_account(self):
        response = await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "sentFolder": "Sent Messages",
                "junkFolder": "Junk",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )
        saved = await response.json()

        self.assertEqual(response.status, 200)
        self.assertTrue(saved["ok"])
        self.assertNotIn("password", saved["data"])
        self.assertNotEqual(saved["data"]["account"], "person@example.com")

        response = await self.client.get("/api/inbox/config")
        loaded = await response.json()
        self.assertNotIn("password", loaded["data"])
        self.assertEqual(loaded["data"]["host"], "imap.example.com")
        self.assertEqual(loaded["data"]["sentFolder"], "Sent Messages")
        self.assertEqual(loaded["data"]["junkFolder"], "Junk")
        self.assertEqual(loaded["data"]["trashFolder"], "Deleted Messages")

    async def test_filters_sent_messages_and_returns_recipients(self):
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "sentFolder": "Sent Messages",
                "junkFolder": "Junk",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )
        active_config = load_config(str(self.config.inbox_config_file))
        other_config = InboxConfig(
            host=active_config.host,
            port=active_config.port,
            username="other@example.com",
            password="other-password",
            folder=active_config.folder,
            sent_folder=active_config.sent_folder,
            junk_folder=active_config.junk_folder,
            trash_folder=active_config.trash_folder,
            use_ssl=active_config.use_ssl,
        )
        conn = connect_db(str(self.config.db_file))
        try:
            conn.executemany(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, recipients,
                    subject, created_at
                )
                VALUES (?, ?, ?, '42', ?, ?, ?, ?)
                """,
                [
                    (
                        active_config.account_key,
                        "INBOX",
                        "1",
                        "sender@example.com",
                        "person@example.com",
                        "Incoming",
                        "2026-07-25T00:00:00+00:00",
                    ),
                    (
                        active_config.account_key_for(active_config.sent_folder),
                        "Sent Messages",
                        "2",
                        "alias@icloud.com",
                        "recipient@example.com",
                        "Outgoing",
                        "2026-07-25T00:01:00+00:00",
                    ),
                    (
                        other_config.account_key_for(other_config.sent_folder),
                        "Sent Messages",
                        "3",
                        "other-alias@icloud.com",
                        "other-recipient@example.com",
                        "Other account outgoing",
                        "2026-07-25T00:02:00+00:00",
                    ),
                    (
                        active_config.account_key_for(active_config.junk_folder),
                        "Junk",
                        "4",
                        "spam@example.com",
                        "person@example.com",
                        "Active account junk",
                        "2026-07-25T00:03:00+00:00",
                    ),
                    (
                        other_config.account_key_for(other_config.junk_folder),
                        "Junk",
                        "5",
                        "other-spam@example.com",
                        "other@example.com",
                        "Other account junk",
                        "2026-07-25T00:04:00+00:00",
                    ),
                ],
            )
            current_sent_id = conn.execute(
                "SELECT id FROM messages WHERE uid = '2'"
            ).fetchone()["id"]
            other_sent_id = conn.execute(
                "SELECT id FROM messages WHERE uid = '3'"
            ).fetchone()["id"]
            current_junk_id = conn.execute(
                "SELECT id FROM messages WHERE uid = '4'"
            ).fetchone()["id"]
            other_junk_id = conn.execute(
                "SELECT id FROM messages WHERE uid = '5'"
            ).fetchone()["id"]
            conn.commit()
        finally:
            conn.close()

        response = await self.client.get("/api/messages", params={"box": "sent"})
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["box"], "sent")
        self.assertEqual(payload["data"]["folder"], "Sent Messages")
        self.assertEqual(payload["data"]["total"], 1)
        self.assertEqual(payload["data"]["items"][0]["subject"], "Outgoing")
        self.assertEqual(
            payload["data"]["items"][0]["recipients"],
            "recipient@example.com",
        )

        response = await self.client.get("/api/messages", params={"box": "junk"})
        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["box"], "junk")
        self.assertEqual(payload["data"]["folder"], "Junk")
        self.assertEqual(payload["data"]["total"], 1)
        self.assertEqual(payload["data"]["items"][0]["subject"], "Active account junk")

        response = await self.client.get("/api/messages", params={"box": "all"})
        all_messages = await response.json()
        self.assertEqual(all_messages["data"]["total"], 3)

        response = await self.client.get(f"/api/messages/{current_sent_id}")
        self.assertEqual(response.status, 200)
        response = await self.client.get(f"/api/messages/{other_sent_id}")
        payload = await response.json()
        self.assertEqual(response.status, 404)
        self.assertEqual(payload["error"]["code"], "message_not_found")
        response = await self.client.get(f"/api/messages/{current_junk_id}")
        self.assertEqual(response.status, 200)
        response = await self.client.get(f"/api/messages/{other_junk_id}")
        payload = await response.json()
        self.assertEqual(response.status, 404)
        self.assertEqual(payload["error"]["code"], "message_not_found")

    async def test_icloud_sync_backfills_sent_hidden_identity(self):
        active_config = self._save_inbox_config()
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )
        conn = connect_db(str(self.config.db_file))
        try:
            conn.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, sender, recipients, subject,
                    received_at, created_at
                )
                VALUES (?, ?, '44', 'person@example.com',
                        'recipient_at_example_com_route@icloud.com',
                        'Sent privately', ?, ?)
                """,
                (
                    active_config.account_key_for(active_config.sent_folder),
                    active_config.sent_folder,
                    "2026-07-25T17:12:38+00:00",
                    "2026-07-25T17:12:40+00:00",
                ),
            )
            conn.commit()
        finally:
            conn.close()
        FakeHideMyEmail.listed_rows = [
            {
                "hme": "hidden-alias@icloud.com",
                "isActive": True,
                "origin": "MAIL",
                "recipientMailId": "recipient@example.com",
                "createTimestamp": 1_784_999_558_052,
            }
        ]

        with (
            patch("hidemyemail_generator.web.HideMyEmail", FakeHideMyEmail),
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(return_value={"validated": True}),
            ),
            patch(
                "hidemyemail_generator.web.resolve_hidden_icloud_senders",
                new=AsyncMock(
                    return_value=[
                        HiddenMailSender(
                            address="hidden-alias@icloud.com",
                            forward_to_address="person@example.com",
                            recipient_address="recipient@example.com",
                            reply_to_address=(
                                "recipient_at_example_com_route@icloud.com"
                            ),
                            active=True,
                            reused_existing=True,
                        )
                    ]
                ),
            ) as route_resolver,
        ):
            response = await self.client.post("/api/icloud/sync", json={})
        synced = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(synced["data"]["sentRoutesMatched"], 1)
        route_resolver.assert_awaited_once()

        response = await self.client.get("/api/messages", params={"box": "sent"})
        messages = await response.json()
        self.assertEqual(messages["data"]["items"][0]["sender"], "person@example.com")
        self.assertEqual(
            messages["data"]["items"][0]["hme_address"],
            "hidden-alias@icloud.com",
        )
        self.assertEqual(
            messages["data"]["items"][0]["recipients"],
            "recipient@example.com",
        )

    async def test_manual_sync_updates_all_configured_mailboxes(self):
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "sentFolder": "Sent Messages",
                "junkFolder": "Junk",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )

        def fake_sync(config, _db_file, _limit):
            return [{"folder": config.folder}]

        with patch(
            "hidemyemail_generator.web.sync_inbox",
            side_effect=fake_sync,
        ) as synchronizer:
            response = await self.client.post("/api/inbox/sync", json={"limit": 100})
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["inserted"], 3)
        self.assertEqual(payload["data"]["inboxInserted"], 1)
        self.assertEqual(payload["data"]["sentInserted"], 1)
        self.assertEqual(payload["data"]["junkInserted"], 1)
        self.assertIsNone(payload["data"]["sentError"])
        self.assertIsNone(payload["data"]["junkError"])
        self.assertEqual(
            [call.args[0].folder for call in synchronizer.call_args_list],
            ["INBOX", "Sent Messages", "Junk"],
        )

    async def test_manual_sync_skips_disabled_sent_mailbox(self):
        response = await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "sentFolder": "",
                "junkFolder": "",
                "trashFolder": "Trash",
                "useSsl": True,
            },
        )
        saved = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(saved["data"]["sentFolder"], "")
        self.assertEqual(saved["data"]["junkFolder"], "")

        with patch(
            "hidemyemail_generator.web.sync_inbox",
            return_value=[{"folder": "INBOX"}],
        ) as synchronizer:
            response = await self.client.post("/api/inbox/sync", json={"limit": 100})
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["inboxInserted"], 1)
        self.assertEqual(payload["data"]["sentInserted"], 0)
        self.assertEqual(payload["data"]["junkInserted"], 0)
        synchronizer.assert_called_once()

        response = await self.client.get("/api/messages", params={"box": "sent"})
        payload = await response.json()
        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "sent_mailbox_disabled")

        response = await self.client.get("/api/messages", params={"box": "junk"})
        payload = await response.json()
        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "junk_mailbox_disabled")

    async def test_manual_sync_reports_sent_failure_without_losing_inbox_result(self):
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "sentFolder": "Sent Messages",
                "junkFolder": "Junk",
                "trashFolder": "Trash",
                "useSsl": True,
            },
        )

        def fake_sync(config, _db_file, _limit):
            if config.folder == "Sent Messages":
                raise RuntimeError("sent-private-app-password unavailable")
            return [{"folder": config.folder}]

        with patch(
            "hidemyemail_generator.web.sync_inbox",
            side_effect=fake_sync,
        ):
            response = await self.client.post("/api/inbox/sync", json={"limit": 100})
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["inboxInserted"], 1)
        self.assertEqual(payload["data"]["sentInserted"], 0)
        self.assertEqual(payload["data"]["junkInserted"], 1)
        self.assertIn("unavailable", payload["data"]["sentError"])
        self.assertIsNone(payload["data"]["junkError"])

    async def test_rejects_same_inbox_and_sent_folder(self):
        response = await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "sentFolder": "inbox",
                "trashFolder": "Trash",
                "useSsl": True,
            },
        )
        payload = await response.json()

        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_field")

    async def test_rejects_junk_folder_matching_another_mailbox_role(self):
        response = await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "sentFolder": "Sent Messages",
                "junkFolder": "trash",
                "trashFolder": "Trash",
                "useSsl": True,
            },
        )
        payload = await response.json()

        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_field")

    async def test_moves_message_to_trash_through_api(self):
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )
        with patch(
            "hidemyemail_generator.web.delete_message",
            return_value=MessageDeletion(
                message_id=7,
                action="trash",
                folder="INBOX",
                uid="22",
            ),
        ) as deleter:
            response = await self.client.delete(
                "/api/messages", json={"id": 7, "action": "trash"}
            )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["id"], 7)
        self.assertEqual(payload["data"]["action"], "trash")
        deleter.assert_called_once()

    async def test_reports_stale_message_reference_as_conflict(self):
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )
        with patch(
            "hidemyemail_generator.web.delete_message",
            side_effect=StaleMessageReferenceError("Re-sync the inbox first"),
        ):
            response = await self.client.delete(
                "/api/messages", json={"id": 7, "action": "permanent"}
            )
        payload = await response.json()

        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "message_reference_stale")

    async def test_resolves_unknown_trash_copy_then_finishes_delete(self):
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )
        with (
            patch("hidemyemail_generator.web.resolve_message_operation") as resolver,
            patch(
                "hidemyemail_generator.web.delete_message",
                return_value=MessageDeletion(
                    message_id=7,
                    action="trash",
                    folder="INBOX",
                    uid="22",
                ),
            ) as deleter,
        ):
            response = await self.client.post(
                "/api/messages/resolve",
                json={
                    "id": 7,
                    "resolution": "copied",
                    "destinationFolder": "Old Trash",
                    "operationUpdatedAt": "2026-07-25T00:00:00+00:00",
                },
            )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"], {"id": 7, "action": "trash"})
        resolver.assert_called_once_with(
            ANY,
            7,
            resolution="copied",
            destination_folder="Old Trash",
            operation_updated_at="2026-07-25T00:00:00+00:00",
            db_file=str(self.config.db_file),
            allowed_account_keys=ANY,
        )
        deleter.assert_called_once()

    async def test_delete_and_resolution_reject_unconfigured_mailbox_scope(self):
        active_config = self._save_inbox_config()
        conn = connect_db(str(self.config.db_file))
        try:
            cursor = conn.execute(
                """
                INSERT INTO messages(
                    account_key, folder, uid, uid_validity, sender, subject,
                    created_at
                )
                VALUES (?, 'Archive', '91', '42', 'sender@example.com',
                        'Archived message', '2026-07-25T00:00:00+00:00')
                """,
                (active_config.account_key_for("Archive"),),
            )
            message_id = cursor.lastrowid
            conn.commit()
        finally:
            conn.close()

        with patch("hidemyemail_generator.inbox.imaplib.IMAP4_SSL") as connector:
            response = await self.client.delete(
                "/api/messages",
                json={"id": message_id, "action": "permanent"},
            )
        payload = await response.json()
        self.assertEqual(response.status, 404)
        self.assertEqual(payload["error"]["code"], "message_not_found")
        connector.assert_not_called()

        response = await self.client.post(
            "/api/messages/resolve",
            json={
                "id": message_id,
                "resolution": "copied",
                "destinationFolder": "Deleted Messages",
                "operationUpdatedAt": "2026-07-25T00:00:00+00:00",
            },
        )
        payload = await response.json()
        self.assertEqual(response.status, 404)
        self.assertEqual(payload["error"]["code"], "message_not_found")

    async def test_reports_unknown_copy_result_without_retrying_through_api(self):
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )
        with patch(
            "hidemyemail_generator.web.delete_message",
            side_effect=MessageOperationUnknownError("COPYUID was not returned"),
        ):
            response = await self.client.delete(
                "/api/messages", json={"id": 7, "action": "trash"}
            )
        payload = await response.json()

        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "message_operation_unknown")

    async def test_reports_concurrent_message_operation_as_conflict(self):
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )
        with patch(
            "hidemyemail_generator.web.delete_message",
            side_effect=MessageOperationInProgressError("Already running"),
        ):
            response = await self.client.delete(
                "/api/messages", json={"id": 7, "action": "permanent"}
            )
        payload = await response.json()

        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "message_operation_in_progress")

    async def test_reports_different_message_operation_as_distinct_conflict(self):
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "app-password",
                "folder": "INBOX",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )
        with patch(
            "hidemyemail_generator.web.delete_message",
            side_effect=MessageOperationConflictError("Different operation"),
        ):
            response = await self.client.delete(
                "/api/messages", json={"id": 7, "action": "trash"}
            )
        payload = await response.json()

        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "message_operation_conflict")

    async def test_rejects_invalid_saved_inbox_config_without_echoing_secret(self):
        secret = "do-not-echo-this-password"
        self.config.inbox_config_file.write_text(
            '{"host":"imap.example.com","password":"' + secret,
            encoding="utf-8",
        )

        response = await self.client.delete(
            "/api/messages", json={"id": 7, "action": "permanent"}
        )
        payload = await response.json()

        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "inbox_invalid")
        self.assertNotIn(secret, str(payload))

    async def test_overwrites_corrupt_inbox_config_with_complete_values(self):
        self.config.inbox_config_file.write_text("{broken", encoding="utf-8")

        response = await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": "replacement-password",
                "folder": "INBOX",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )
        loaded = load_config(str(self.config.inbox_config_file))

        self.assertEqual(response.status, 200)
        self.assertEqual(loaded.username, "person@example.com")
        self.assertEqual(loaded.password, "replacement-password")

    async def test_masks_password_from_inbox_sync_failure(self):
        secret = "sync-secret-password"
        await self.client.put(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "person@example.com",
                "password": secret,
                "folder": "INBOX",
                "trashFolder": "Deleted Messages",
                "useSsl": True,
            },
        )
        with patch(
            "hidemyemail_generator.web.sync_inbox",
            side_effect=RuntimeError(f"login failed with {secret}"),
        ):
            response = await self.client.post("/api/inbox/sync", json={"limit": 100})
        payload = await response.json()

        self.assertEqual(response.status, 502)
        self.assertEqual(payload["error"]["code"], "inbox_sync_failed")
        self.assertNotIn(secret, str(payload))

    async def test_overwrites_corrupt_smtp_config_with_complete_values(self):
        self.config.smtp_config_file.write_text("{broken", encoding="utf-8")

        response = await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "replacement-password",
                "security": "starttls",
            },
        )
        loaded = load_smtp_config(self.config.smtp_config_file)

        self.assertEqual(response.status, 200)
        self.assertEqual(loaded.username, "person@icloud.com")
        self.assertEqual(loaded.password, "replacement-password")

    async def test_smtp_config_response_masks_password_and_account(self):
        response = await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "app-password",
                "security": "starttls",
            },
        )
        saved = await response.json()

        self.assertEqual(response.status, 200)
        self.assertTrue(saved["ok"])
        self.assertNotIn("password", saved["data"])
        self.assertNotEqual(saved["data"]["account"], "person@icloud.com")
        self.assertEqual(saved["data"]["security"], "starttls")

        response = await self.client.get("/api/smtp/config")
        loaded = await response.json()
        self.assertNotIn("password", loaded["data"])
        self.assertEqual(loaded["data"]["host"], "smtp.mail.me.com")

        response = await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 465,
                "username": "",
                "password": "",
                "security": "ssl",
            },
        )
        self.assertEqual(response.status, 200)
        persisted = load_smtp_config(self.config.smtp_config_file)
        self.assertEqual(persisted.username, "person@icloud.com")
        self.assertEqual(persisted.password, "app-password")
        self.assertEqual(persisted.security, "ssl")

    async def test_checks_and_sends_with_saved_smtp_config(self):
        await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "app-password",
                "security": "starttls",
            },
        )

        with patch("hidemyemail_generator.web.check_smtp_connection") as checker:
            response = await self.client.post("/api/smtp/check", json={})
        self.assertEqual(response.status, 200)
        checker.assert_called_once()

        with patch(
            "hidemyemail_generator.web.send_smtp_message",
            return_value=SmtpDelivery(
                message_id="<message-id@example.com>",
                accepted=2,
                rejected=1,
                rejected_addresses=("hidden@example.com",),
            ),
        ) as sender:
            response = await self.client.post(
                "/api/smtp/send",
                json={
                    "to": "recipient@example.com",
                    "cc": "copy@example.com",
                    "bcc": "hidden@example.com",
                    "subject": "Status update",
                    "body": "Delivery complete.",
                    "htmlBody": (
                        "<p>Delivery <strong>complete</strong>.</p>"
                        '<img src="cid:image-1@ic-veilmail.local" alt="diagram.png">'
                    ),
                    "attachments": [
                        {
                            "name": "notes.txt",
                            "type": "text/plain",
                            "data": base64.b64encode(b"Release notes").decode("ascii"),
                        }
                    ],
                    "inlineImages": [
                        {
                            "name": "diagram.png",
                            "type": "image/png",
                            "contentId": "image-1@ic-veilmail.local",
                            "data": base64.b64encode(b"Inline image").decode("ascii"),
                        }
                    ],
                },
            )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["accepted"], 2)
        self.assertEqual(payload["data"]["rejected"], 1)
        self.assertEqual(payload["data"]["rejectedAddresses"], ["hidden@example.com"])
        self.assertEqual(payload["data"]["messageId"], "<message-id@example.com>")
        sender.assert_called_once()
        self.assertEqual(
            sender.call_args.kwargs["html_body"],
            (
                "<p>Delivery <strong>complete</strong>.</p>"
                '<img src="cid:image-1@ic-veilmail.local" alt="diagram.png">'
            ),
        )
        self.assertEqual(
            sender.call_args.kwargs["attachments"],
            [
                SmtpAttachment(
                    filename="notes.txt",
                    content_type="text/plain",
                    data=b"Release notes",
                )
            ],
        )
        self.assertEqual(
            sender.call_args.kwargs["inline_images"],
            [
                SmtpInlineImage(
                    filename="diagram.png",
                    content_type="image/png",
                    data=b"Inline image",
                    content_id="image-1@ic-veilmail.local",
                )
            ],
        )

    async def test_rejects_invalid_smtp_attachment_before_delivery(self):
        await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "app-password",
                "security": "starttls",
            },
        )

        with patch("hidemyemail_generator.web.send_smtp_message") as sender:
            response = await self.client.post(
                "/api/smtp/send",
                json={
                    "to": "recipient@example.com",
                    "subject": "Status update",
                    "body": "Delivery complete.",
                    "attachments": [
                        {
                            "name": "notes.txt",
                            "type": "text/plain",
                            "data": "not-base64!",
                        }
                    ],
                },
            )

        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_attachment")
        sender.assert_not_called()

    async def test_rejects_invalid_or_unmatched_inline_images_before_delivery(self):
        await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "app-password",
                "security": "starttls",
            },
        )
        image = {
            "name": "diagram.png",
            "type": "image/png",
            "contentId": "image-1@ic-veilmail.local",
            "data": base64.b64encode(b"Inline image").decode("ascii"),
        }

        with patch("hidemyemail_generator.web.send_smtp_message") as sender:
            response = await self.client.post(
                "/api/smtp/send",
                json={
                    "to": "recipient@example.com",
                    "subject": "Status update",
                    "body": "Delivery complete.",
                    "htmlBody": '<p>Delivery complete.</p><img src="cid:other@id.local">',
                    "inlineImages": [image],
                },
            )
        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_inline_reference")
        sender.assert_not_called()

        image["type"] = "image/svg+xml"
        response = await self.client.post(
            "/api/smtp/send",
            json={
                "to": "recipient@example.com",
                "subject": "Status update",
                "body": "Delivery complete.",
                "htmlBody": (
                    '<p>Delivery complete.</p><img src="cid:image-1@ic-veilmail.local">'
                ),
                "inlineImages": [image],
            },
        )
        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_inline_image")

    async def test_rejects_smtp_attachment_limits_before_delivery(self):
        await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "app-password",
                "security": "starttls",
            },
        )
        attachment = {
            "name": "notes.txt",
            "type": "text/plain",
            "data": base64.b64encode(b"1234").decode("ascii"),
        }
        inline_image = {
            "name": "diagram.png",
            "type": "image/png",
            "contentId": "image-1@ic-veilmail.local",
            "data": base64.b64encode(b"5678").decode("ascii"),
        }

        with patch("hidemyemail_generator.web.MAX_SMTP_ATTACHMENT_COUNT", 1):
            response = await self.client.post(
                "/api/smtp/send",
                json={
                    "to": "recipient@example.com",
                    "subject": "Status update",
                    "body": "Delivery complete.",
                    "htmlBody": '<img src="cid:image-1@ic-veilmail.local">',
                    "attachments": [attachment],
                    "inlineImages": [inline_image],
                },
            )
        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "too_many_attachments")

        with patch("hidemyemail_generator.web.MAX_SMTP_ATTACHMENT_BYTES", 3):
            response = await self.client.post(
                "/api/smtp/send",
                json={
                    "to": "recipient@example.com",
                    "subject": "Status update",
                    "body": "Delivery complete.",
                    "attachments": [attachment],
                },
            )
        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "attachment_too_large")

        with patch("hidemyemail_generator.web.MAX_SMTP_TOTAL_ATTACHMENT_BYTES", 7):
            response = await self.client.post(
                "/api/smtp/send",
                json={
                    "to": "recipient@example.com",
                    "subject": "Status update",
                    "body": "Delivery complete.",
                    "htmlBody": '<img src="cid:image-1@ic-veilmail.local">',
                    "attachments": [attachment],
                    "inlineImages": [inline_image],
                },
            )
        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "attachments_too_large")

    async def test_checks_visible_smtp_values_without_saving_them(self):
        await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "old-app-password",
                "security": "starttls",
            },
        )

        with patch("hidemyemail_generator.web.check_smtp_connection") as checker:
            response = await self.client.post(
                "/api/smtp/check",
                json={
                    "host": "smtp.example.com",
                    "port": 465,
                    "username": "other@example.com",
                    "password": "new-app-password",
                    "security": "ssl",
                },
            )

        self.assertEqual(response.status, 200)
        checked = checker.call_args.args[0]
        self.assertEqual(checked.host, "smtp.example.com")
        self.assertEqual(checked.username, "other@example.com")
        self.assertEqual(checked.security, "ssl")
        persisted = load_smtp_config(self.config.smtp_config_file)
        self.assertEqual(persisted.host, "smtp.mail.me.com")
        self.assertEqual(persisted.password, "old-app-password")

    async def test_requires_new_password_when_smtp_identity_changes(self):
        await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "apple-app-password",
                "security": "starttls",
            },
        )

        response = await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.example.com",
                "port": 587,
                "username": "",
                "password": "",
                "security": "starttls",
            },
        )
        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "missing_field")

        response = await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "other@icloud.com",
                "password": "",
                "security": "starttls",
            },
        )
        self.assertEqual(response.status, 400)

        persisted = load_smtp_config(self.config.smtp_config_file)
        self.assertEqual(persisted.host, "smtp.mail.me.com")
        self.assertEqual(persisted.username, "person@icloud.com")
        self.assertEqual(persisted.password, "apple-app-password")

    async def test_rejects_smtp_send_without_config(self):
        response = await self.client.post(
            "/api/smtp/send",
            json={"to": "recipient@example.com", "subject": "Hello", "body": "Hi"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "smtp_not_configured")

    async def test_rejects_smtp_header_injection(self):
        await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "app-password",
                "security": "starttls",
            },
        )

        response = await self.client.post(
            "/api/smtp/send",
            json={
                "to": "recipient@example.com",
                "subject": "Hello\r\nBcc: injected@example.com",
                "body": "Hi",
            },
        )
        payload = await response.json()

        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_header")

    async def test_rejects_invalid_smtp_recipient(self):
        await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "app-password",
                "security": "starttls",
            },
        )

        with patch("hidemyemail_generator.web.send_smtp_message") as sender:
            response = await self.client.post(
                "/api/smtp/send",
                json={"to": "not-an-email", "subject": "Hello", "body": "Hi"},
            )
        payload = await response.json()

        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_recipient")
        sender.assert_not_called()

    async def test_redacts_smtp_password_from_delivery_errors(self):
        await self.client.put(
            "/api/smtp/config",
            json={
                "host": "smtp.mail.me.com",
                "port": 587,
                "username": "person@icloud.com",
                "password": "private-app-password",
                "security": "starttls",
            },
        )

        with patch(
            "hidemyemail_generator.web.send_smtp_message",
            side_effect=RuntimeError("login failed: private-app-password"),
        ):
            response = await self.client.post(
                "/api/smtp/send",
                json={"to": "recipient@example.com", "subject": "Hello", "body": "Hi"},
            )
        payload = await response.json()

        self.assertEqual(response.status, 502)
        self.assertNotIn("private-app-password", str(payload))
        self.assertIn("***", payload["error"]["message"])

    async def test_marks_and_lists_address_state(self):
        conn = connect_db(str(self.config.db_file))
        try:
            upsert_address(conn, "alias@icloud.com", label="signup")
        finally:
            conn.close()

        response = await self.client.patch(
            "/api/addresses/state",
            json={"email": "alias@icloud.com", "state": "used"},
        )
        self.assertEqual(response.status, 200)

        response = await self.client.get("/api/addresses?state=used")
        payload = await response.json()
        self.assertEqual(payload["data"]["items"][0]["state"], "used")

    async def test_updates_address_label_locally(self):
        email = "alias@icloud.com"
        conn = connect_db(str(self.config.db_file))
        try:
            upsert_address(conn, email, label="Cloud label", source="icloud")
        finally:
            conn.close()

        response = await self.client.patch(
            "/api/addresses/label",
            json={"email": email, "label": "Local project"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["label"], "Local project")
        response = await self.client.get("/api/addresses")
        item = (await response.json())["data"]["items"][0]
        self.assertEqual(item["label"], "Local project")

    async def test_rejects_label_update_for_unknown_address(self):
        response = await self.client.patch(
            "/api/addresses/label",
            json={"email": "missing@icloud.com", "label": "Local project"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 404)
        self.assertEqual(payload["error"]["code"], "address_not_found")

    async def test_updates_address_label_in_icloud_and_clears_local_override(self):
        email = "alias@icloud.com"
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; other=value", encoding="utf-8"
        )
        conn = connect_db(str(self.config.db_file))
        try:
            upsert_address(conn, email, label="Cloud label", source="icloud")
        finally:
            conn.close()

        local_response = await self.client.patch(
            "/api/addresses/label",
            json={"email": email, "label": "Local override"},
        )
        self.assertEqual(local_response.status, 200)

        FakeHideMyEmail.listed_rows = [
            {
                "hme": email,
                "anonymousId": "anonymous-id",
                "label": "Cloud label",
                "note": "Keep this note",
            }
        ]
        FakeHideMyEmail.updated_metadata = []
        with patch("hidemyemail_generator.web.HideMyEmail", FakeHideMyEmail):
            response = await self.client.patch(
                "/api/icloud/addresses/label",
                json={"email": email, "label": "Synced label", "region": "global"},
            )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["label"], "Synced label")
        self.assertEqual(payload["data"]["scope"], "icloud")
        self.assertTrue(payload["data"]["cloudUpdated"])
        self.assertEqual(
            FakeHideMyEmail.updated_metadata,
            [{"anonymousId": "anonymous-id", "label": "Synced label"}],
        )

        conn = connect_db(str(self.config.db_file))
        try:
            upsert_address(
                conn,
                email,
                label="Later cloud label",
                source="icloud",
            )
            row = get_address(conn, email)
            self.assertIsNotNone(row)
            self.assertEqual(row["label"], "Later cloud label")
        finally:
            conn.close()

    async def test_cloud_label_update_failure_keeps_local_label(self):
        class FailingMetadataHideMyEmail(FakeHideMyEmail):
            async def update_email_metadata(
                self, anonymous_id: str, label: str, note: str | None = None
            ) -> dict:
                return {"success": False, "error": 1, "reason": "mutation rejected"}

        email = "alias@icloud.com"
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; other=value", encoding="utf-8"
        )
        conn = connect_db(str(self.config.db_file))
        try:
            upsert_address(conn, email, label="Local label", source="icloud")
        finally:
            conn.close()
        FailingMetadataHideMyEmail.listed_rows = [
            {"hme": email, "anonymousId": "anonymous-id", "label": "Cloud label"}
        ]

        with patch("hidemyemail_generator.web.HideMyEmail", FailingMetadataHideMyEmail):
            response = await self.client.patch(
                "/api/icloud/addresses/label",
                json={"email": email, "label": "Rejected label", "region": "global"},
            )
        payload = await response.json()

        self.assertEqual(response.status, 502)
        self.assertEqual(payload["error"]["code"], "icloud_label_update_failed")
        conn = connect_db(str(self.config.db_file))
        try:
            self.assertEqual(get_address(conn, email)["label"], "Local label")
        finally:
            conn.close()

    async def test_rejects_cloud_label_update_when_alias_is_missing(self):
        email = "missing-cloud-alias@icloud.com"
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; other=value", encoding="utf-8"
        )
        conn = connect_db(str(self.config.db_file))
        try:
            upsert_address(conn, email, label="Local label", source="icloud")
        finally:
            conn.close()
        FakeHideMyEmail.listed_rows = []
        FakeHideMyEmail.updated_metadata = []

        with patch("hidemyemail_generator.web.HideMyEmail", FakeHideMyEmail):
            response = await self.client.patch(
                "/api/icloud/addresses/label",
                json={"email": email, "label": "Cloud label", "region": "global"},
            )
        payload = await response.json()

        self.assertEqual(response.status, 404)
        self.assertEqual(payload["error"]["code"], "icloud_address_not_found")
        self.assertEqual(FakeHideMyEmail.updated_metadata, [])

    async def test_permanently_deletes_inactive_icloud_address(self):
        email = "inactive@icloud.com"
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; other=value", encoding="utf-8"
        )
        conn = connect_db(str(self.config.db_file))
        try:
            upsert_address(conn, email, state="trash", source="icloud")
        finally:
            conn.close()
        FakeHideMyEmail.listed_rows = [
            {
                "hme": email,
                "anonymousId": "anonymous-inactive",
                "isActive": False,
            }
        ]
        FakeHideMyEmail.deactivated = []
        FakeHideMyEmail.deleted = []

        with patch("hidemyemail_generator.web.HideMyEmail", FakeHideMyEmail):
            response = await self.client.delete(
                "/api/addresses",
                json={"email": email, "region": "global"},
            )

        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertTrue(payload["data"]["cloudDeleted"])
        self.assertEqual(FakeHideMyEmail.deactivated, [])
        self.assertEqual(FakeHideMyEmail.deleted, ["anonymous-inactive"])

        response = await self.client.get("/api/addresses?state=trash")
        self.assertEqual((await response.json())["data"]["total"], 0)

    async def test_deactivates_active_icloud_address_before_delete(self):
        email = "active@icloud.com"
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; other=value", encoding="utf-8"
        )
        conn = connect_db(str(self.config.db_file))
        try:
            upsert_address(conn, email, state="trash", source="icloud")
        finally:
            conn.close()
        FakeHideMyEmail.listed_rows = [
            {"hme": email, "anonymousId": "anonymous-active", "isActive": True}
        ]
        FakeHideMyEmail.deactivated = []
        FakeHideMyEmail.deleted = []

        with patch("hidemyemail_generator.web.HideMyEmail", FakeHideMyEmail):
            response = await self.client.delete(
                "/api/addresses",
                json={"email": email, "region": "global"},
            )

        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertTrue(payload["data"]["deactivated"])
        self.assertEqual(FakeHideMyEmail.deactivated, ["anonymous-active"])
        self.assertEqual(FakeHideMyEmail.deleted, ["anonymous-active"])

    async def test_rejects_delete_for_non_trashed_address(self):
        email = "available@icloud.com"
        conn = connect_db(str(self.config.db_file))
        try:
            upsert_address(conn, email, state="unused", source="icloud")
        finally:
            conn.close()

        response = await self.client.delete(
            "/api/addresses",
            json={"email": email, "region": "global"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"]["code"], "address_not_trashed")

    async def test_rejects_cross_origin_mutation(self):
        response = await self.client.patch(
            "/api/addresses/state",
            json={"email": "alias@icloud.com", "state": "used"},
            headers={"Origin": "https://malicious.example"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 403)
        self.assertFalse(payload["ok"])

    async def test_rejects_untrusted_host_header(self):
        response = await self.client.get(
            "/api/status", headers={"Host": "rebinding.example"}
        )
        payload = await response.json()

        self.assertEqual(response.status, 421)
        self.assertEqual(payload["error"]["code"], "invalid_host")

    async def test_saves_cookie_without_echoing_secret(self):
        secret = "X-APPLE-WEBAUTH-USER=test-user; session=private-value"
        response = await self.client.put(
            "/api/cookie",
            json={"content": f"Cookie: {secret}", "region": "global"},
        )
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertTrue(payload["data"]["configured"])
        self.assertNotIn(secret, str(payload))
        saved = self.config.cookie_file.read_text(encoding="utf-8")
        self.assertIn("HIDEMYEMAIL_COOKIE_BASE64=", saved)
        self.assertNotIn(secret, saved)

    async def test_generates_and_persists_addresses(self):
        FakeHideMyEmail.generated = 0
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; other=value", encoding="utf-8"
        )

        with patch("hidemyemail_generator.web.HideMyEmail", FakeHideMyEmail):
            response = await self.client.post(
                "/api/generate",
                json={"label": "checkout", "count": 2, "region": "global"},
            )

        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(len(payload["data"]["emails"]), 2)

        response = await self.client.get("/api/addresses?state=unused")
        addresses = (await response.json())["data"]["items"]
        self.assertEqual(len(addresses), 2)
        self.assertTrue(all(row["label"] == "checkout" for row in addresses))

    async def test_generates_hidden_addresses_from_unique_mail_routes_without_sending(
        self,
    ):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )

        async def resolve_routes(_cookie, _region, _account_info, *, recipients):
            return [
                HiddenMailSenderResult(
                    recipient,
                    sender=HiddenMailSender(
                        address=f"route-{index}@icloud.com",
                        forward_to_address="person@icloud.com",
                        recipient_address=recipient,
                        reply_to_address=f"relay-{index}@icloud.com",
                        active=True,
                        reused_existing=index == 2,
                    ),
                )
                for index, recipient in enumerate(recipients, start=1)
            ]

        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(return_value={"validated": True}),
            ),
            patch(
                "hidemyemail_generator.web.resolve_hidden_icloud_sender_results",
                new=AsyncMock(side_effect=resolve_routes),
            ) as resolver,
            patch(
                "hidemyemail_generator.web.send_hidden_icloud_message",
                new=AsyncMock(),
            ) as sender,
        ):
            response = await self.client.post(
                "/api/generate/mail-routes",
                json={
                    "label": "route-pool",
                    "count": 2,
                    "recipient": "upie070@gmail.com",
                    "region": "global",
                },
            )

        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["data"]["generated"], 2)
        self.assertEqual(
            payload["data"]["emails"],
            ["route-1@icloud.com", "route-2@icloud.com"],
        )
        self.assertEqual(
            [route["reusedExistingAddress"] for route in payload["data"]["routes"]],
            [False, True],
        )
        tagged_recipients = resolver.await_args.kwargs["recipients"]
        self.assertEqual(len(tagged_recipients), 2)
        self.assertEqual(len(set(tagged_recipients)), 2)
        for recipient in tagged_recipients:
            self.assertRegex(
                recipient,
                r"^upie070\+veil-[0-9a-f]{12}@gmail\.com$",
            )
        sender.assert_not_awaited()

        conn = connect_db(str(self.config.db_file))
        try:
            addresses = conn.execute(
                """
                SELECT email, label, state, source
                FROM addresses
                ORDER BY email
                """
            ).fetchall()
            routes = conn.execute(
                """
                SELECT hme_address, recipient
                FROM hme_outbound_routes
                ORDER BY hme_address
                """
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(
            [tuple(row) for row in addresses],
            [
                ("route-1@icloud.com", "route-pool", "used", "icloud"),
                ("route-2@icloud.com", "route-pool", "used", "icloud"),
            ],
        )
        self.assertEqual(
            [row["recipient"] for row in routes],
            tagged_recipients,
        )

    async def test_mail_route_explains_non_icloud_forwarding_address(self):
        self.config.cookie_file.write_text(
            "X-APPLE-WEBAUTH-USER=test; session=private",
            encoding="utf-8",
        )

        async def reject_routes(_cookie, _region, _account_info, *, recipients):
            return [
                HiddenMailSenderResult(
                    recipients[0],
                    error=ICloudMailError(
                        "forward to address is not owned by icloud",
                        "icloud_hme_resolution_failed",
                    ),
                )
            ]

        with (
            patch(
                "hidemyemail_generator.web.fetch_account_info",
                new=AsyncMock(return_value={"validated": True}),
            ),
            patch(
                "hidemyemail_generator.web.resolve_hidden_icloud_sender_results",
                new=AsyncMock(side_effect=reject_routes),
            ),
        ):
            response = await self.client.post(
                "/api/generate/mail-routes",
                json={
                    "label": "route-pool",
                    "count": 1,
                    "recipient": "recipient@example.com",
                    "region": "global",
                },
            )

        payload = await response.json()
        self.assertEqual(response.status, 409)
        self.assertEqual(
            payload["error"]["code"],
            "icloud_forward_address_not_owned",
        )
        self.assertIn("启用 @icloud.com 邮箱", payload["error"]["message"])

    async def test_exports_csv_and_serves_only_known_files(self):
        response = await self.client.post("/api/export", json={})
        payload = await response.json()

        self.assertEqual(response.status, 200)
        self.assertEqual(
            {item["name"] for item in payload["data"]["files"]},
            {"addresses", "messages"},
        )

        response = await self.client.get("/api/exports/addresses.csv")
        self.assertEqual(response.status, 200)
        self.assertIn("text/csv", response.headers["Content-Type"])

        response = await self.client.get("/api/exports/messages.csv")
        self.assertEqual(response.status, 200)
        csv_text = await response.text()
        self.assertIn("folder", csv_text)
        self.assertIn("recipients", csv_text)

        response = await self.client.get("/api/exports/secrets.txt")
        self.assertEqual(response.status, 404)


class WebCliTests(unittest.TestCase):
    def test_uses_8665_as_the_default_port(self):
        port_option = next(param for param in web_main.params if param.name == "port")

        self.assertEqual(port_option.default, 8665)

    def test_rejects_non_loopback_host(self):
        result = CliRunner().invoke(
            web_main,
            ["--host", "0.0.0.0", "--no-open-browser"],
        )

        self.assertEqual(result.exit_code, 2)
        self.assertIn("Invalid value for '--host'", result.output)


if __name__ == "__main__":
    unittest.main()
