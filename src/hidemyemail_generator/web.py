import asyncio
import base64
import binascii
import datetime
import ipaddress
import json
import logging
import re
import secrets
import shutil
import socket
import ssl
import threading
import webbrowser
from dataclasses import dataclass, replace
from email.utils import getaddresses
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import aiohttp
import certifi
import click
from aiohttp import web

from hidemyemail_generator.hidemyemail import HideMyEmail
from hidemyemail_generator.icloud_mail import (
    HiddenMailSender,
    ICloudMailAttachment,
    ICloudMailError,
    ICloudReplyContext,
    resolve_hidden_icloud_sender,
    resolve_hidden_icloud_sender_results,
    resolve_hidden_icloud_senders,
    send_hidden_icloud_message,
)
from hidemyemail_generator.inbox import (
    ADDRESS_STATES,
    DEFAULT_FOLDER,
    DEFAULT_JUNK_FOLDER,
    DEFAULT_SENT_FOLDER,
    MESSAGE_DELETE_ACTIONS,
    MESSAGE_OPERATION_RESOLUTIONS,
    ImapCapabilityError,
    InboxConfig,
    MessageDeletion,
    MessageNotFoundError,
    MessageOperationConflictError,
    MessageOperationInProgressError,
    MessageOperationUnknownError,
    StaleMessageReferenceError,
    connect_db,
    default_junk_folder_for_host,
    default_sent_folder_for_host,
    delete_message,
    delete_address,
    export_csv_files,
    get_address,
    get_message_detail,
    get_message_reply_context,
    list_addresses,
    list_messages,
    load_config,
    mark_address,
    mask_account,
    resolve_message_operation,
    resolve_hme_reply_recipient,
    save_config,
    sync_inbox,
    update_address_label,
    upsert_address,
    upsert_hme_outbound_route,
)
from hidemyemail_generator.main import (
    DEFAULT_HME_NOTE,
    _capture_cookie,
    fetch_account_info,
    load_cookie_context,
    parse_cookie_context,
    write_captured_cookie,
)
from hidemyemail_generator.inbox_push import InboxPushService, InboxPushSyncError
from hidemyemail_generator.outbox import (
    SMTP_SECURITY_MODES,
    SmtpAttachment,
    SmtpConfig,
    SmtpInlineImage,
    check_smtp_connection,
    load_smtp_config,
    save_smtp_config,
    send_smtp_message,
)
from hidemyemail_generator.security import (
    secure_private_directory,
    secure_private_file,
    write_private_json,
)


LOGGER = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).with_name("web_assets")
MESSAGE_VIEWER_PATH = "/assets/message-viewer.html"
MESSAGE_VIEWER_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
    "img-src data:; font-src data:; connect-src 'none'; media-src 'none'; "
    "frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'self'"
)
MESSAGE_VIEWER_REMOTE_IMAGE_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
    "img-src data: 'self'; font-src data:; connect-src 'none'; media-src 'none'; "
    "frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'self'"
)
MAX_GENERATION_COUNT = 50
MAX_LIST_LIMIT = 500
MAX_SMTP_RECIPIENTS = 50
MAX_SMTP_BODY_LENGTH = 1_000_000
MAX_SMTP_HTML_BODY_LENGTH = 1_000_000
MAX_SMTP_ATTACHMENT_COUNT = 10
MAX_SMTP_ATTACHMENT_BYTES = 14 * 1024 * 1024
MAX_SMTP_TOTAL_ATTACHMENT_BYTES = 14 * 1024 * 1024
MAX_SMTP_REQUEST_BYTES = 32 * 1024 * 1024
MAX_REMOTE_IMAGE_URL_LENGTH = 8_192
MAX_REMOTE_IMAGE_BYTES = 5 * 1024 * 1024
MAX_ICLOUD_ACCOUNTS = 5
ICLOUD_ACCOUNT_RETRY_DELAYS = (0.4, 1.2)
ICLOUD_ACCOUNT_HEADER = "X-IC-VeilMail-Account"
ICLOUD_ACCOUNTS_FILENAME = "icloud_accounts.json"
ICLOUD_ACCOUNT_TOMBSTONE_RE = re.compile(
    r"^\.deleted-([0-9a-f]{16})-([0-9a-f]{8})$"
)
REMOTE_IMAGE_CONTENT_TYPES = frozenset(
    {"image/avif", "image/gif", "image/jpeg", "image/png", "image/webp"}
)
REMOTE_IMAGE_FAKE_IP_NETWORKS = (ipaddress.ip_network("198.18.0.0/15"),)
SMTP_INLINE_IMAGE_TYPES = frozenset(
    {"image/gif", "image/jpeg", "image/png", "image/webp"}
)
VALID_REGIONS = {"global", "china"}
SMTP_ADDRESS_RE = re.compile(r"^[^@\s,<>]+@[^@\s,<>]+\.[^@\s,<>]+$")


@dataclass(frozen=True)
class WebConfig:
    data_dir: Path
    cookie_file: Path
    output_file: Path
    db_file: Path
    inbox_config_file: Path
    smtp_config_file: Path
    export_dir: Path
    region: str = "global"

    @classmethod
    def from_data_dir(cls, data_dir: Path | str, region: str = "global"):
        resolved = Path(data_dir).expanduser().resolve()
        resolved.mkdir(parents=True, exist_ok=True)
        return cls(
            data_dir=resolved,
            cookie_file=resolved / "cookies.txt",
            output_file=resolved / "emails.txt",
            db_file=resolved / "hidemyemail.db",
            inbox_config_file=resolved / "inbox_config.json",
            smtp_config_file=resolved / "smtp_config.json",
            export_dir=resolved / "exports",
            region=_validate_region(region),
        )


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str = "request_failed"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


@dataclass(frozen=True)
class ICloudAccount:
    id: str
    label: str
    region: str
    apple_id: str = ""
    display_name: str = ""
    created_at: str = ""


class ICloudAccountStore:
    def __init__(self, base_config: WebConfig) -> None:
        self.base_config = base_config
        self.registry_file = base_config.data_dir / ICLOUD_ACCOUNTS_FILENAME
        self.accounts_dir = base_config.data_dir / "accounts"
        self._lock = threading.RLock()
        self._accounts: dict[str, ICloudAccount] = {}
        self._active_id = "default"
        self._ensure_accounts_root()
        self._load()
        self._reconcile_deletion_tombstones()

    @staticmethod
    def _is_linked_directory(path: Path) -> bool:
        is_junction = getattr(path, "is_junction", lambda: False)
        return path.is_symlink() or is_junction()

    def _ensure_accounts_root(self) -> None:
        if self._is_linked_directory(self.accounts_dir):
            raise RuntimeError("Refusing to use a linked accounts directory")
        if self.accounts_dir.exists() and not self.accounts_dir.is_dir():
            raise RuntimeError("The iCloud accounts path is not a directory")
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        resolved_root = self.accounts_dir.resolve()
        expected_parent = self.base_config.data_dir.resolve()
        if resolved_root.parent != expected_parent or resolved_root.name != "accounts":
            raise RuntimeError("The iCloud accounts directory escaped the data directory")
        secure_private_directory(self.accounts_dir)

    def _reconcile_deletion_tombstones(self) -> None:
        self._ensure_accounts_root()
        for tombstone in self.accounts_dir.iterdir():
            match = ICLOUD_ACCOUNT_TOMBSTONE_RE.fullmatch(tombstone.name)
            if match is None:
                continue
            if self._is_linked_directory(tombstone) or not tombstone.is_dir():
                LOGGER.warning("Ignoring unsafe iCloud account tombstone at %s", tombstone)
                continue
            account_id = match.group(1)
            account_dir = self.accounts_dir / account_id
            if account_id in self._accounts:
                if account_dir.exists() or self._is_linked_directory(account_dir):
                    LOGGER.warning(
                        "Could not restore iCloud account tombstone because %s exists",
                        account_dir,
                    )
                    continue
                tombstone.rename(account_dir)
                secure_private_directory(account_dir)
                continue
            try:
                shutil.rmtree(tombstone, ignore_errors=False)
            except OSError:
                LOGGER.warning(
                    "Could not clean up iCloud account tombstone at %s",
                    tombstone,
                    exc_info=True,
                )

    @staticmethod
    def _new_default(region: str) -> ICloudAccount:
        return ICloudAccount(
            id="default",
            label="主账户",
            region=region,
            created_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )

    @staticmethod
    def _parse_account(raw: Any) -> ICloudAccount:
        if not isinstance(raw, dict):
            raise ValueError("iCloud account entry must be an object")
        account_id = str(raw.get("id") or "").strip()
        if account_id != "default" and not re.fullmatch(r"[0-9a-f]{16}", account_id):
            raise ValueError("iCloud account id is invalid")
        label = str(raw.get("label") or "").strip()
        if not label or len(label) > 80:
            raise ValueError("iCloud account label is invalid")
        return ICloudAccount(
            id=account_id,
            label=label,
            region=_validate_region(raw.get("region", "global")),
            apple_id=str(raw.get("appleId") or "").strip()[:320],
            display_name=str(raw.get("displayName") or "").strip()[:160],
            created_at=str(raw.get("createdAt") or "").strip(),
        )

    def _load(self) -> None:
        if not self.registry_file.exists():
            default = self._new_default(self.base_config.region)
            self._accounts = {default.id: default}
            return
        payload = json.loads(self.registry_file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise ValueError("iCloud account registry version is invalid")
        raw_accounts = payload.get("accounts")
        if not isinstance(raw_accounts, list) or not 1 <= len(raw_accounts) <= MAX_ICLOUD_ACCOUNTS:
            raise ValueError("iCloud account registry size is invalid")
        accounts = [self._parse_account(raw) for raw in raw_accounts]
        if len({account.id for account in accounts}) != len(accounts):
            raise ValueError("iCloud account registry contains duplicate ids")
        if not any(account.id == "default" for account in accounts):
            raise ValueError("iCloud account registry is missing the primary account")
        active_id = str(payload.get("activeAccountId") or "").strip()
        if active_id not in {account.id for account in accounts}:
            raise ValueError("Active iCloud account does not exist")
        self._accounts = {account.id: account for account in accounts}
        self._active_id = active_id

    @staticmethod
    def _serialize_state(
        accounts: dict[str, ICloudAccount],
        active_id: str,
    ) -> dict[str, Any]:
        return {
            "version": 1,
            "activeAccountId": active_id,
            "accounts": [
                {
                    "id": account.id,
                    "label": account.label,
                    "region": account.region,
                    "appleId": account.apple_id,
                    "displayName": account.display_name,
                    "createdAt": account.created_at,
                }
                for account in accounts.values()
            ],
        }

    def _persist_state_locked(
        self,
        accounts: dict[str, ICloudAccount],
        active_id: str,
    ) -> None:
        write_private_json(
            self.registry_file,
            self._serialize_state(accounts, active_id),
        )

    def require(self, account_id: str) -> ICloudAccount:
        with self._lock:
            account = self._accounts.get(account_id)
            if account is None:
                raise ApiError(404, "iCloud account was not found", "account_not_found")
            return account

    def resolve_id(self, requested_id: str | None = None) -> str:
        with self._lock:
            account_id = str(requested_id or self._active_id).strip()
            if account_id not in self._accounts:
                raise ApiError(404, "iCloud account was not found", "account_not_found")
            return account_id

    def active_id(self) -> str:
        with self._lock:
            return self._active_id

    def is_active(self, account_id: str) -> bool:
        with self._lock:
            return account_id == self._active_id

    def _config_for_account(self, account: ICloudAccount) -> WebConfig:
        if account.id == "default":
            return replace(self.base_config, region=account.region)
        self._ensure_accounts_root()
        account_dir = self.accounts_dir / account.id
        if self._is_linked_directory(account_dir):
            raise RuntimeError("Refusing to use a linked account directory")
        return WebConfig.from_data_dir(account_dir, account.region)

    def config_for(self, account_id: str) -> WebConfig:
        return self._config_for_account(self.require(account_id))

    def active_config(self) -> WebConfig:
        return self.config_for(self.resolve_id())

    def _summary(self, account: ICloudAccount) -> dict[str, Any]:
        config = self._config_for_account(account)
        return {
            "id": account.id,
            "label": account.label,
            "region": account.region,
            "appleId": mask_account(account.apple_id) if account.apple_id else "",
            "displayName": account.display_name,
            "configured": _cookie_status(config, account.region)["configured"],
            "protected": account.id == "default",
        }

    def snapshot(self, selected_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            active_id = self.resolve_id(selected_id)
            accounts = list(self._accounts.values())
        return {
            "activeId": active_id,
            "maxAccounts": MAX_ICLOUD_ACCOUNTS,
            "accounts": [self._summary(account) for account in accounts],
        }

    def create(self, label: str, region: str) -> ICloudAccount:
        with self._lock:
            if len(self._accounts) >= MAX_ICLOUD_ACCOUNTS:
                raise ApiError(
                    409,
                    f"At most {MAX_ICLOUD_ACCOUNTS} iCloud accounts are supported",
                    "account_limit_reached",
                )
            account_id = secrets.token_hex(8)
            while account_id in self._accounts:
                account_id = secrets.token_hex(8)
            account = ICloudAccount(
                id=account_id,
                label=label,
                region=_validate_region(region),
                created_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            )
            config = self._config_for_account(account)
            candidate_accounts = dict(self._accounts)
            candidate_accounts[account.id] = account
            try:
                secure_private_directory(config.data_dir)
                conn = connect_db(str(config.db_file))
                conn.close()
                self._persist_state_locked(candidate_accounts, account.id)
            except Exception:
                if config.data_dir.exists():
                    try:
                        shutil.rmtree(config.data_dir, ignore_errors=False)
                    except OSError:
                        LOGGER.exception(
                            "Could not clean up failed iCloud account creation"
                        )
                raise
            self._accounts = candidate_accounts
            self._active_id = account.id
            return account

    def update(
        self,
        account_id: str,
        *,
        label: str | None = None,
        region: str | None = None,
        apple_id: str | None = None,
        display_name: str | None = None,
    ) -> ICloudAccount:
        with self._lock:
            current = self.require(account_id)
            updated = replace(
                current,
                label=current.label if label is None else label,
                region=current.region if region is None else _validate_region(region),
                apple_id=current.apple_id if apple_id is None else apple_id.strip()[:320],
                display_name=(
                    current.display_name
                    if display_name is None
                    else display_name.strip()[:160]
                ),
            )
            candidate_accounts = dict(self._accounts)
            candidate_accounts[account_id] = updated
            self._persist_state_locked(candidate_accounts, self._active_id)
            self._accounts = candidate_accounts
            return updated

    def activate(self, account_id: str) -> ICloudAccount:
        with self._lock:
            account = self.require(account_id)
            if account.id == self._active_id:
                return account
            self._persist_state_locked(self._accounts, account.id)
            self._active_id = account.id
            return account

    def delete(self, account_id: str) -> tuple[ICloudAccount, bool]:
        with self._lock:
            account = self.require(account_id)
            if account.id == "default":
                raise ApiError(
                    409,
                    "The primary account preserves legacy data and cannot be deleted",
                    "protected_account",
                )
            was_active = self._active_id == account.id
            next_active_id = "default" if was_active else self._active_id
            candidate_accounts = dict(self._accounts)
            del candidate_accounts[account.id]
            self._ensure_accounts_root()
            account_dir = self.accounts_dir / account.id
            if account_dir.parent != self.accounts_dir:
                raise RuntimeError("Refusing to delete an unexpected account directory")
            if self._is_linked_directory(account_dir):
                raise RuntimeError("Refusing to delete a linked account directory")

            tombstone = None
            if account_dir.exists():
                tombstone = self.accounts_dir / (
                    f".deleted-{account.id}-{secrets.token_hex(4)}"
                )
                account_dir.rename(tombstone)
            try:
                self._persist_state_locked(candidate_accounts, next_active_id)
            except Exception:
                if tombstone is not None and tombstone.exists():
                    tombstone.rename(account_dir)
                raise
            self._accounts = candidate_accounts
            self._active_id = next_active_id

        if tombstone is not None:
            try:
                shutil.rmtree(tombstone, ignore_errors=False)
            except OSError:
                LOGGER.warning(
                    "Deleted iCloud account data remains pending cleanup at %s",
                    tombstone,
                    exc_info=True,
                )
        return account, was_active


class _PinnedHostResolver(aiohttp.abc.AbstractResolver):
    def __init__(
        self,
        hostname: str,
        addresses: tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...],
    ) -> None:
        self._hostname = hostname
        self._addresses = addresses

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[aiohttp.abc.ResolveResult]:
        if host.rstrip(".").lower() != self._hostname:
            raise OSError("Remote image resolver host mismatch")
        results = []
        for address in self._addresses:
            address_family = (
                socket.AF_INET6
                if isinstance(address, ipaddress.IPv6Address)
                else socket.AF_INET
            )
            if family not in {socket.AF_UNSPEC, address_family}:
                continue
            results.append(
                aiohttp.abc.ResolveResult(
                    hostname=host,
                    host=str(address),
                    port=port,
                    family=address_family,
                    proto=socket.IPPROTO_TCP,
                    flags=socket.AI_NUMERICHOST,
                )
            )
        if not results:
            raise OSError("Remote image host has no compatible address")
        return results

    async def close(self) -> None:
        return None


CONFIG_KEY = web.AppKey("config", WebConfig)
ICLOUD_ACCOUNT_STORE_KEY = web.AppKey("icloud_account_store", ICloudAccountStore)
ALLOWED_HOSTS_KEY = web.AppKey("allowed_hosts", frozenset[str])


def _request_account_id(request: web.Request) -> str:
    requested_id = request.headers.get(ICLOUD_ACCOUNT_HEADER) or request.query.get(
        "account"
    )
    return request.app[ICLOUD_ACCOUNT_STORE_KEY].resolve_id(requested_id)


def _request_config(request: web.Request) -> WebConfig:
    return request.app[ICLOUD_ACCOUNT_STORE_KEY].config_for(
        _request_account_id(request)
    )


class InboxEventBroker:
    def __init__(
        self,
        *,
        enabled: bool,
        active_account_id: str = "default",
    ) -> None:
        self._enabled = enabled
        self._active_account_id = active_account_id
        self._subscribers: dict[asyncio.Queue[dict[str, object]], str] = {}
        self._status: dict[str, object] = {
            "type": "inbox_status",
            "status": "starting" if enabled else "disabled",
            "connected": False,
            "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "accountId": active_account_id,
        }

    def publish(self, event: dict[str, object]) -> None:
        payload = dict(event)
        account_id = str(payload.get("accountId") or self._active_account_id)
        payload["accountId"] = account_id
        if (
            payload.get("type") == "inbox_status"
            and account_id != self._active_account_id
        ):
            return
        if account_id == self._active_account_id and payload.get("type") == "inbox_status":
            self._status.update(payload)
            if event.get("status") in {
                "starting",
                "connecting",
                "connected",
                "unconfigured",
            }:
                self._status.pop("lastError", None)
                self._status.pop("retryIn", None)
        elif (
            account_id == self._active_account_id
            and payload.get("type") == "inbox_updated"
        ):
            self._status["lastSyncAt"] = event.get("at")

        for queue, subscriber_account_id in tuple(self._subscribers.items()):
            if subscriber_account_id != account_id:
                continue
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(dict(payload))

    def reset(self, account_id: str) -> None:
        previous_account_id = self._active_account_id
        if previous_account_id != account_id:
            self.publish(
                {
                    "type": "inbox_status",
                    "status": "inactive",
                    "connected": False,
                    "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "accountId": previous_account_id,
                }
            )
        self._active_account_id = account_id
        self._status = {
            "type": "inbox_status",
            "status": "starting" if self._enabled else "disabled",
            "connected": False,
            "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "accountId": account_id,
        }
        self.publish(dict(self._status))

    def snapshot(self, account_id: str | None = None) -> dict[str, object]:
        requested_id = account_id or self._active_account_id
        if requested_id != self._active_account_id:
            return {
                "type": "inbox_status",
                "status": "inactive",
                "connected": False,
                "accountId": requested_id,
            }
        return dict(self._status)

    def subscribe(
        self,
        account_id: str | None = None,
    ) -> asyncio.Queue[dict[str, object]]:
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=16)
        self._subscribers[queue] = account_id or self._active_account_id
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, object]]) -> None:
        self._subscribers.pop(queue, None)


INBOX_EVENT_BROKER_KEY = web.AppKey("inbox_event_broker", InboxEventBroker)
INBOX_PUSH_SERVICE_KEY = web.AppKey("inbox_push_service", InboxPushService | None)
ICLOUD_ACCOUNT_RUNTIME_LOCK_KEY = web.AppKey(
    "icloud_account_runtime_lock",
    asyncio.Lock,
)
REMOTE_IMAGE_FETCH_SEMAPHORE_KEY = web.AppKey(
    "remote_image_fetch_semaphore",
    asyncio.Semaphore,
)


def _validate_region(value: Any) -> str:
    region = str(value or "").strip().lower()
    if region not in VALID_REGIONS:
        raise ValueError("Region must be global or china")
    return region


def _json_ok(data: Any = None, status: int = 200) -> web.Response:
    return web.json_response({"ok": True, "data": data}, status=status)


def _json_error(status: int, message: str, code: str) -> web.Response:
    return web.json_response(
        {"ok": False, "error": {"message": message, "code": code}},
        status=status,
    )


def _set_security_headers(response: web.StreamResponse) -> web.StreamResponse:
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
        "frame-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=(), payment=()"
    )
    return response


@web.middleware
async def security_headers_middleware(request: web.Request, handler):
    response = await handler(request)
    response = _set_security_headers(response)
    if request.path == MESSAGE_VIEWER_PATH:
        response.headers["Content-Security-Policy"] = (
            MESSAGE_VIEWER_REMOTE_IMAGE_CSP
            if request.query.get("remote") == "1"
            else MESSAGE_VIEWER_CSP
        )
        response.headers["Cache-Control"] = "no-store"
    return response


@web.middleware
async def api_error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except ApiError as exc:
        return _json_error(exc.status, exc.message, exc.code)
    except web.HTTPException as exc:
        if request.path.startswith("/api/"):
            return _json_error(exc.status, exc.reason, "http_error")
        raise
    except (ValueError, TypeError) as exc:
        return _json_error(400, str(exc), "invalid_request")
    except Exception:
        LOGGER.exception("Unhandled web request failure")
        return _json_error(
            500, "Local service failed to process the request", "internal_error"
        )


@web.middleware
async def same_origin_middleware(request: web.Request, handler):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("Origin")
        expected = f"{request.scheme}://{request.host}"
        if origin and origin != expected:
            raise ApiError(403, "Cross-origin mutation rejected", "invalid_origin")
    return await handler(request)


def _host_without_port(value: str) -> str:
    normalized = value.strip().lower().rstrip(".")
    if normalized.startswith("[") and "]" in normalized:
        return normalized[1 : normalized.index("]")]
    if normalized.count(":") == 1:
        return normalized.rsplit(":", 1)[0]
    return normalized


@web.middleware
async def trusted_host_middleware(request: web.Request, handler):
    hostname = _host_without_port(request.host)
    if hostname not in request.app[ALLOWED_HOSTS_KEY]:
        raise ApiError(421, "Untrusted Host header", "invalid_host")
    return await handler(request)


async def _read_json(request: web.Request) -> dict[str, Any]:
    if request.content_type != "application/json":
        raise ApiError(
            415, "Content-Type must be application/json", "invalid_content_type"
        )
    try:
        payload = await request.json()
    except Exception as exc:
        raise ApiError(400, "Request body must be valid JSON", "invalid_json") from exc
    if not isinstance(payload, dict):
        raise ApiError(400, "Request body must be a JSON object", "invalid_json")
    return payload


def _required_text(
    payload: dict[str, Any], key: str, *, label: str, max_length: int = 1024
) -> str:
    value = str(payload.get(key) or "").strip()
    if not value:
        raise ApiError(400, f"{label} is required", "missing_field")
    if len(value) > max_length:
        raise ApiError(400, f"{label} is too long", "invalid_field")
    return value


def _bounded_int(
    value: Any, *, label: str, minimum: int, maximum: int, default: int
) -> int:
    if value in (None, ""):
        return default
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, f"{label} must be an integer", "invalid_field") from exc
    if not minimum <= result <= maximum:
        raise ApiError(
            400,
            f"{label} must be between {minimum} and {maximum}",
            "invalid_field",
        )
    return result


def _optional_text(
    payload: dict[str, Any], key: str, *, label: str, max_length: int
) -> str:
    value = payload.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ApiError(400, f"{label} must be text", "invalid_field")
    value = value.strip()
    if len(value) > max_length:
        raise ApiError(400, f"{label} is too long", "invalid_field")
    return value


def _recipient_addresses(
    value: Any, *, label: str, required: bool = False
) -> list[str]:
    if value in (None, "", []):
        if required:
            raise ApiError(400, f"{label} is required", "missing_field")
        return []
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        values = value
    else:
        raise ApiError(400, f"{label} must be text or a list", "invalid_field")

    parsed = getaddresses(values)
    addresses: list[str] = []
    seen: set[str] = set()
    for _, address in parsed:
        normalized = address.strip()
        if not SMTP_ADDRESS_RE.fullmatch(normalized):
            raise ApiError(
                400, f"{label} contains an invalid email address", "invalid_recipient"
            )
        key = normalized.casefold()
        if key not in seen:
            seen.add(key)
            addresses.append(normalized)
    if required and not addresses:
        raise ApiError(400, f"{label} is required", "missing_field")
    return addresses


def _region_from(payload: dict[str, Any], config: WebConfig) -> str:
    try:
        return _validate_region(payload.get("region", config.region))
    except ValueError as exc:
        raise ApiError(400, str(exc), "invalid_region") from exc


def _cookie_status(config: WebConfig, region: str) -> dict[str, Any]:
    if not config.cookie_file.exists():
        return {"configured": False, "authorized": False, "updatedAt": None}
    try:
        cookie, _ = load_cookie_context(str(config.cookie_file), region)
    except (OSError, UnicodeError, ValueError):
        cookie = ""
    updated_at = datetime.datetime.fromtimestamp(
        config.cookie_file.stat().st_mtime, tz=datetime.timezone.utc
    ).isoformat()
    return {
        "configured": bool(cookie),
        "authorized": "X-APPLE-WEBAUTH-USER" in cookie,
        "updatedAt": updated_at,
    }


def _inbox_config_summary(config: WebConfig) -> dict[str, Any]:
    if not config.inbox_config_file.exists():
        return {"configured": False}
    try:
        inbox_config = load_config(str(config.inbox_config_file))
    except (OSError, KeyError, TypeError, UnicodeError, ValueError):
        return {"configured": False, "invalid": True}
    return {
        "configured": True,
        "host": inbox_config.host,
        "port": inbox_config.port,
        "account": mask_account(inbox_config.username),
        "folder": inbox_config.folder,
        "sentFolder": inbox_config.sent_folder,
        "junkFolder": inbox_config.junk_folder,
        "trashFolder": inbox_config.trash_folder,
        "useSsl": inbox_config.use_ssl,
    }


def _smtp_config_summary(config: WebConfig) -> dict[str, Any]:
    if not config.smtp_config_file.exists():
        return {"configured": False}
    try:
        smtp_config = load_smtp_config(config.smtp_config_file)
    except (OSError, KeyError, TypeError, UnicodeError, ValueError):
        return {"configured": False, "invalid": True}
    return {
        "configured": True,
        "host": smtp_config.host,
        "port": smtp_config.port,
        "account": mask_account(smtp_config.username),
        "security": smtp_config.security,
    }


def _status_snapshot(config: WebConfig) -> dict[str, Any]:
    conn = connect_db(str(config.db_file))
    try:
        state_counts = {state: 0 for state in ADDRESS_STATES}
        for row in conn.execute(
            "SELECT state, COUNT(*) AS count FROM addresses GROUP BY state"
        ).fetchall():
            state_counts[row["state"]] = row["count"]
        counts = {
            "addresses": sum(state_counts.values()),
            **state_counts,
            "messages": conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "codes": conn.execute(
                "SELECT COUNT(*) FROM messages WHERE code IS NOT NULL AND code != ''"
            ).fetchone()[0],
        }
    finally:
        conn.close()
    return {
        "region": config.region,
        "cookie": _cookie_status(config, config.region),
        "inbox": _inbox_config_summary(config),
        "smtp": _smtp_config_summary(config),
        "counts": counts,
    }


def _ensure_db(config: WebConfig) -> None:
    conn = connect_db(str(config.db_file))
    conn.close()


async def handle_index(request: web.Request) -> web.StreamResponse:
    response = web.FileResponse(STATIC_DIR / "index.html")
    response.headers["Cache-Control"] = "no-cache"
    return response


async def handle_health(request: web.Request) -> web.Response:
    return _json_ok({"status": "ready"})


async def handle_status(request: web.Request) -> web.Response:
    account_id = _request_account_id(request)
    config = _request_config(request)
    snapshot = await asyncio.to_thread(_status_snapshot, config)
    store = request.app[ICLOUD_ACCOUNT_STORE_KEY]
    snapshot["accounts"] = await asyncio.to_thread(store.snapshot, account_id)
    snapshot["inboxPush"] = request.app[INBOX_EVENT_BROKER_KEY].snapshot(account_id)
    return _json_ok(snapshot)


def _sse_frame(event: dict[str, object]) -> bytes:
    event_name = str(event.get("type") or "message")
    payload = json.dumps(event, ensure_ascii=True, separators=(",", ":"))
    return f"event: {event_name}\ndata: {payload}\n\n".encode("utf-8")


async def handle_events(request: web.Request) -> web.StreamResponse:
    account_id = _request_account_id(request)
    broker = request.app[INBOX_EVENT_BROKER_KEY]
    queue = broker.subscribe(account_id)
    try:
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        _set_security_headers(response)
        await response.prepare(request)
        await response.write(b"retry: 3000\n\n")
        await response.write(_sse_frame(broker.snapshot(account_id)))
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=15.0)
            except TimeoutError:
                await response.write(b": keepalive\n\n")
                continue
            await response.write(_sse_frame(event))
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        broker.unsubscribe(queue)
    return response


def _read_addresses(config: WebConfig, state: str | None, limit: int) -> list[dict]:
    conn = connect_db(str(config.db_file))
    try:
        return [dict(row) for row in list_addresses(conn, state=state, limit=limit)]
    finally:
        conn.close()


async def handle_addresses(request: web.Request) -> web.Response:
    state = request.query.get("state") or None
    if state and state not in ADDRESS_STATES:
        raise ApiError(400, "Unsupported address state", "invalid_state")
    limit = _bounded_int(
        request.query.get("limit"),
        label="Limit",
        minimum=1,
        maximum=MAX_LIST_LIMIT,
        default=200,
    )
    items = await asyncio.to_thread(
        _read_addresses, _request_config(request), state, limit
    )
    return _json_ok({"items": items, "total": len(items)})


def _mark_address(config: WebConfig, email: str, state: str) -> None:
    conn = connect_db(str(config.db_file))
    try:
        mark_address(conn, email, state)
    finally:
        conn.close()


async def handle_address_state(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    email = _required_text(payload, "email", label="Email", max_length=320)
    if "@" not in email:
        raise ApiError(400, "Email is invalid", "invalid_email")
    state = _required_text(payload, "state", label="State", max_length=16)
    if state not in ADDRESS_STATES:
        raise ApiError(400, "Unsupported address state", "invalid_state")
    await asyncio.to_thread(_mark_address, _request_config(request), email, state)
    return _json_ok({"email": email, "state": state})


def _update_local_address_label(
    config: WebConfig,
    email: str,
    label: str,
    *,
    locally_overridden: bool = True,
) -> dict | None:
    conn = connect_db(str(config.db_file))
    try:
        if not update_address_label(
            conn,
            email,
            label,
            locally_overridden=locally_overridden,
        ):
            return None
        row = get_address(conn, email)
        return dict(row) if row else None
    finally:
        conn.close()


async def handle_address_label(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    email = _required_text(payload, "email", label="Email", max_length=320)
    if "@" not in email:
        raise ApiError(400, "Email is invalid", "invalid_email")
    if "label" not in payload:
        raise ApiError(400, "Label is required", "missing_field")
    label = _optional_text(payload, "label", label="Label", max_length=160)
    row = await asyncio.to_thread(
        _update_local_address_label,
        _request_config(request),
        email,
        label,
    )
    if not row:
        raise ApiError(404, "Address was not found", "address_not_found")
    return _json_ok(row)


async def handle_icloud_address_label(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    config = _request_config(request)
    email = _required_text(payload, "email", label="Email", max_length=320)
    if "@" not in email:
        raise ApiError(400, "Email is invalid", "invalid_email")
    label = _required_text(payload, "label", label="Label", max_length=160)
    region = _region_from(payload, config)

    local = await asyncio.to_thread(_read_address, config, email)
    if not local:
        raise ApiError(404, "Address was not found", "address_not_found")
    if not config.cookie_file.exists():
        raise ApiError(409, "Configure the iCloud cookie first", "cookie_missing")
    cookie, maildomain_host = load_cookie_context(str(config.cookie_file), region)
    if not cookie:
        raise ApiError(409, "The saved iCloud cookie is empty", "cookie_missing")

    async with HideMyEmail(
        cookies=cookie, region=region, maildomain_host=maildomain_host
    ) as hme:
        listed = await hme.list_email()
        error = _icloud_error(listed, "find the iCloud address")
        if error:
            raise ApiError(502, error, "icloud_label_update_failed")
        rows = listed.get("result", {}).get("hmeEmails", [])
        cloud_row = next((row for row in rows if row.get("hme") == email), None)
        if not cloud_row:
            raise ApiError(
                404,
                "Address was not found in iCloud",
                "icloud_address_not_found",
            )
        anonymous_id = cloud_row.get("anonymousId")
        if not anonymous_id:
            raise ApiError(
                502,
                "iCloud did not return an address identifier",
                "icloud_label_update_failed",
            )

        updated = await hme.update_email_metadata(anonymous_id, label)
        error = _icloud_error(updated, f"update the label for {email}")
        if error:
            raise ApiError(502, error, "icloud_label_update_failed")

        verified = await hme.list_email()
        error = _icloud_error(verified, "verify the iCloud label update")
        if error:
            raise ApiError(502, error, "icloud_label_verification_failed")
        verified_rows = verified.get("result", {}).get("hmeEmails", [])
        verified_row = next(
            (row for row in verified_rows if row.get("hme") == email), None
        )
        if not verified_row or verified_row.get("label") != label:
            raise ApiError(
                502,
                "iCloud did not confirm the updated label",
                "icloud_label_verification_failed",
            )

    row = await asyncio.to_thread(
        _update_local_address_label,
        config,
        email,
        label,
        locally_overridden=False,
    )
    if not row:
        raise ApiError(404, "Address was not found", "address_not_found")
    return _json_ok(row | {"scope": "icloud", "cloudUpdated": True})


def _read_address(config: WebConfig, email: str) -> dict | None:
    conn = connect_db(str(config.db_file))
    try:
        row = get_address(conn, email)
        return dict(row) if row else None
    finally:
        conn.close()


def _delete_local_address(config: WebConfig, email: str) -> bool:
    conn = connect_db(str(config.db_file))
    try:
        return delete_address(conn, email)
    finally:
        conn.close()


async def handle_address_delete(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    config = _request_config(request)
    email = _required_text(payload, "email", label="Email", max_length=320)
    if "@" not in email:
        raise ApiError(400, "Email is invalid", "invalid_email")
    region = _region_from(payload, config)

    local = await asyncio.to_thread(_read_address, config, email)
    if not local:
        raise ApiError(404, "Address was not found", "address_not_found")
    if local["state"] != "trash":
        raise ApiError(
            409, "Only trashed addresses can be deleted", "address_not_trashed"
        )

    cloud_source = local["source"] in {"icloud", "generated"}
    cloud_deleted = False
    deactivated = False
    if cloud_source:
        if not config.cookie_file.exists():
            raise ApiError(409, "Configure the iCloud cookie first", "cookie_missing")
        cookie, maildomain_host = load_cookie_context(str(config.cookie_file), region)
        if not cookie:
            raise ApiError(409, "The saved iCloud cookie is empty", "cookie_missing")

        async with HideMyEmail(
            cookies=cookie, region=region, maildomain_host=maildomain_host
        ) as hme:
            listed = await hme.list_email()
            error = _icloud_error(listed, "find the iCloud address")
            if error:
                raise ApiError(502, error, "icloud_delete_failed")
            rows = listed.get("result", {}).get("hmeEmails", [])
            cloud_row = next((row for row in rows if row.get("hme") == email), None)
            if cloud_row:
                anonymous_id = cloud_row.get("anonymousId")
                if not anonymous_id:
                    raise ApiError(
                        502,
                        "iCloud did not return an address identifier",
                        "icloud_delete_failed",
                    )
                if cloud_row.get("isActive"):
                    result = await hme.deactivate_email(anonymous_id)
                    error = _icloud_error(result, f"deactivate {email}")
                    if error:
                        raise ApiError(502, error, "icloud_delete_failed")
                    deactivated = True
                result = await hme.delete_email(anonymous_id)
                error = _icloud_error(result, f"delete {email}")
                if error:
                    raise ApiError(502, error, "icloud_delete_failed")
                cloud_deleted = True

    deleted = await asyncio.to_thread(_delete_local_address, config, email)
    if not deleted:
        raise ApiError(404, "Address was not found", "address_not_found")
    return _json_ok(
        {
            "email": email,
            "scope": "icloud" if cloud_source else "local",
            "cloudDeleted": cloud_deleted,
            "deactivated": deactivated,
        }
    )


def _configured_mailbox_scope(
    config: WebConfig,
    box: str,
) -> tuple[str | None, tuple[str, ...]]:
    fallback_folder = None
    if box == "inbox":
        fallback_folder = DEFAULT_FOLDER
    elif box == "sent":
        fallback_folder = DEFAULT_SENT_FOLDER
    elif box == "junk":
        fallback_folder = DEFAULT_JUNK_FOLDER
    try:
        inbox_config = load_config(str(config.inbox_config_file))
    except (FileNotFoundError, OSError, KeyError, TypeError, UnicodeError, ValueError):
        return fallback_folder, ()
    inbox_key = inbox_config.account_key_for(inbox_config.folder)
    sent_key = (
        inbox_config.account_key_for(inbox_config.sent_folder)
        if inbox_config.sent_folder
        else None
    )
    junk_key = (
        inbox_config.account_key_for(inbox_config.junk_folder)
        if inbox_config.junk_folder
        else None
    )
    if box == "inbox":
        return inbox_config.folder, (inbox_key,)
    if box == "sent":
        if not inbox_config.sent_folder:
            return None, ()
        return inbox_config.sent_folder, (sent_key,)
    if box == "junk":
        if not inbox_config.junk_folder:
            return None, ()
        return inbox_config.junk_folder, (junk_key,)
    keys = tuple(
        account_key
        for account_key in (inbox_key, sent_key, junk_key)
        if account_key is not None
    )
    return None, keys


def _configured_mailbox_folder(config: WebConfig, box: str) -> str | None:
    folder, _account_keys = _configured_mailbox_scope(config, box)
    return folder


def _configured_account_keys(config: WebConfig) -> tuple[str, ...]:
    _folder, account_keys = _configured_mailbox_scope(config, "all")
    return account_keys


def _read_messages(
    config: WebConfig,
    only_codes: bool,
    limit: int,
    query: str,
    folder: str | None,
    account_keys: tuple[str, ...],
) -> list[dict]:
    conn = connect_db(str(config.db_file))
    try:
        return [
            dict(row)
            for row in list_messages(
                conn,
                only_codes=only_codes,
                limit=limit,
                query=query,
                folder=folder,
                account_keys=account_keys,
            )
        ]
    finally:
        conn.close()


async def handle_messages(request: web.Request) -> web.Response:
    only_codes = request.query.get("codes", "false").lower() in {"1", "true", "yes"}
    box = str(request.query.get("box") or ("inbox" if only_codes else "all")).lower()
    if box not in {"all", "inbox", "sent", "junk"}:
        raise ApiError(400, "Unsupported mailbox", "invalid_mailbox")
    query = str(request.query.get("q") or "").strip()
    if len(query) > 200:
        raise ApiError(400, "Message search is too long", "invalid_field")
    limit = _bounded_int(
        request.query.get("limit"),
        label="Limit",
        minimum=1,
        maximum=MAX_LIST_LIMIT,
        default=100,
    )
    config = _request_config(request)
    folder, account_keys = _configured_mailbox_scope(config, box)
    if box == "sent" and account_keys == ():
        raise ApiError(
            409,
            "Configure an IMAP sent folder before opening Sent",
            "sent_mailbox_disabled",
        )
    if box == "junk" and account_keys == ():
        raise ApiError(
            409,
            "Configure an IMAP junk folder before opening Junk",
            "junk_mailbox_disabled",
        )
    items = await asyncio.to_thread(
        _read_messages,
        config,
        only_codes,
        limit,
        query,
        folder,
        account_keys,
    )
    return _json_ok({"items": items, "total": len(items), "box": box, "folder": folder})


def _normalize_remote_image_url(value: Any) -> str | None:
    candidate = str(value or "").strip()
    if not candidate or len(candidate) > MAX_REMOTE_IMAGE_URL_LENGTH:
        return None
    if candidate.startswith("//"):
        candidate = f"https:{candidate}"
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
    ):
        return None
    try:
        hostname = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if not hostname:
        return None
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parsed.query, safe="!$&'()*+,-./:;=?@_%~")
    normalized = urlunsplit(("https", netloc, path, query, ""))
    return normalized if len(normalized) <= MAX_REMOTE_IMAGE_URL_LENGTH else None


def _small_image_dimension(value: str | None) -> bool:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(?:px)?\s*", value or "", re.I)
    return bool(match and float(match.group(1)) <= 1)


def _is_tracking_pixel_attributes(attributes: dict[str, str]) -> bool:
    width = attributes.get("width")
    height = attributes.get("height")
    style = attributes.get("style", "")
    if width is None:
        match = re.search(r"(?:^|;)\s*width\s*:\s*([^;]+)", style, re.I)
        width = match.group(1) if match else None
    if height is None:
        match = re.search(r"(?:^|;)\s*height\s*:\s*([^;]+)", style, re.I)
        height = match.group(1) if match else None
    return _small_image_dimension(width) and _small_image_dimension(height)


class _MessageImageSourceParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sources: set[str] = set()

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        attributes = {
            str(name).lower(): str(value or "") for name, value in attrs if name
        }
        background = _normalize_remote_image_url(attributes.get("background"))
        if background:
            self.sources.add(background)
        if tag.lower() != "img" or _is_tracking_pixel_attributes(attributes):
            return
        source = _normalize_remote_image_url(attributes.get("src"))
        if source:
            self.sources.add(source)

    def handle_startendtag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        self.handle_starttag(tag, attrs)


def _message_remote_image_sources(body_html: str) -> set[str]:
    parser = _MessageImageSourceParser()
    parser.feed(body_html)
    parser.close()
    return parser.sources


async def _resolve_public_image_host(
    hostname: str,
) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]:
    try:
        addresses = [ipaddress.ip_address(hostname)]
        literal_hostname = True
    except ValueError:
        literal_hostname = False
        if "." not in hostname or hostname.endswith(
            (".internal", ".lan", ".local", ".localhost")
        ):
            raise ApiError(
                403,
                "Remote image host is not public",
                "remote_image_forbidden",
            )
        try:
            records = await asyncio.to_thread(
                socket.getaddrinfo,
                hostname,
                443,
                socket.AF_UNSPEC,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
            )
        except OSError as exc:
            raise ApiError(
                502,
                "Remote image host could not be resolved",
                "remote_image_unavailable",
            ) from exc
        addresses = []
        for record in records:
            try:
                address = ipaddress.ip_address(str(record[4][0]).split("%", 1)[0])
            except ValueError:
                continue
            if address not in addresses:
                addresses.append(address)
    if not addresses:
        raise ApiError(
            502,
            "Remote image host has no usable address",
            "remote_image_unavailable",
        )

    def allowed_address(
        address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> bool:
        if address.is_global and not address.is_multicast:
            return True
        return not literal_hostname and any(
            address in network for network in REMOTE_IMAGE_FAKE_IP_NETWORKS
        )

    if any(not allowed_address(address) for address in addresses):
        raise ApiError(
            403,
            "Remote image host is not public",
            "remote_image_forbidden",
        )
    return tuple(addresses)


async def _fetch_remote_message_image_once(url: str) -> tuple[bytes, str]:
    parsed = urlsplit(url)
    hostname = str(parsed.hostname or "")
    addresses = await _resolve_public_image_host(hostname)
    resolver = _PinnedHostResolver(hostname, addresses)
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    connector = aiohttp.TCPConnector(
        resolver=resolver,
        use_dns_cache=False,
        force_close=True,
        ssl=ssl_context,
    )
    timeout = aiohttp.ClientTimeout(total=18, connect=8, sock_read=8)
    try:
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
            headers={
                "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif",
                "Accept-Encoding": "identity",
                "User-Agent": "IC-VeilMail/2.0 remote-image-proxy",
            },
        ) as session:
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    raise ApiError(
                        502,
                        f"Remote image returned HTTP {response.status}",
                        "remote_image_unavailable",
                    )
                content_type = (
                    response.headers.get("Content-Type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                )
                if content_type not in REMOTE_IMAGE_CONTENT_TYPES:
                    raise ApiError(
                        415,
                        "Remote resource is not a supported image",
                        "remote_image_type_unsupported",
                    )
                if (
                    response.content_length is not None
                    and response.content_length > MAX_REMOTE_IMAGE_BYTES
                ):
                    raise ApiError(
                        413,
                        "Remote image is too large",
                        "remote_image_too_large",
                    )
                body = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    body.extend(chunk)
                    if len(body) > MAX_REMOTE_IMAGE_BYTES:
                        raise ApiError(
                            413,
                            "Remote image is too large",
                            "remote_image_too_large",
                        )
                return bytes(body), content_type
    except ApiError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        raise ApiError(
            502,
            "Remote image could not be loaded",
            "remote_image_unavailable",
        ) from exc


async def _fetch_remote_message_image(url: str) -> tuple[bytes, str]:
    for attempt in range(2):
        try:
            return await _fetch_remote_message_image_once(url)
        except ApiError as exc:
            retryable = isinstance(
                exc.__cause__,
                (aiohttp.ClientError, asyncio.TimeoutError, OSError),
            )
            if attempt == 1 or not retryable:
                raise
            await asyncio.sleep(0.25)
    raise AssertionError("Remote image retry loop did not return")


def _read_message_detail(config: WebConfig, message_id: int) -> dict | None:
    conn = connect_db(str(config.db_file))
    try:
        row = get_message_detail(
            conn,
            message_id,
            account_keys=_configured_account_keys(config),
        )
        if row is None:
            return None
        item = dict(row)
        body_text = item.pop("body_text")
        body_html = item.pop("body_html")
        body_preview = item.pop("body_preview") or ""
        item["body"] = body_text if body_text is not None else body_preview
        item["body_html"] = body_html or ""
        item["body_complete"] = body_text is not None
        reply_recipient = resolve_hme_reply_recipient(
            conn,
            str(item.get("hme_address") or ""),
            str(item.get("sender") or ""),
            str(item.pop("reply_to") or ""),
        )
        item["reply_recipient"] = reply_recipient
        item["can_reply_via_hme"] = bool(
            item.get("folder") != _configured_mailbox_folder(config, "sent")
            and reply_recipient
            and SMTP_ADDRESS_RE.fullmatch(item.get("hme_address") or "")
        )
        item.pop("uid", None)
        item.pop("message_id_header", None)
        item.pop("references_header", None)
        return item
    finally:
        conn.close()


async def handle_message_detail(request: web.Request) -> web.Response:
    message_id = _bounded_int(
        request.match_info.get("message_id"),
        label="Message id",
        minimum=1,
        maximum=9_223_372_036_854_775_807,
        default=1,
    )
    item = await asyncio.to_thread(
        _read_message_detail,
        _request_config(request),
        message_id,
    )
    if item is None:
        raise ApiError(404, "Message was not found", "message_not_found")
    return _json_ok(item)


async def handle_message_image(request: web.Request) -> web.Response:
    message_id = _bounded_int(
        request.match_info.get("message_id"),
        label="Message id",
        minimum=1,
        maximum=9_223_372_036_854_775_807,
        default=1,
    )
    requested_url = str(request.query.get("url") or "")
    normalized_url = _normalize_remote_image_url(requested_url)
    if normalized_url is None:
        raise ApiError(400, "A valid HTTPS image URL is required", "invalid_image_url")
    item = await asyncio.to_thread(
        _read_message_detail,
        _request_config(request),
        message_id,
    )
    if item is None:
        raise ApiError(404, "Message was not found", "message_not_found")
    allowed_sources = _message_remote_image_sources(str(item.get("body_html") or ""))
    if normalized_url not in allowed_sources:
        raise ApiError(
            403,
            "Image URL is not allowed for this message",
            "remote_image_forbidden",
        )
    async with request.app[REMOTE_IMAGE_FETCH_SEMAPHORE_KEY]:
        body, content_type = await _fetch_remote_message_image(normalized_url)
    response = web.Response(body=body, content_type=content_type)
    response.headers["Cache-Control"] = "private, max-age=3600"
    response.headers["Content-Disposition"] = "inline"
    response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    return response


def _icloud_error(result: dict | None, action: str) -> str | None:
    if result and result.get("success"):
        return None
    if not result:
        return f"iCloud returned no data while trying to {action}"
    error = result.get("error")
    if isinstance(error, dict):
        reason = error.get("errorMessage") or error.get("message") or str(error)
    else:
        reason = result.get("reason") or error or "Unknown error"
    return f"Could not {action}: {reason}"


async def _generate_one(
    hme: HideMyEmail, semaphore: asyncio.Semaphore, label: str
) -> tuple[str | None, str | None]:
    async with semaphore:
        generated = await hme.generate_email()
        error = _icloud_error(generated, "generate an address")
        if error:
            return None, error
        email = generated.get("result", {}).get("hme")
        if not email:
            return None, "iCloud response did not include an address"
        reserved = await hme.reserve_email(email, label, DEFAULT_HME_NOTE)
        error = _icloud_error(reserved, f"reserve {email}")
        return (None, error) if error else (email, None)


def _persist_generated(config: WebConfig, emails: list[str], label: str) -> None:
    conn = connect_db(str(config.db_file))
    try:
        for email in emails:
            upsert_address(
                conn,
                email,
                label=label,
                state="unused",
                source="generated",
                note="Generated by hidemyemail web",
            )
    finally:
        conn.close()
    with config.output_file.open("a", encoding="utf-8") as output:
        output.write("\n".join(emails) + "\n")
    secure_private_file(config.output_file)


async def handle_generate(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    config = _request_config(request)
    label = _required_text(payload, "label", label="Label", max_length=160)
    count = _bounded_int(
        payload.get("count"),
        label="Count",
        minimum=1,
        maximum=MAX_GENERATION_COUNT,
        default=1,
    )
    region = _region_from(payload, config)
    if not config.cookie_file.exists():
        raise ApiError(409, "Configure the iCloud cookie first", "cookie_missing")
    cookie, maildomain_host = load_cookie_context(str(config.cookie_file), region)
    if not cookie:
        raise ApiError(409, "The saved iCloud cookie is empty", "cookie_missing")

    semaphore = asyncio.Semaphore(10)
    async with HideMyEmail(
        cookies=cookie, region=region, maildomain_host=maildomain_host
    ) as hme:
        results = await asyncio.gather(
            *(_generate_one(hme, semaphore, label) for _ in range(count))
        )

    emails = [email for email, _ in results if email]
    failures = [error for _, error in results if error]
    if not emails:
        raise ApiError(
            502,
            failures[0] if failures else "iCloud did not generate any addresses",
            "icloud_generation_failed",
        )
    await asyncio.to_thread(_persist_generated, config, emails, label)
    return _json_ok(
        {
            "emails": emails,
            "requested": count,
            "generated": len(emails),
            "failures": failures,
        }
    )


def _outbound_route_recipients(recipient: str, count: int) -> list[str]:
    local, domain = recipient.rsplit("@", 1)
    base_local = local.split("+", 1)[0]
    recipients = [
        f"{base_local}+veil-{secrets.token_hex(6)}@{domain}" for _ in range(count)
    ]
    if any(
        len(item) > 320 or not SMTP_ADDRESS_RE.fullmatch(item) for item in recipients
    ):
        raise ApiError(
            400,
            "The recipient address is too long for tagged aliases",
            "invalid_recipient",
        )
    return recipients


def _persist_generated_mail_routes(
    config: WebConfig,
    routes: list[HiddenMailSender],
    label: str,
) -> None:
    sent_config = None
    try:
        inbox_config = load_config(str(config.inbox_config_file))
        if inbox_config.sent_folder:
            sent_config = inbox_config.for_folder(inbox_config.sent_folder)
    except (OSError, UnicodeError, ValueError):
        pass

    conn = connect_db(str(config.db_file))
    try:
        for route in routes:
            upsert_address(
                conn,
                route.address,
                label=label,
                state="used",
                source="icloud",
                note="Created through iCloud outbound mail routing",
                force_state=True,
            )
            upsert_hme_outbound_route(
                conn,
                route.forward_to_address,
                route.reply_to_address,
                route.address,
                route.recipient_address,
                account_key=sent_config.account_key if sent_config else "",
                folder=sent_config.folder if sent_config else "",
            )
    finally:
        conn.close()

    with config.output_file.open("a", encoding="utf-8") as output:
        output.write("\n".join(dict.fromkeys(route.address for route in routes)) + "\n")
    secure_private_file(config.output_file)


async def handle_generate_mail_routes(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    config = _request_config(request)
    label = _required_text(payload, "label", label="Label", max_length=160)
    count = _bounded_int(
        payload.get("count"),
        label="Count",
        minimum=1,
        maximum=MAX_GENERATION_COUNT,
        default=1,
    )
    recipients = _recipient_addresses(
        payload.get("recipient"),
        label="Recipient",
        required=True,
    )
    if len(recipients) != 1:
        raise ApiError(
            400,
            "Mail-route generation requires exactly one base recipient",
            "hme_single_recipient",
        )
    tagged_recipients = _outbound_route_recipients(recipients[0], count)
    region = _region_from(payload, config)
    cookie = _load_icloud_mail_cookie(config, region)
    account_info = await _load_icloud_mail_account(config, region)
    try:
        results = await resolve_hidden_icloud_sender_results(
            cookie,
            region,
            account_info,
            recipients=tagged_recipients,
        )
    except ICloudMailError as exc:
        raise _icloud_mail_api_error(exc) from exc
    routes = [result.sender for result in results if result.sender is not None]
    errors = [result.error for result in results if result.error is not None]
    if not routes:
        if errors:
            raise _icloud_mail_api_error(errors[0])
        raise ApiError(
            502,
            "iCloud did not create any hidden-address routes",
            "icloud_hme_resolution_failed",
        )
    await asyncio.to_thread(_persist_generated_mail_routes, config, routes, label)
    failures = [str(error) for error in errors]
    return _json_ok(
        {
            "emails": list(dict.fromkeys(route.address for route in routes)),
            "routes": [
                {
                    "email": route.address,
                    "recipient": route.recipient_address,
                    "reusedExistingAddress": route.reused_existing,
                }
                for route in routes
            ],
            "requested": count,
            "generated": len(set(route.address.casefold() for route in routes)),
            "failures": failures,
        }
    )


def _persist_icloud_addresses(
    config: WebConfig,
    rows: list[dict],
    mail_routes: list[HiddenMailSender],
) -> tuple[int, int]:
    sent_config = None
    try:
        inbox_config = load_config(str(config.inbox_config_file))
        if inbox_config.sent_folder:
            sent_config = inbox_config.for_folder(inbox_config.sent_folder)
    except (OSError, UnicodeError, ValueError):
        pass
    conn = connect_db(str(config.db_file))
    try:
        count = 0
        routes_matched = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            email = row.get("hme")
            if not email:
                continue
            upsert_address(
                conn,
                email,
                label=row.get("label") or "",
                state="unused" if row.get("isActive") else "trash",
                source="icloud",
                note=f"iCloud active={row.get('isActive')}",
            )
            count += 1
        for route in mail_routes:
            try:
                routes_matched += upsert_hme_outbound_route(
                    conn,
                    route.forward_to_address,
                    route.reply_to_address,
                    route.address,
                    route.recipient_address,
                    account_key=sent_config.account_key if sent_config else "",
                    folder=sent_config.folder if sent_config else "",
                )
            except ValueError:
                continue
        return count, routes_matched
    finally:
        conn.close()


async def handle_icloud_sync(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    config = _request_config(request)
    region = _region_from(payload, config)
    if not config.cookie_file.exists():
        raise ApiError(409, "Configure the iCloud cookie first", "cookie_missing")
    cookie, maildomain_host = load_cookie_context(str(config.cookie_file), region)
    if not cookie:
        raise ApiError(409, "The saved iCloud cookie is empty", "cookie_missing")
    async with HideMyEmail(
        cookies=cookie, region=region, maildomain_host=maildomain_host
    ) as hme:
        result = await hme.list_email()
    error = _icloud_error(result, "list iCloud addresses")
    if error:
        raise ApiError(502, error, "icloud_sync_failed")
    rows = result.get("result", {}).get("hmeEmails", [])
    mail_routes: list[HiddenMailSender] = []
    mail_rows = [
        row
        for row in rows
        if isinstance(row, dict)
        and str(row.get("origin") or "").upper() == "MAIL"
        and row.get("recipientMailId")
        and row.get("hme")
    ]
    if mail_rows:
        account_info = await _fetch_icloud_account_info(config, region)
        if isinstance(account_info, dict) and not account_info.get("error"):
            expected_routes = {
                (
                    str(row["recipientMailId"]).casefold(),
                    str(row["hme"]).casefold(),
                )
                for row in mail_rows
            }
            try:
                resolved_routes = await resolve_hidden_icloud_senders(
                    cookie,
                    region,
                    account_info,
                    recipients=[str(row["recipientMailId"]) for row in mail_rows],
                )
            except ICloudMailError:
                resolved_routes = []
            mail_routes.extend(
                route
                for route in resolved_routes
                if (
                    route.recipient_address.casefold(),
                    route.address.casefold(),
                )
                in expected_routes
            )
    count, routes_matched = await asyncio.to_thread(
        _persist_icloud_addresses,
        config,
        rows,
        mail_routes,
    )
    return _json_ok(
        {
            "synced": count,
            "sentRoutesMatched": routes_matched,
        }
    )


def _account_payload(
    store: ICloudAccountStore,
    account_id: str,
    *,
    selected_id: str | None = None,
) -> dict[str, Any]:
    snapshot = store.snapshot(selected_id)
    snapshot["account"] = next(
        account for account in snapshot["accounts"] if account["id"] == account_id
    )
    return snapshot


def _reconfigure_account_runtime(
    app: web.Application,
    config: WebConfig,
    account_id: str,
) -> None:
    push_service = app[INBOX_PUSH_SERVICE_KEY]
    if push_service is not None:
        push_service.reconfigure(
            config.inbox_config_file,
            config.db_file,
            event_scope=account_id,
        )
    app[INBOX_EVENT_BROKER_KEY].reset(account_id)


async def _fetch_icloud_account_info(
    config: WebConfig,
    region: str,
) -> dict[str, Any]:
    for attempt in range(len(ICLOUD_ACCOUNT_RETRY_DELAYS) + 1):
        try:
            return await fetch_account_info(str(config.cookie_file), region)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if attempt == len(ICLOUD_ACCOUNT_RETRY_DELAYS):
                raise ApiError(
                    502,
                    "无法连接 iCloud，请检查网络后重试",
                    "icloud_account_unavailable",
                ) from exc
            await asyncio.sleep(ICLOUD_ACCOUNT_RETRY_DELAYS[attempt])
        except OSError as exc:
            raise ApiError(
                409,
                "无法读取已保存的 iCloud Cookie",
                "cookie_unreadable",
            ) from exc
    raise AssertionError("iCloud account retry loop did not return")


async def handle_accounts_get(request: web.Request) -> web.Response:
    store = request.app[ICLOUD_ACCOUNT_STORE_KEY]
    return _json_ok(await asyncio.to_thread(store.snapshot, _request_account_id(request)))


async def handle_accounts_create(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    label = _required_text(payload, "label", label="Account label", max_length=80)
    try:
        region = _validate_region(payload.get("region", "global"))
    except ValueError as exc:
        raise ApiError(400, str(exc), "invalid_region") from exc
    store = request.app[ICLOUD_ACCOUNT_STORE_KEY]
    async with request.app[ICLOUD_ACCOUNT_RUNTIME_LOCK_KEY]:
        previous_id = store.active_id()
        previous_config = store.config_for(previous_id)
        account = await asyncio.to_thread(store.create, label, region)
        try:
            _reconfigure_account_runtime(
                request.app,
                store.config_for(account.id),
                account.id,
            )
        except Exception:
            try:
                await asyncio.to_thread(store.activate, previous_id)
                await asyncio.to_thread(store.delete, account.id)
                _reconfigure_account_runtime(
                    request.app,
                    previous_config,
                    previous_id,
                )
            except Exception:
                LOGGER.exception("Could not roll back failed iCloud account creation")
            raise
    return _json_ok(
        _account_payload(store, account.id, selected_id=account.id),
        status=201,
    )


async def handle_account_update(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    account_id = request.match_info["account_id"]
    label = None
    region = None
    if "label" in payload:
        label = _required_text(payload, "label", label="Account label", max_length=80)
    if "region" in payload:
        try:
            region = _validate_region(payload["region"])
        except ValueError as exc:
            raise ApiError(400, str(exc), "invalid_region") from exc
    if label is None and region is None:
        raise ApiError(400, "No account changes were provided", "missing_field")
    store = request.app[ICLOUD_ACCOUNT_STORE_KEY]
    account = await asyncio.to_thread(
        store.update,
        account_id,
        label=label,
        region=region,
    )
    return _json_ok(
        _account_payload(
            store,
            account.id,
            selected_id=_request_account_id(request),
        )
    )


async def handle_account_activate(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    account_id = _required_text(payload, "id", label="Account id", max_length=64)
    store = request.app[ICLOUD_ACCOUNT_STORE_KEY]
    async with request.app[ICLOUD_ACCOUNT_RUNTIME_LOCK_KEY]:
        previous_id = store.active_id()
        previous_config = store.config_for(previous_id)
        account = await asyncio.to_thread(store.activate, account_id)
        try:
            _reconfigure_account_runtime(
                request.app,
                store.config_for(account.id),
                account.id,
            )
        except Exception:
            try:
                await asyncio.to_thread(store.activate, previous_id)
                _reconfigure_account_runtime(
                    request.app,
                    previous_config,
                    previous_id,
                )
            except Exception:
                LOGGER.exception("Could not roll back failed iCloud account switch")
            raise
    return _json_ok(_account_payload(store, account.id, selected_id=account.id))


async def handle_account_delete(request: web.Request) -> web.Response:
    account_id = request.match_info["account_id"]
    store = request.app[ICLOUD_ACCOUNT_STORE_KEY]
    async with request.app[ICLOUD_ACCOUNT_RUNTIME_LOCK_KEY]:
        account = store.require(account_id)
        was_active = store.is_active(account.id)
        previous_config = store.config_for(account.id)
        if was_active:
            _reconfigure_account_runtime(
                request.app,
                store.config_for("default"),
                "default",
            )
        try:
            account, was_active = await asyncio.to_thread(store.delete, account_id)
        except Exception:
            if was_active:
                _reconfigure_account_runtime(
                    request.app,
                    previous_config,
                    account.id,
                )
            raise
    snapshot = store.snapshot()
    snapshot["deletedId"] = account.id
    return _json_ok(snapshot)


async def handle_account_check(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    account_id = _request_account_id(request)
    config = _request_config(request)
    region = _region_from(payload, config)
    if not config.cookie_file.exists():
        raise ApiError(409, "Configure the iCloud cookie first", "cookie_missing")
    account = await _fetch_icloud_account_info(config, region)
    if "error" in account:
        raise ApiError(502, account["error"], "account_check_failed")
    ds_info = account.get("dsInfo", {})
    full_name = ds_info.get("fullName") or " ".join(
        part for part in [ds_info.get("firstName"), ds_info.get("lastName")] if part
    )
    await asyncio.to_thread(
        request.app[ICLOUD_ACCOUNT_STORE_KEY].update,
        account_id,
        region=region,
        apple_id=str(ds_info.get("appleId") or ""),
        display_name=full_name,
    )
    return _json_ok(
        {
            "appleId": ds_info.get("appleId") or "",
            "name": full_name,
            "available": bool(ds_info.get("isHideMyEmailFeatureAvailable")),
            "partition": account.get("userPartition"),
            "maildomain": account.get("detectedMaildomainHost") or "",
            "region": region,
        }
    )


async def handle_cookie_save(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    account_id = _request_account_id(request)
    config = _request_config(request)
    region = _region_from(payload, config)
    content = _required_text(
        payload, "content", label="Cookie content", max_length=2_000_000
    )
    cookie, maildomain_host = parse_cookie_context(content, region)
    if not cookie:
        raise ApiError(
            400, "Could not find a cookie in the pasted content", "invalid_cookie"
        )
    write_captured_cookie(
        str(config.cookie_file), cookie, region, "manual-web-entry", maildomain_host
    )
    await asyncio.to_thread(
        request.app[ICLOUD_ACCOUNT_STORE_KEY].update,
        account_id,
        region=region,
    )
    return _json_ok(_cookie_status(config, region))


async def handle_cookie_capture(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    account_id = _request_account_id(request)
    config = _request_config(request)
    region = _region_from(payload, config)
    captured = await _capture_cookie(
        str(config.cookie_file),
        region,
        config.data_dir / ".cookie-browser-profile",
        show_account=False,
    )
    if not captured:
        raise ApiError(
            501,
            "Browser capture is unavailable. Install the capture extra or paste the cookie manually.",
            "capture_unavailable",
        )
    await asyncio.to_thread(
        request.app[ICLOUD_ACCOUNT_STORE_KEY].update,
        account_id,
        region=region,
    )
    return _json_ok(_cookie_status(config, region))


async def handle_inbox_config_get(request: web.Request) -> web.Response:
    return _json_ok(_inbox_config_summary(_request_config(request)))


async def handle_inbox_config_put(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    account_id = _request_account_id(request)
    config = _request_config(request)
    host = _required_text(payload, "host", label="IMAP host", max_length=255)
    port = _bounded_int(
        payload.get("port"),
        label="IMAP port",
        minimum=1,
        maximum=65535,
        default=993,
    )
    username = str(payload.get("username") or "").strip()
    existing_config = None
    if config.inbox_config_file.exists():
        try:
            existing_config = load_config(str(config.inbox_config_file))
        except (OSError, KeyError, TypeError, UnicodeError, ValueError):
            existing_config = None
    if not username and existing_config:
        username = existing_config.username
    if not username:
        raise ApiError(400, "IMAP username is required", "missing_field")
    if len(username) > 320:
        raise ApiError(400, "IMAP username is too long", "invalid_field")
    password = str(payload.get("password") or "")
    identity_unchanged = bool(
        existing_config
        and host.casefold() == existing_config.host.casefold()
        and username.casefold() == existing_config.username.casefold()
    )
    if not password and identity_unchanged:
        password = existing_config.password
    if not password:
        raise ApiError(400, "IMAP password is required", "missing_field")
    if len(password) > 4096:
        raise ApiError(400, "IMAP password is too long", "invalid_field")
    folder = str(payload.get("folder") or "INBOX").strip() or "INBOX"
    if len(folder) > 255 or any(character in folder for character in "\r\n\x00"):
        raise ApiError(400, "IMAP folder is too long", "invalid_field")
    trash_folder = str(
        payload.get("trashFolder")
        or (existing_config.trash_folder if existing_config else "Deleted Messages")
    ).strip()
    if not trash_folder:
        raise ApiError(400, "IMAP trash folder is required", "missing_field")
    if len(trash_folder) > 255 or any(
        character in trash_folder for character in "\r\n\x00"
    ):
        raise ApiError(400, "IMAP trash folder is invalid", "invalid_field")
    if "sentFolder" in payload:
        raw_sent_folder = payload.get("sentFolder")
        if not isinstance(raw_sent_folder, str):
            raise ApiError(400, "IMAP sent folder is invalid", "invalid_field")
        sent_folder = raw_sent_folder.strip()
    elif existing_config:
        sent_folder = existing_config.sent_folder
    else:
        sent_folder = default_sent_folder_for_host(host)
    if len(sent_folder) > 255 or any(
        character in sent_folder for character in "\r\n\x00"
    ):
        raise ApiError(400, "IMAP sent folder is invalid", "invalid_field")
    if sent_folder and sent_folder.casefold() == folder.casefold():
        raise ApiError(
            400,
            "IMAP inbox and sent folders must be different",
            "invalid_field",
        )
    if "junkFolder" in payload:
        raw_junk_folder = payload.get("junkFolder")
        if not isinstance(raw_junk_folder, str):
            raise ApiError(400, "IMAP junk folder is invalid", "invalid_field")
        junk_folder = raw_junk_folder.strip()
    elif existing_config:
        junk_folder = existing_config.junk_folder
    else:
        junk_folder = default_junk_folder_for_host(host)
    if len(junk_folder) > 255 or any(
        character in junk_folder for character in "\r\n\x00"
    ):
        raise ApiError(400, "IMAP junk folder is invalid", "invalid_field")
    if junk_folder and any(
        junk_folder.casefold() == other_folder.casefold()
        for other_folder in (folder, sent_folder, trash_folder)
        if other_folder
    ):
        raise ApiError(
            400,
            "IMAP junk folder must be different from inbox, sent, and trash folders",
            "invalid_field",
        )
    use_ssl = payload.get("useSsl", True)
    if not isinstance(use_ssl, bool):
        raise ApiError(400, "useSsl must be a boolean", "invalid_field")
    inbox_config = InboxConfig(
        host=host,
        port=port,
        username=username,
        password=password,
        folder=folder,
        trash_folder=trash_folder,
        use_ssl=use_ssl,
        sent_folder=sent_folder,
        junk_folder=junk_folder,
    )
    async with request.app[ICLOUD_ACCOUNT_RUNTIME_LOCK_KEY]:
        store = request.app[ICLOUD_ACCOUNT_STORE_KEY]
        store.require(account_id)
        await asyncio.to_thread(save_config, inbox_config, str(config.inbox_config_file))
        await asyncio.to_thread(_ensure_db, config)
        if store.is_active(account_id):
            _reconfigure_account_runtime(request.app, config, account_id)
    return _json_ok(_inbox_config_summary(config))


def _load_inbox_or_error(config: WebConfig) -> InboxConfig:
    try:
        return load_config(str(config.inbox_config_file))
    except FileNotFoundError as exc:
        raise ApiError(409, str(exc), "inbox_not_configured") from exc
    except (OSError, KeyError, TypeError, UnicodeError, ValueError) as exc:
        raise ApiError(
            409,
            "The saved IMAP configuration is invalid. Save it again before continuing.",
            "inbox_invalid",
        ) from exc


def _external_error_detail(exc: Exception, *secrets: str) -> str:
    detail = str(exc).strip() or type(exc).__name__
    for secret in secrets:
        if secret:
            detail = detail.replace(secret, "***")
    return detail[:500]


def _message_operation_api_error(exc: Exception, inbox_config: InboxConfig) -> ApiError:
    if isinstance(exc, MessageNotFoundError):
        return ApiError(404, str(exc), "message_not_found")
    if isinstance(exc, StaleMessageReferenceError):
        return ApiError(409, str(exc), "message_reference_stale")
    if isinstance(exc, MessageOperationInProgressError):
        return ApiError(409, str(exc), "message_operation_in_progress")
    if isinstance(exc, MessageOperationConflictError):
        return ApiError(409, str(exc), "message_operation_conflict")
    if isinstance(exc, MessageOperationUnknownError):
        return ApiError(409, str(exc), "message_operation_unknown")
    if isinstance(exc, ImapCapabilityError):
        return ApiError(409, str(exc), "imap_delete_unsupported")
    if isinstance(exc, ValueError):
        return ApiError(409, str(exc), "message_delete_conflict")
    detail = _external_error_detail(exc, inbox_config.password)
    return ApiError(
        502,
        f"IMAP message operation failed: {detail}",
        "message_delete_failed",
    )


def _message_deletion_payload(result: MessageDeletion) -> dict[str, Any]:
    return {"id": result.message_id, "action": result.action}


async def handle_inbox_sync(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    account_id = _request_account_id(request)
    config = _request_config(request)
    limit = _bounded_int(
        payload.get("limit"),
        label="Limit",
        minimum=1,
        maximum=MAX_LIST_LIMIT,
        default=100,
    )
    inbox_config = _load_inbox_or_error(config)
    sent_error = None
    junk_error = None
    try:
        push_service = request.app[INBOX_PUSH_SERVICE_KEY]
        if push_service is None:
            inbox_inserted = await asyncio.to_thread(
                sync_inbox, inbox_config, str(config.db_file), limit
            )
            sent_inserted = []
            if inbox_config.sent_folder:
                try:
                    sent_inserted = await asyncio.to_thread(
                        sync_inbox,
                        inbox_config.for_folder(inbox_config.sent_folder),
                        str(config.db_file),
                        limit,
                    )
                except Exception as exc:
                    sent_error = _external_error_detail(exc, inbox_config.password)
            junk_inserted = []
            if inbox_config.junk_folder:
                try:
                    junk_inserted = await asyncio.to_thread(
                        sync_inbox,
                        inbox_config.for_folder(inbox_config.junk_folder),
                        str(config.db_file),
                        limit,
                    )
                except Exception as exc:
                    junk_error = _external_error_detail(exc, inbox_config.password)
        else:
            result = await asyncio.to_thread(
                push_service.sync_mailboxes_once,
                inbox_config,
                limit,
                reason="manual",
                db_file=str(config.db_file),
                event_scope=account_id,
            )
            inbox_inserted = result.inbox
            sent_inserted = result.sent
            junk_inserted = result.junk
            sent_error = result.sent_error
            junk_error = result.junk_error
    except InboxPushSyncError as exc:
        raise ApiError(
            502,
            f"IMAP sync failed: {exc}",
            "inbox_sync_failed",
        ) from None
    except Exception as exc:
        detail = _external_error_detail(exc, inbox_config.password)
        raise ApiError(502, f"IMAP sync failed: {detail}", "inbox_sync_failed") from exc
    inserted = [*inbox_inserted, *sent_inserted, *junk_inserted]
    return _json_ok(
        {
            "inserted": len(inserted),
            "inboxInserted": len(inbox_inserted),
            "sentInserted": len(sent_inserted),
            "sentError": sent_error,
            "junkInserted": len(junk_inserted),
            "junkError": junk_error,
            "messages": inserted[:20],
        }
    )


async def handle_message_delete(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    raw_message_id = payload.get("id")
    if raw_message_id in (None, ""):
        raise ApiError(400, "Message id is required", "missing_field")
    message_id = _bounded_int(
        raw_message_id,
        label="Message id",
        minimum=1,
        maximum=9_223_372_036_854_775_807,
        default=1,
    )
    action = str(payload.get("action") or "").strip().lower()
    if action not in MESSAGE_DELETE_ACTIONS:
        raise ApiError(
            400,
            "Message action must be trash or permanent",
            "invalid_field",
        )

    config = _request_config(request)
    inbox_config = _load_inbox_or_error(config)
    allowed_account_keys = _configured_account_keys(config)
    try:
        result = await asyncio.to_thread(
            delete_message,
            inbox_config,
            message_id,
            action=action,
            db_file=str(config.db_file),
            allowed_account_keys=allowed_account_keys,
        )
    except Exception as exc:
        raise _message_operation_api_error(exc, inbox_config) from exc
    return _json_ok(_message_deletion_payload(result))


async def handle_message_resolution(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    raw_message_id = payload.get("id")
    if raw_message_id in (None, ""):
        raise ApiError(400, "Message id is required", "missing_field")
    message_id = _bounded_int(
        raw_message_id,
        label="Message id",
        minimum=1,
        maximum=9_223_372_036_854_775_807,
        default=1,
    )
    resolution = str(payload.get("resolution") or "").strip().lower()
    if resolution not in MESSAGE_OPERATION_RESOLUTIONS:
        raise ApiError(
            400,
            "Message resolution must be copied or not_copied",
            "invalid_field",
        )
    destination_folder = _optional_text(
        payload,
        "destinationFolder",
        label="Message operation destination folder",
        max_length=255,
    )
    if not destination_folder:
        raise ApiError(
            400,
            "Message operation destination folder is required",
            "missing_field",
        )
    operation_updated_at = _optional_text(
        payload,
        "operationUpdatedAt",
        label="Message operation version",
        max_length=128,
    )
    if not operation_updated_at:
        raise ApiError(
            400,
            "Message operation version is required",
            "missing_field",
        )

    config = _request_config(request)
    inbox_config = _load_inbox_or_error(config)
    allowed_account_keys = _configured_account_keys(config)
    try:
        await asyncio.to_thread(
            resolve_message_operation,
            inbox_config,
            message_id,
            resolution=resolution,
            destination_folder=destination_folder,
            operation_updated_at=operation_updated_at,
            db_file=str(config.db_file),
            allowed_account_keys=allowed_account_keys,
        )
        result = await asyncio.to_thread(
            delete_message,
            inbox_config,
            message_id,
            action="trash",
            db_file=str(config.db_file),
            allowed_account_keys=allowed_account_keys,
        )
    except Exception as exc:
        raise _message_operation_api_error(exc, inbox_config) from exc
    return _json_ok(_message_deletion_payload(result))


def _load_smtp_or_error(config: WebConfig) -> SmtpConfig:
    try:
        return load_smtp_config(config.smtp_config_file)
    except FileNotFoundError as exc:
        raise ApiError(409, "Configure SMTP first", "smtp_not_configured") from exc
    except (OSError, KeyError, ValueError) as exc:
        raise ApiError(
            409, "The saved SMTP configuration is invalid", "smtp_invalid"
        ) from exc


def _smtp_config_from_payload(payload: dict[str, Any], config: WebConfig) -> SmtpConfig:
    existing_config = None
    if config.smtp_config_file.exists():
        try:
            existing_config = load_smtp_config(config.smtp_config_file)
        except (OSError, KeyError, TypeError, UnicodeError, ValueError):
            existing_config = None

    raw_host = str(payload.get("host") or "").strip()
    host = raw_host or (existing_config.host if existing_config else "")
    if not host:
        raise ApiError(400, "SMTP host is required", "missing_field")
    if len(host) > 255:
        raise ApiError(400, "SMTP host is too long", "invalid_field")

    port = _bounded_int(
        payload.get("port"),
        label="SMTP port",
        minimum=1,
        maximum=65535,
        default=existing_config.port if existing_config else 587,
    )
    username = str(payload.get("username") or "").strip()
    if not username and existing_config:
        username = existing_config.username
    if not SMTP_ADDRESS_RE.fullmatch(username):
        raise ApiError(400, "SMTP username must be an email address", "invalid_field")

    security = (
        str(
            payload.get("security")
            or (existing_config.security if existing_config else "starttls")
        )
        .strip()
        .lower()
    )
    if security not in SMTP_SECURITY_MODES:
        raise ApiError(400, "SMTP security must be starttls or ssl", "invalid_field")

    identity_unchanged = bool(
        existing_config
        and host.casefold() == existing_config.host.casefold()
        and username.casefold() == existing_config.username.casefold()
    )
    password = str(payload.get("password") or "")
    if not password and identity_unchanged:
        password = existing_config.password
    if not password:
        raise ApiError(400, "SMTP password is required", "missing_field")
    if len(password) > 4096:
        raise ApiError(400, "SMTP password is too long", "invalid_field")

    return SmtpConfig(
        host=host,
        port=port,
        username=username,
        password=password,
        security=security,
    )


def _smtp_failure_detail(exc: Exception, config: SmtpConfig) -> str:
    return _external_error_detail(exc, config.password)


class _InlineImageReferenceParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.content_ids: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "img":
            return
        source = next((value for name, value in attrs if name.lower() == "src"), None)
        if source and source[:4].lower() == "cid:":
            self.content_ids.add(source[4:])


def _smtp_file_list(
    payload: dict[str, Any], field: str, *, label: str, error_code: str
) -> list[Any]:
    values = payload.get(field, [])
    if values is None:
        return []
    if not isinstance(values, list):
        raise ApiError(400, f"{label} must be a list", error_code)
    return values


def _smtp_file_data(
    raw_file: Any, *, label: str, error_code: str
) -> tuple[str, str, bytes]:
    if not isinstance(raw_file, dict):
        raise ApiError(400, f"{label} must be an object", error_code)
    filename = raw_file.get("name")
    content_type = raw_file.get("type") or "application/octet-stream"
    encoded = raw_file.get("data")
    if not isinstance(filename, str) or not isinstance(content_type, str):
        raise ApiError(400, f"{label} metadata is invalid", error_code)
    if not isinstance(encoded, str):
        raise ApiError(400, f"{label} data is invalid", error_code)
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ApiError(400, f"{label} data must be valid Base64", error_code) from exc
    return filename, content_type, data


def _smtp_message_files_from_payload(
    payload: dict[str, Any], html_body: str | None
) -> tuple[list[SmtpAttachment], list[SmtpInlineImage]]:
    raw_attachments = _smtp_file_list(
        payload, "attachments", label="Attachments", error_code="invalid_attachment"
    )
    raw_inline_images = _smtp_file_list(
        payload,
        "inlineImages",
        label="Inline images",
        error_code="invalid_inline_image",
    )
    if len(raw_attachments) + len(raw_inline_images) > MAX_SMTP_ATTACHMENT_COUNT:
        raise ApiError(
            400,
            f"A message can include at most {MAX_SMTP_ATTACHMENT_COUNT} files",
            "too_many_attachments",
        )

    attachments: list[SmtpAttachment] = []
    inline_images: list[SmtpInlineImage] = []
    total_size = 0
    for raw_attachment in raw_attachments:
        filename, content_type, data = _smtp_file_data(
            raw_attachment, label="Attachment", error_code="invalid_attachment"
        )
        if len(data) > MAX_SMTP_ATTACHMENT_BYTES:
            raise ApiError(
                400,
                f'Attachment "{filename}" exceeds the per-file size limit',
                "attachment_too_large",
            )
        total_size += len(data)
        if total_size > MAX_SMTP_TOTAL_ATTACHMENT_BYTES:
            raise ApiError(
                400,
                "Attachments exceed the total size limit",
                "attachments_too_large",
            )
        try:
            attachments.append(
                SmtpAttachment(
                    filename=filename,
                    content_type=content_type,
                    data=data,
                )
            )
        except ValueError as exc:
            raise ApiError(400, str(exc), "invalid_attachment") from exc

    for raw_image in raw_inline_images:
        filename, content_type, data = _smtp_file_data(
            raw_image, label="Inline image", error_code="invalid_inline_image"
        )
        content_id = raw_image.get("contentId")
        if not isinstance(content_id, str):
            raise ApiError(
                400, "Inline image content ID is invalid", "invalid_inline_image"
            )
        if content_type.strip().lower() not in SMTP_INLINE_IMAGE_TYPES:
            raise ApiError(
                400,
                "Inline image type must be GIF, JPEG, PNG, or WebP",
                "invalid_inline_image",
            )
        if len(data) > MAX_SMTP_ATTACHMENT_BYTES:
            raise ApiError(
                400,
                f'Inline image "{filename}" exceeds the per-file size limit',
                "attachment_too_large",
            )
        total_size += len(data)
        if total_size > MAX_SMTP_TOTAL_ATTACHMENT_BYTES:
            raise ApiError(
                400,
                "Attachments and inline images exceed the total size limit",
                "attachments_too_large",
            )
        try:
            inline_images.append(
                SmtpInlineImage(
                    filename=filename,
                    content_type=content_type,
                    data=data,
                    content_id=content_id,
                )
            )
        except ValueError as exc:
            raise ApiError(400, str(exc), "invalid_inline_image") from exc

    parser = _InlineImageReferenceParser()
    parser.feed(html_body or "")
    parser.close()
    provided_ids = {image.content_id for image in inline_images}
    if parser.content_ids != provided_ids:
        raise ApiError(
            400,
            "HTML inline image references do not match the supplied images",
            "invalid_inline_reference",
        )
    return attachments, inline_images


async def handle_smtp_config_get(request: web.Request) -> web.Response:
    return _json_ok(_smtp_config_summary(_request_config(request)))


async def handle_smtp_config_put(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    config = _request_config(request)
    smtp_config = _smtp_config_from_payload(payload, config)
    await asyncio.to_thread(save_smtp_config, smtp_config, config.smtp_config_file)
    return _json_ok(_smtp_config_summary(config))


async def handle_smtp_check(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    config = _request_config(request)
    smtp_config = (
        _smtp_config_from_payload(payload, config)
        if payload
        else _load_smtp_or_error(config)
    )
    try:
        await asyncio.to_thread(check_smtp_connection, smtp_config)
    except Exception as exc:
        detail = _smtp_failure_detail(exc, smtp_config)
        raise ApiError(
            502, f"SMTP connection failed: {detail}", "smtp_connection_failed"
        ) from exc
    return _json_ok({"connected": True})


async def handle_smtp_send(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    account_id = _request_account_id(request)
    config = _request_config(request)
    smtp_config = _load_smtp_or_error(config)

    to = _recipient_addresses(payload.get("to"), label="To", required=True)
    cc = _recipient_addresses(payload.get("cc"), label="Cc")
    bcc = _recipient_addresses(payload.get("bcc"), label="Bcc")
    recipient_count = len(to) + len(cc) + len(bcc)
    if recipient_count > MAX_SMTP_RECIPIENTS:
        raise ApiError(
            400,
            f"A message can include at most {MAX_SMTP_RECIPIENTS} recipients",
            "too_many_recipients",
        )

    subject = _optional_text(payload, "subject", label="Subject", max_length=500)
    if any(char in subject for char in "\r\n"):
        raise ApiError(400, "Subject contains invalid characters", "invalid_header")
    body = payload.get("body", "")
    if not isinstance(body, str):
        raise ApiError(400, "Body must be text", "invalid_field")
    if not body.strip():
        raise ApiError(400, "Body is required", "missing_field")
    if len(body) > MAX_SMTP_BODY_LENGTH:
        raise ApiError(400, "Body is too long", "invalid_field")
    html_body = payload.get("htmlBody")
    if html_body is not None:
        if not isinstance(html_body, str):
            raise ApiError(400, "HTML body must be text", "invalid_field")
        if not html_body.strip():
            raise ApiError(400, "HTML body is empty", "missing_field")
        if len(html_body) > MAX_SMTP_HTML_BODY_LENGTH:
            raise ApiError(400, "HTML body is too long", "invalid_field")
    attachments, inline_images = _smtp_message_files_from_payload(payload, html_body)

    try:
        delivery = await asyncio.to_thread(
            send_smtp_message,
            smtp_config,
            to=to,
            cc=cc,
            bcc=bcc,
            subject=subject,
            body=body,
            html_body=html_body,
            attachments=attachments,
            inline_images=inline_images,
        )
    except Exception as exc:
        detail = _smtp_failure_detail(exc, smtp_config)
        raise ApiError(502, f"SMTP send failed: {detail}", "smtp_send_failed") from exc
    async with request.app[ICLOUD_ACCOUNT_RUNTIME_LOCK_KEY]:
        store = request.app[ICLOUD_ACCOUNT_STORE_KEY]
        push_service = request.app[INBOX_PUSH_SERVICE_KEY]
        if push_service is not None and store.is_active(account_id):
            push_service.request_sync(reason="outbound")
    return _json_ok(
        {
            "accepted": delivery.accepted,
            "rejected": delivery.rejected,
            "rejectedAddresses": list(delivery.rejected_addresses),
            "messageId": delivery.message_id,
        }
    )


def _read_message_reply_context(config: WebConfig, message_id: int) -> dict | None:
    conn = connect_db(str(config.db_file))
    try:
        row = get_message_reply_context(
            conn,
            message_id,
            account_keys=_configured_account_keys(config),
        )
        if row is None:
            return None
        item = dict(row)
        item["reply_recipient"] = resolve_hme_reply_recipient(
            conn,
            str(item.get("hme_address") or ""),
            str(item.get("sender") or ""),
            str(item.get("reply_to") or ""),
        )
        return item
    finally:
        conn.close()


def _record_outbound_hidden_address(
    config: WebConfig,
    email: str,
    recipient: str = "",
    relay_address: str = "",
    owner_address: str = "",
) -> None:
    conn = connect_db(str(config.db_file))
    try:
        upsert_address(
            conn,
            email,
            state="used",
            source="icloud",
            note="Created or reused by iCloud outbound mail",
            force_state=True,
        )
        if recipient and relay_address and owner_address:
            sent_config = None
            try:
                inbox_config = load_config(str(config.inbox_config_file))
                if inbox_config.sent_folder:
                    sent_config = inbox_config.for_folder(inbox_config.sent_folder)
            except (OSError, UnicodeError, ValueError):
                pass
            upsert_hme_outbound_route(
                conn,
                owner_address,
                relay_address,
                email,
                recipient,
                account_key=sent_config.account_key if sent_config else "",
                folder=sent_config.folder if sent_config else "",
            )
    finally:
        conn.close()


def _single_stored_address(value: Any, *, label: str) -> str:
    addresses = _recipient_addresses(value, label=label, required=True)
    if len(addresses) != 1:
        raise ApiError(409, f"{label} is ambiguous", "icloud_reply_unavailable")
    return addresses[0]


def _stored_message_ids(value: Any) -> list[str]:
    return re.findall(r"<[^<>\r\n]+>", str(value or ""))


def _reply_references(context: dict[str, Any]) -> tuple[str, ...]:
    references = _stored_message_ids(context.get("references_header"))
    current = _stored_message_ids(context.get("message_id_header"))
    seen: set[str] = set()
    ordered: list[str] = []
    for message_id in references + current[:1]:
        key = message_id.casefold()
        if key not in seen:
            seen.add(key)
            ordered.append(message_id)
    return tuple(ordered)


async def _icloud_mail_target(
    config: WebConfig,
    payload: dict[str, Any],
) -> tuple[str, ICloudReplyContext | None]:
    raw_reply_message_id = payload.get("replyMessageId")
    if raw_reply_message_id in (None, ""):
        recipients = _recipient_addresses(payload.get("to"), label="To", required=True)
        if len(recipients) != 1:
            raise ApiError(
                400,
                "Hide My Email supports exactly one recipient",
                "hme_single_recipient",
            )
        return recipients[0], None

    reply_message_id = _bounded_int(
        raw_reply_message_id,
        label="Reply message id",
        minimum=1,
        maximum=9_223_372_036_854_775_807,
        default=1,
    )
    context = await asyncio.to_thread(
        _read_message_reply_context,
        config,
        reply_message_id,
    )
    if context is None:
        raise ApiError(404, "Message was not found", "message_not_found")
    if context.get("folder") == _configured_mailbox_folder(config, "sent"):
        raise ApiError(
            409,
            "Sent messages cannot be used as Hide My Email reply routes",
            "icloud_reply_unavailable",
        )
    recipient = _single_stored_address(
        context.get("reply_recipient"),
        label="Reply recipient",
    )
    hidden_sender = _single_stored_address(
        context.get("hme_address"),
        label="Original hidden address",
    )
    message_ids = _stored_message_ids(context.get("message_id_header"))
    return recipient, ICloudReplyContext(
        message_guid=f"message:{context['folder']}/{context['uid']}",
        message_id=message_ids[0] if message_ids else "",
        references=_reply_references(context),
        expected_sender=hidden_sender,
    )


def _load_icloud_mail_cookie(config: WebConfig, region: str) -> str:
    if not config.cookie_file.exists():
        raise ApiError(409, "Configure the iCloud cookie first", "cookie_missing")
    try:
        cookie, _ = load_cookie_context(str(config.cookie_file), region)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ApiError(
            409,
            "The saved iCloud cookie is invalid",
            "cookie_invalid",
        ) from exc
    if not cookie:
        raise ApiError(409, "The saved iCloud cookie is empty", "cookie_missing")
    return cookie


async def _load_icloud_mail_account(
    config: WebConfig,
    region: str,
) -> dict[str, Any]:
    account_info = await _fetch_icloud_account_info(config, region)
    if not isinstance(account_info, dict) or account_info.get("error"):
        raise ApiError(
            401,
            "The saved iCloud session is no longer valid; capture a new Cookie",
            "icloud_session_invalid",
        )
    return account_info


def _confirmed_hidden_sender(payload: dict[str, Any]) -> str:
    sender = _optional_text(
        payload,
        "expectedSender",
        label="Confirmed hidden sender",
        max_length=320,
    )
    if not sender:
        raise ApiError(
            409,
            "Preview and confirm the hidden sender before sending",
            "icloud_sender_confirmation_required",
        )
    if not SMTP_ADDRESS_RE.fullmatch(sender):
        raise ApiError(
            400,
            "Confirmed hidden sender is invalid",
            "invalid_sender",
        )
    return sender


def _icloud_mail_api_error(exc: ICloudMailError) -> ApiError:
    message = str(exc).strip()
    if (
        exc.code == "icloud_hme_resolution_failed"
        and "forward to address is not owned by icloud" in message.casefold()
    ):
        return ApiError(
            409,
            (
                "当前隐藏邮件地址未转发到 iCloud 邮箱。请先启用 @icloud.com "
                "邮箱，并将 iCloud 的“转发给”切换到该邮箱"
            ),
            "icloud_forward_address_not_owned",
        )
    if exc.code == "icloud_session_invalid":
        status = 401
    elif exc.code in {
        "icloud_reply_route_mismatch",
        "icloud_hme_route_mismatch",
        "icloud_hme_inactive",
        "icloud_sender_changed",
    }:
        status = 409
    else:
        status = 502
    return ApiError(status, message, exc.code)


async def handle_icloud_mail_preview(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    config = _request_config(request)
    region = _region_from(payload, config)
    recipient, reply = await _icloud_mail_target(config, payload)
    cookie = _load_icloud_mail_cookie(config, region)
    account_info = await _load_icloud_mail_account(config, region)
    try:
        sender = await resolve_hidden_icloud_sender(
            cookie,
            region,
            account_info,
            recipient=recipient,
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
    except ICloudMailError as exc:
        raise _icloud_mail_api_error(exc) from exc

    return _json_ok(
        {
            "transport": "icloud",
            "sender": sender.address,
            "recipient": recipient,
            "reusedExistingAddress": sender.reused_existing,
        }
    )


async def handle_icloud_mail_send(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    account_id = _request_account_id(request)
    config = _request_config(request)
    region = _region_from(payload, config)

    if payload.get("inlineImages"):
        raise ApiError(
            400,
            "Hide My Email sending does not support inline images in this client",
            "hme_attachments_unsupported",
        )
    if payload.get("cc") or payload.get("bcc"):
        raise ApiError(
            400,
            "Hide My Email supports exactly one recipient",
            "hme_single_recipient",
        )

    subject = _optional_text(payload, "subject", label="Subject", max_length=500)
    if any(char in subject for char in "\r\n"):
        raise ApiError(400, "Subject contains invalid characters", "invalid_header")
    body = payload.get("body", "")
    if not isinstance(body, str):
        raise ApiError(400, "Body must be text", "invalid_field")
    if not body.strip():
        raise ApiError(400, "Body is required", "missing_field")
    if len(body) > MAX_SMTP_BODY_LENGTH:
        raise ApiError(400, "Body is too long", "invalid_field")
    html_body = payload.get("htmlBody")
    if html_body is not None:
        if not isinstance(html_body, str):
            raise ApiError(400, "HTML body must be text", "invalid_field")
        if not html_body.strip():
            raise ApiError(400, "HTML body is empty", "missing_field")
        if len(html_body) > MAX_SMTP_HTML_BODY_LENGTH:
            raise ApiError(400, "HTML body is too long", "invalid_field")
        if re.search(r"(?i)<\s*img\b", html_body):
            raise ApiError(
                400,
                "Hide My Email sending does not support inline images in this client",
                "hme_attachments_unsupported",
            )

    parsed_attachments, _ = _smtp_message_files_from_payload(payload, html_body)
    try:
        attachments = [
            ICloudMailAttachment(
                filename=attachment.filename,
                content_type=attachment.content_type,
                data=attachment.data,
            )
            for attachment in parsed_attachments
        ]
    except ValueError as exc:
        raise ApiError(400, str(exc), "invalid_attachment") from exc

    recipient, reply = await _icloud_mail_target(config, payload)
    cookie = _load_icloud_mail_cookie(config, region)
    expected_sender = _confirmed_hidden_sender(payload)
    if (
        reply is not None
        and reply.expected_sender
        and expected_sender.casefold() != reply.expected_sender.casefold()
    ):
        raise ApiError(
            409,
            "The confirmed hidden address does not match the original message",
            "icloud_sender_changed",
        )
    account_info = await _load_icloud_mail_account(config, region)
    try:
        delivery = await send_hidden_icloud_message(
            cookie,
            region,
            account_info,
            recipient=recipient,
            subject=subject,
            text_body=body,
            html_body=html_body,
            expected_sender=expected_sender,
            reply=reply,
            attachments=attachments,
        )
    except ICloudMailError as exc:
        raise _icloud_mail_api_error(exc) from exc
    except Exception as exc:
        LOGGER.exception("Unhandled iCloud Mail send failure")
        raise ApiError(
            502,
            "iCloud Mail could not complete the send request",
            "icloud_send_failed",
        ) from exc

    address_recorded = False
    try:
        await asyncio.to_thread(
            _record_outbound_hidden_address,
            config,
            delivery.sender,
            delivery.recipient,
            delivery.relay_address,
            delivery.owner_address,
        )
        address_recorded = True
    except Exception:
        # Sending already succeeded; returning an error here could cause a duplicate retry.
        LOGGER.exception("Could not record the outbound Hide My Email address")

    async with request.app[ICLOUD_ACCOUNT_RUNTIME_LOCK_KEY]:
        store = request.app[ICLOUD_ACCOUNT_STORE_KEY]
        push_service = request.app[INBOX_PUSH_SERVICE_KEY]
        if push_service is not None and store.is_active(account_id):
            push_service.request_sync(reason="outbound")

    return _json_ok(
        {
            "transport": "icloud",
            "sender": delivery.sender,
            "recipient": delivery.recipient,
            "messageId": delivery.message_id,
            "reusedExistingAddress": delivery.reused_existing,
            "addressRecorded": address_recorded,
        }
    )


async def handle_export(request: web.Request) -> web.Response:
    await _read_json(request)
    account_id = _request_account_id(request)
    config = _request_config(request)
    outputs = await asyncio.to_thread(
        export_csv_files,
        db_file=str(config.db_file),
        export_dir=str(config.export_dir),
    )
    files = [
        {
            "name": name,
            "filename": path.name,
            "url": f"/api/exports/{path.name}?account={quote(account_id, safe='')}",
        }
        for name, path in outputs.items()
    ]
    return _json_ok({"files": files})


async def handle_export_file(request: web.Request) -> web.StreamResponse:
    filename = request.match_info["filename"]
    if filename not in {"addresses.csv", "messages.csv"}:
        raise web.HTTPNotFound()
    path = _request_config(request).export_dir / filename
    if not path.is_file():
        raise web.HTTPNotFound()
    response = web.FileResponse(path)
    response.content_type = "text/csv"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["Cache-Control"] = "no-store"
    return response


async def _inbox_push_context(app: web.Application):
    loop = asyncio.get_running_loop()
    broker = app[INBOX_EVENT_BROKER_KEY]

    def publish_from_thread(event: dict[str, object]) -> None:
        try:
            loop.call_soon_threadsafe(broker.publish, event)
        except RuntimeError:
            pass

    store = app[ICLOUD_ACCOUNT_STORE_KEY]
    account_id = store.active_id()
    config = store.config_for(account_id)
    service = InboxPushService(
        config.inbox_config_file,
        config.db_file,
        publish_from_thread,
        event_scope=account_id,
    )
    app[INBOX_PUSH_SERVICE_KEY] = service
    service.start()
    try:
        yield
    finally:
        await asyncio.to_thread(service.stop)


def create_app(
    config: WebConfig | None = None,
    *,
    enable_inbox_push: bool = True,
) -> web.Application:
    app = web.Application(
        middlewares=[
            security_headers_middleware,
            api_error_middleware,
            trusted_host_middleware,
            same_origin_middleware,
        ],
        client_max_size=MAX_SMTP_REQUEST_BYTES,
    )
    base_config = config or WebConfig.from_data_dir(Path.cwd())
    app[CONFIG_KEY] = base_config
    account_store = ICloudAccountStore(base_config)
    app[ICLOUD_ACCOUNT_STORE_KEY] = account_store
    app[ICLOUD_ACCOUNT_RUNTIME_LOCK_KEY] = asyncio.Lock()
    app[ALLOWED_HOSTS_KEY] = frozenset({"127.0.0.1", "localhost", "::1"})
    app[INBOX_EVENT_BROKER_KEY] = InboxEventBroker(
        enabled=enable_inbox_push,
        active_account_id=account_store.active_id(),
    )
    app[INBOX_PUSH_SERVICE_KEY] = None
    app[REMOTE_IMAGE_FETCH_SEMAPHORE_KEY] = asyncio.Semaphore(2)
    if enable_inbox_push:
        app.cleanup_ctx.append(_inbox_push_context)
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/status", handle_status)
    app.router.add_get("/api/events", handle_events)
    app.router.add_get("/api/accounts", handle_accounts_get)
    app.router.add_post("/api/accounts", handle_accounts_create)
    app.router.add_put("/api/accounts/active", handle_account_activate)
    app.router.add_patch("/api/accounts/{account_id}", handle_account_update)
    app.router.add_delete("/api/accounts/{account_id}", handle_account_delete)
    app.router.add_get("/api/addresses", handle_addresses)
    app.router.add_patch("/api/addresses/state", handle_address_state)
    app.router.add_patch("/api/addresses/label", handle_address_label)
    app.router.add_patch("/api/icloud/addresses/label", handle_icloud_address_label)
    app.router.add_delete("/api/addresses", handle_address_delete)
    app.router.add_get("/api/messages", handle_messages)
    app.router.add_get(
        "/api/messages/{message_id:\\d+}/image",
        handle_message_image,
    )
    app.router.add_get("/api/messages/{message_id}", handle_message_detail)
    app.router.add_delete("/api/messages", handle_message_delete)
    app.router.add_post("/api/messages/resolve", handle_message_resolution)
    app.router.add_post("/api/generate", handle_generate)
    app.router.add_post("/api/generate/mail-routes", handle_generate_mail_routes)
    app.router.add_post("/api/icloud/sync", handle_icloud_sync)
    app.router.add_post("/api/account/check", handle_account_check)
    app.router.add_put("/api/cookie", handle_cookie_save)
    app.router.add_post("/api/cookie/capture", handle_cookie_capture)
    app.router.add_get("/api/inbox/config", handle_inbox_config_get)
    app.router.add_put("/api/inbox/config", handle_inbox_config_put)
    app.router.add_post("/api/inbox/sync", handle_inbox_sync)
    app.router.add_get("/api/smtp/config", handle_smtp_config_get)
    app.router.add_put("/api/smtp/config", handle_smtp_config_put)
    app.router.add_post("/api/smtp/check", handle_smtp_check)
    app.router.add_post("/api/smtp/send", handle_smtp_send)
    app.router.add_post("/api/icloud/mail/preview", handle_icloud_mail_preview)
    app.router.add_post("/api/icloud/mail/send", handle_icloud_mail_send)
    app.router.add_post("/api/export", handle_export)
    app.router.add_get("/api/exports/{filename}", handle_export_file)
    app.router.add_static("/assets", STATIC_DIR, show_index=False)
    return app


@click.command()
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    type=click.Choice(["127.0.0.1", "localhost", "::1"]),
)
@click.option("--port", default=8665, show_default=True, type=click.IntRange(1, 65535))
@click.option(
    "--data-dir",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory for cookies, SQLite data, inbox config, and exports.",
)
@click.option(
    "--region",
    default="global",
    show_default=True,
    type=click.Choice(["global", "china"], case_sensitive=False),
)
@click.option("--open-browser/--no-open-browser", default=True, show_default=True)
def main(host: str, port: int, data_dir: Path, region: str, open_browser: bool):
    """Run the local Hide My Email web panel."""
    config = WebConfig.from_data_dir(data_dir, region)
    url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    url = f"http://{url_host}:{port}"
    click.echo(f"IC-VeilMail: {url}")
    click.echo(f"Local data: {config.data_dir}")
    if open_browser:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    web.run_app(create_app(config), host=host, port=port, print=None)


if __name__ == "__main__":
    main()
