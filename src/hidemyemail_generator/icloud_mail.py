import asyncio
import html
import json
import re
import ssl
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Any, Iterable, TypedDict
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import aiohttp
import certifi


ICLOUD_MAIL_BUILD = "2624Hotfix105"
ICLOUD_MAIL_TIMEOUT_SECONDS = 30
ICLOUD_ATTACHMENT_TIMEOUT_SECONDS = 180
ICLOUD_ATTACHMENT_BATCH_TIMEOUT_SECONDS = 300
ICLOUD_MAIL_RETRIES = 2
ICLOUD_MAIL_ROUTE_CONCURRENCY = 4
ICLOUD_MAIL_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/141.0.0.0 Safari/537.36"
)
ICLOUD_ATTACHMENT_CONTENT_TYPE_RE = re.compile(
    r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}$",
    re.IGNORECASE,
)


class ICloudMailError(RuntimeError):
    def __init__(self, message: str, code: str = "icloud_mail_failed") -> None:
        super().__init__(message)
        self.code = code


def _validated_attachment_filename(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Attachment filename is required")
    filename = value.strip()
    if (
        len(filename) > 255
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or any(ord(char) < 32 or ord(char) == 127 for char in filename)
    ):
        raise ValueError("Attachment filename is invalid")
    try:
        filename.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Attachment filename is invalid") from exc
    return filename


def _validated_attachment_content_type(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Attachment content type is invalid")
    content_type = value.strip().lower()
    if not ICLOUD_ATTACHMENT_CONTENT_TYPE_RE.fullmatch(content_type):
        raise ValueError("Attachment content type is invalid")
    return content_type


@dataclass(frozen=True)
class ICloudMailAttachment:
    filename: str
    content_type: str
    data: bytes

    def __post_init__(self) -> None:
        filename = _validated_attachment_filename(self.filename)
        content_type = _validated_attachment_content_type(self.content_type)
        if not isinstance(self.data, bytes):
            raise ValueError("Attachment data must be bytes")
        object.__setattr__(self, "filename", filename)
        object.__setattr__(self, "content_type", content_type)


class ICloudAttachmentDescriptor(TypedDict):
    guid: str
    name: str
    url: str
    contentID: str
    size: int
    mailDropExpirationDate: None
    isMailDropThumbnail: bool
    datatype: str
    contentDisposition: None
    related: None
    mailDropStreamingUrl: None


@dataclass(frozen=True)
class ICloudMailServices:
    mail_base_url: str
    premium_mail_settings_base_url: str
    dsid: str


@dataclass(frozen=True)
class HiddenMailSender:
    address: str
    forward_to_address: str
    recipient_address: str
    reply_to_address: str
    active: bool
    reused_existing: bool


@dataclass(frozen=True)
class HiddenMailSenderResult:
    recipient: str
    sender: HiddenMailSender | None = None
    error: ICloudMailError | None = None


@dataclass(frozen=True)
class ICloudReplyContext:
    message_guid: str
    message_id: str = ""
    references: tuple[str, ...] = ()
    expected_sender: str = ""


@dataclass(frozen=True)
class ICloudMailDelivery:
    sender: str
    recipient: str
    message_id: str
    reused_existing: bool
    relay_address: str = ""
    owner_address: str = ""


def _trusted_icloud_base_url(value: Any, region: str, label: str) -> str:
    raw = str(value or "").strip()
    parsed = urlsplit(raw)
    expected_suffix = ".icloud.com.cn" if region == "china" else ".icloud.com"
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme != "https"
        or not hostname.endswith(expected_suffix)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise ICloudMailError(
            f"{label} did not resolve to a trusted iCloud host",
            "icloud_service_invalid",
        )
    return f"https://{hostname}"


def discover_icloud_mail_services(
    account_info: dict[str, Any], region: str
) -> ICloudMailServices:
    if region not in {"global", "china"}:
        raise ICloudMailError("Unsupported iCloud region", "invalid_region")
    ds_info = account_info.get("dsInfo")
    dsid = ""
    if isinstance(ds_info, dict):
        dsid = str(ds_info.get("dsid") or "").strip()
    if not dsid:
        dsid = str(account_info.get("dsid") or "").strip()
    if not dsid or len(dsid) > 64 or any(char in dsid for char in "\r\n\x00"):
        raise ICloudMailError(
            "iCloud account validation did not return an account identifier",
            "icloud_account_invalid",
        )

    webservices = account_info.get("webservices")
    if not isinstance(webservices, dict):
        raise ICloudMailError(
            "iCloud account validation did not return mail services",
            "icloud_service_missing",
        )
    mail = webservices.get("mail")
    premium = webservices.get("premiummailsettings")
    mail_url = mail.get("url") if isinstance(mail, dict) else ""
    premium_url = premium.get("url") if isinstance(premium, dict) else ""
    if not premium_url:
        detected_host = str(account_info.get("detectedMaildomainHost") or "").strip()
        premium_url = f"https://{detected_host}" if detected_host else ""

    return ICloudMailServices(
        mail_base_url=_trusted_icloud_base_url(mail_url, region, "Mail service"),
        premium_mail_settings_base_url=_trusted_icloud_base_url(
            premium_url, region, "Hide My Email service"
        ),
        dsid=dsid,
    )


def _provider_reason(data: dict[str, Any]) -> str:
    error = data.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("errorMessage") or "iCloud error")
    return str(data.get("reason") or error or "iCloud rejected the request")


def _plain_text_html(value: str) -> str:
    paragraphs = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "".join(
        f"<div>{html.escape(line) if line else '<br>'}</div>" for line in paragraphs
    )


def _result_message_id(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("sentMessageGUID", "messageGuid", "messageGUID", "guid"):
            value = result.get(key)
            if value:
                return str(value)
    return ""


class ICloudMailClient:
    def __init__(
        self,
        cookie: str,
        region: str,
        services: ICloudMailServices,
        *,
        client_id: str | None = None,
    ) -> None:
        if region not in {"global", "china"}:
            raise ValueError(f'Unsupported iCloud region "{region}"')
        self.cookie = cookie.strip()
        self.region = region
        self.services = services
        self.client_id = client_id or str(uuid.uuid4())
        self.web_origin = (
            "https://www.icloud.com.cn"
            if region == "china"
            else "https://www.icloud.com"
        )
        self._session: aiohttp.ClientSession | None = None

    @property
    def request_params(self) -> dict[str, str]:
        return {
            "clientBuildNumber": ICLOUD_MAIL_BUILD,
            "clientMasteringNumber": ICLOUD_MAIL_BUILD,
            "clientId": self.client_id,
            "dsid": self.services.dsid,
        }

    async def __aenter__(self):
        connector = aiohttp.TCPConnector(
            ssl_context=ssl.create_default_context(cafile=certifi.where())
        )
        self._session = aiohttp.ClientSession(
            headers={
                "Accept": "*/*",
                "Cache-Control": "no-cache",
                "Content-Type": "text/plain;charset=UTF-8",
                "Cookie": self.cookie,
                "Origin": self.web_origin,
                "Referer": f"{self.web_origin}/",
                "User-Agent": ICLOUD_MAIL_USER_AGENT,
            },
            timeout=aiohttp.ClientTimeout(total=ICLOUD_MAIL_TIMEOUT_SECONDS),
            connector=connector,
        )
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        retry_transport_errors: bool = True,
        transport_error_code: str = "icloud_mail_unavailable",
        transport_error_message: str = "Could not reach iCloud Mail",
        **kwargs,
    ) -> dict[str, Any]:
        if self._session is None:
            raise RuntimeError(
                "ICloudMailClient must be used as an async context manager"
            )
        request_kwargs = dict(kwargs)
        if "json" in request_kwargs:
            request_kwargs["data"] = json.dumps(
                request_kwargs.pop("json"),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        attempts = ICLOUD_MAIL_RETRIES if retry_transport_errors else 1
        for attempt in range(attempts):
            try:
                async with self._session.request(
                    method,
                    url,
                    params=self.request_params,
                    **request_kwargs,
                ) as response:
                    if response.status in {401, 403, 421}:
                        raise ICloudMailError(
                            "The saved iCloud session is no longer authorized",
                            "icloud_session_invalid",
                        )
                    try:
                        data = await response.json(content_type=None)
                    except Exception as exc:
                        if response.status >= 400:
                            raise ICloudMailError(
                                "iCloud Mail rejected the request",
                                "icloud_mail_rejected",
                            ) from exc
                        raise ICloudMailError(
                            "iCloud Mail returned an unreadable response",
                            "icloud_response_invalid",
                        ) from exc
                    if response.status >= 400:
                        raise ICloudMailError(
                            "iCloud Mail rejected the request",
                            "icloud_mail_rejected",
                        )
                    if not isinstance(data, dict):
                        raise ICloudMailError(
                            "iCloud Mail returned an invalid response",
                            "icloud_response_invalid",
                        )
                    return data
            except ICloudMailError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt + 1 == attempts:
                    raise ICloudMailError(
                        transport_error_message,
                        transport_error_code,
                    ) from exc
        raise ICloudMailError(transport_error_message, transport_error_code)

    def _hidden_sender_from_payload(
        self,
        payload: dict[str, Any],
        expected_recipient: str = "",
    ) -> HiddenMailSender:
        address = str(payload.get("hme") or "").strip()
        forward_to_address = str(payload.get("forwardToEmail") or "").strip()
        provider_recipient = str(payload.get("recipientMailId") or "").strip()
        recipient_address = provider_recipient or expected_recipient.strip()
        reply_to_address = str(payload.get("replyToAddress") or "").strip()
        if any(
            "@" not in value
            for value in (
                address,
                forward_to_address,
                recipient_address,
                reply_to_address,
            )
        ):
            raise ICloudMailError(
                "iCloud did not return complete hidden-address routing",
                "icloud_hme_invalid",
            )
        if payload.get("isActive") is False:
            raise ICloudMailError(
                "The matched Hide My Email address is inactive",
                "icloud_hme_inactive",
            )
        if (
            expected_recipient
            and provider_recipient
            and (provider_recipient.casefold() != expected_recipient.casefold())
        ):
            raise ICloudMailError(
                "iCloud returned hidden-address routing for a different recipient",
                "icloud_hme_route_mismatch",
            )
        return HiddenMailSender(
            address=address,
            forward_to_address=forward_to_address,
            recipient_address=recipient_address,
            reply_to_address=reply_to_address,
            active=True,
            reused_existing=bool(payload.get("createTimestamp")),
        )

    async def resolve_hidden_sender(self, recipient: str) -> HiddenMailSender:
        data = await self._request_json(
            "POST",
            (
                f"{self.services.premium_mail_settings_base_url}"
                "/v1/hme/mail/fetchOrRegister"
            ),
            json={"recipientEmailId": recipient},
        )
        if not data.get("success"):
            raise ICloudMailError(
                _provider_reason(data),
                "icloud_hme_resolution_failed",
            )
        result = data.get("result")
        payload = result.get("hme") if isinstance(result, dict) else None
        if not isinstance(payload, dict):
            raise ICloudMailError(
                "iCloud did not return hidden-address routing",
                "icloud_hme_invalid",
            )
        return self._hidden_sender_from_payload(payload, recipient)

    async def upload_attachment(
        self, attachment: ICloudMailAttachment
    ) -> ICloudAttachmentDescriptor:
        if not isinstance(attachment, ICloudMailAttachment):
            raise ValueError("Attachments must be ICloudMailAttachment instances")
        attachment_id = str(uuid.uuid4())
        query = urlencode(
            {
                "X-id": attachment_id,
                "X-type": attachment.content_type,
                "X-size": len(attachment.data),
                "X-name": attachment.filename,
            },
            quote_via=quote,
        )
        data = await self._request_json(
            "POST",
            f"{self.services.mail_base_url}/wm/messagepart?{query}",
            data=attachment.data,
            headers={
                "X-channel": "XHR",
                "Content-Type": "multipart/form-data",
                "X-File-Name": quote(attachment.filename, safe=""),
                "X-File-Size": str(len(attachment.data)),
            },
            timeout=aiohttp.ClientTimeout(total=ICLOUD_ATTACHMENT_TIMEOUT_SECONDS),
            retry_transport_errors=False,
            transport_error_code="icloud_attachment_upload_unknown",
            transport_error_message=(
                "iCloud Mail may have received the attachment, but its response was not received"
            ),
        )
        status = data.get("status")
        if (
            type(status) not in (int, float)
            or not isinstance(data.get("uid"), str)
            or not data["uid"].strip()
        ):
            raise ICloudMailError(
                "iCloud Mail returned invalid attachment metadata",
                "icloud_attachment_invalid",
            )
        part = data.get("msgPart")
        if not isinstance(part, dict):
            raise ICloudMailError(
                "iCloud Mail returned invalid attachment metadata",
                "icloud_attachment_invalid",
            )

        guid = str(part.get("guid") or "").strip()
        try:
            filename = _validated_attachment_filename(part.get("name"))
            server_filename = _validated_attachment_filename(part.get("filename"))
            datatype = _validated_attachment_content_type(part.get("datatype"))
        except ValueError as exc:
            raise ICloudMailError(
                "iCloud Mail returned invalid attachment metadata",
                "icloud_attachment_invalid",
            ) from exc
        encoding = str(part.get("encoding") or "").strip().lower()
        url_path = str(part.get("url") or "").strip()
        size = part.get("size")
        try:
            parsed_url = urlsplit(url_path)
            query_values = parse_qs(parsed_url.query, keep_blank_values=True)
        except (UnicodeError, ValueError) as exc:
            raise ICloudMailError(
                "iCloud Mail returned invalid attachment metadata",
                "icloud_attachment_invalid",
            ) from exc
        expected_url_paths = {
            "/wm/messagepart",
            f"/wm/messagepart/{quote(filename, safe='')}",
        }
        if (
            part.get("type") != "CoreMail.MessagePart"
            or server_filename != filename
            or not guid.startswith("cachedpart:")
            or len(guid) > 512
            or any(char in guid for char in "\r\n\x00")
            or not encoding
            or type(size) is not int
            or size != len(attachment.data)
            or datatype != attachment.content_type
            or parsed_url.scheme
            or parsed_url.netloc
            or parsed_url.path not in expected_url_paths
            or not parsed_url.query
            or parsed_url.fragment
            or query_values.get("guid") != [guid]
            or data.get("url") != url_path
        ):
            raise ICloudMailError(
                "iCloud Mail returned invalid attachment metadata",
                "icloud_attachment_invalid",
            )

        return {
            "guid": guid,
            "name": filename,
            "url": f"{self.services.mail_base_url}{url_path}",
            "contentID": guid,
            "size": size,
            "mailDropExpirationDate": None,
            "isMailDropThumbnail": False,
            "datatype": datatype,
            "contentDisposition": None,
            "related": None,
            "mailDropStreamingUrl": None,
        }

    async def send_hidden_message(
        self,
        *,
        recipient: str,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        expected_sender: str = "",
        reply: ICloudReplyContext | None = None,
        attachments: Iterable[ICloudMailAttachment] = (),
    ) -> ICloudMailDelivery:
        attachment_values = list(attachments)
        if not all(
            isinstance(attachment, ICloudMailAttachment)
            for attachment in attachment_values
        ):
            raise ValueError("Attachments must be ICloudMailAttachment instances")

        sender = await self.resolve_hidden_sender(recipient)
        if expected_sender and sender.address.casefold() != expected_sender.casefold():
            raise ICloudMailError(
                "The hidden address selected by iCloud changed before sending",
                "icloud_sender_changed",
            )
        if (
            reply is not None
            and reply.expected_sender
            and sender.address.casefold() != reply.expected_sender.casefold()
        ):
            raise ICloudMailError(
                "The hidden address resolved by iCloud does not match the original message",
                "icloud_reply_route_mismatch",
            )

        try:
            async with asyncio.timeout(ICLOUD_ATTACHMENT_BATCH_TIMEOUT_SECONDS):
                uploaded_attachments = [
                    await self.upload_attachment(attachment)
                    for attachment in attachment_values
                ]
        except TimeoutError as exc:
            raise ICloudMailError(
                "iCloud Mail attachment uploads timed out",
                "icloud_attachment_timeout",
            ) from exc

        params: dict[str, Any] = {
            "date": format_datetime(datetime.now(timezone.utc)).replace(
                "+0000", "-0000"
            ),
            "from": sender.forward_to_address,
            "to": sender.reply_to_address,
            "recents": recipient,
            "subject": subject,
            "textBody": text_body,
            "body": html_body or _plain_text_html(text_body),
            "attachments": uploaded_attachments,
            "webmailClientBuild": ICLOUD_MAIL_BUILD,
            "isHME": True,
        }
        if reply is not None:
            params["mode"] = "reply"
            params["msgGuid"] = reply.message_guid
            if reply.message_id:
                params["headerInReplyTo"] = [reply.message_id]
            if reply.references:
                params["headerReferences"] = list(reply.references)

        request_id = f"{int(time.time() * 1000)}/0"
        data = await self._request_json(
            "POST",
            f"{self.services.mail_base_url}/wm/message",
            json={
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "send",
                "params": params,
            },
            retry_transport_errors=False,
            transport_error_code="icloud_send_unknown",
            transport_error_message=(
                "iCloud Mail may have accepted the message, but its response was not received"
            ),
        )
        if data.get("error"):
            raise ICloudMailError(
                _provider_reason(data),
                "icloud_send_rejected",
            )
        if "result" not in data:
            raise ICloudMailError(
                "iCloud Mail did not confirm the send request",
                "icloud_send_unconfirmed",
            )
        return ICloudMailDelivery(
            sender=sender.address,
            recipient=recipient,
            message_id=_result_message_id(data.get("result")),
            reused_existing=sender.reused_existing,
            relay_address=sender.reply_to_address,
            owner_address=sender.forward_to_address,
        )


async def send_hidden_icloud_message(
    cookie: str,
    region: str,
    account_info: dict[str, Any],
    *,
    recipient: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
    expected_sender: str = "",
    reply: ICloudReplyContext | None = None,
    attachments: Iterable[ICloudMailAttachment] = (),
) -> ICloudMailDelivery:
    services = discover_icloud_mail_services(account_info, region)
    async with ICloudMailClient(cookie, region, services) as client:
        return await client.send_hidden_message(
            recipient=recipient,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            expected_sender=expected_sender,
            reply=reply,
            attachments=attachments,
        )


async def resolve_hidden_icloud_sender(
    cookie: str,
    region: str,
    account_info: dict[str, Any],
    *,
    recipient: str,
) -> HiddenMailSender:
    services = discover_icloud_mail_services(account_info, region)
    async with ICloudMailClient(cookie, region, services) as client:
        return await client.resolve_hidden_sender(recipient)


async def resolve_hidden_icloud_senders(
    cookie: str,
    region: str,
    account_info: dict[str, Any],
    *,
    recipients: list[str],
) -> list[HiddenMailSender]:
    results = await resolve_hidden_icloud_sender_results(
        cookie,
        region,
        account_info,
        recipients=recipients,
    )
    return [result.sender for result in results if result.sender is not None]


async def resolve_hidden_icloud_sender_results(
    cookie: str,
    region: str,
    account_info: dict[str, Any],
    *,
    recipients: list[str],
) -> list[HiddenMailSenderResult]:
    unique_recipients: dict[str, str] = {}
    for recipient in recipients:
        normalized = recipient.strip()
        if normalized:
            unique_recipients.setdefault(normalized.casefold(), normalized)
    if not unique_recipients:
        return []

    services = discover_icloud_mail_services(account_info, region)
    semaphore = asyncio.Semaphore(ICLOUD_MAIL_ROUTE_CONCURRENCY)
    async with ICloudMailClient(cookie, region, services) as client:

        async def resolve(recipient: str) -> HiddenMailSender:
            async with semaphore:
                return await client.resolve_hidden_sender(recipient)

        results = await asyncio.gather(
            *(resolve(recipient) for recipient in unique_recipients.values()),
            return_exceptions=True,
        )
    resolved: list[HiddenMailSenderResult] = []
    for recipient, result in zip(unique_recipients.values(), results, strict=True):
        if isinstance(result, HiddenMailSender):
            resolved.append(HiddenMailSenderResult(recipient, sender=result))
        elif isinstance(result, ICloudMailError):
            resolved.append(HiddenMailSenderResult(recipient, error=result))
        else:
            resolved.append(
                HiddenMailSenderResult(
                    recipient,
                    error=ICloudMailError(
                        "iCloud could not resolve the hidden-address route",
                        "icloud_hme_resolution_failed",
                    ),
                )
            )
    return resolved
