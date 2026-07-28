import asyncio
import html
import json
import ssl
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import certifi


ICLOUD_MAIL_BUILD = "2624Hotfix105"
ICLOUD_MAIL_TIMEOUT_SECONDS = 30
ICLOUD_MAIL_RETRIES = 2
ICLOUD_MAIL_ROUTE_CONCURRENCY = 4
ICLOUD_MAIL_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/141.0.0.0 Safari/537.36"
)


class ICloudMailError(RuntimeError):
    def __init__(self, message: str, code: str = "icloud_mail_failed") -> None:
        super().__init__(message)
        self.code = code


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

    async def _request_json(self, method: str, url: str, **kwargs) -> dict[str, Any]:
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
        for attempt in range(ICLOUD_MAIL_RETRIES):
            try:
                async with self._session.request(
                    method,
                    url,
                    params=self.request_params,
                    **request_kwargs,
                ) as response:
                    try:
                        data = await response.json(content_type=None)
                    except Exception as exc:
                        raise ICloudMailError(
                            "iCloud Mail returned an unreadable response",
                            "icloud_response_invalid",
                        ) from exc
                    if response.status in {401, 403, 421}:
                        raise ICloudMailError(
                            "The saved iCloud session is no longer authorized",
                            "icloud_session_invalid",
                        )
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
                if attempt + 1 == ICLOUD_MAIL_RETRIES:
                    raise ICloudMailError(
                        "Could not reach iCloud Mail",
                        "icloud_mail_unavailable",
                    ) from exc
        raise ICloudMailError("Could not reach iCloud Mail", "icloud_mail_unavailable")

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

    async def send_hidden_message(
        self,
        *,
        recipient: str,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        expected_sender: str = "",
        reply: ICloudReplyContext | None = None,
    ) -> ICloudMailDelivery:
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
            "attachments": [],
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
