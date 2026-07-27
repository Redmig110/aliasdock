import base64
import csv
import html
import imaplib
import json
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from hidemyemail_generator.security import (
    protect_local_secret,
    reveal_local_secret,
    secure_private_file,
    write_private_json,
)


DEFAULT_DB_FILE = "hidemyemail.db"
DEFAULT_INBOX_CONFIG_FILE = "inbox_config.json"
DEFAULT_EXPORT_DIR = "exports"
DEFAULT_FOLDER = "INBOX"
DEFAULT_SENT_FOLDER = "Sent Messages"
DEFAULT_JUNK_FOLDER = "Junk"
DEFAULT_TRASH_FOLDER = "Deleted Messages"
DEFAULT_IMAP_TIMEOUT_SECONDS = 30
IMAP_UINT32_MAX = 4_294_967_295
MESSAGE_OPERATION_LEASE_SECONDS = 300

ADDRESS_STATES = ("unused", "used", "trash")
MESSAGE_DELETE_ACTIONS = ("trash", "permanent")
MESSAGE_OPERATION_RESOLUTIONS = ("copied", "not_copied")
CODE_KEYWORDS = re.compile(
    r"验证码|校验码|动态码|安全码|认证码|确认码|临时码|一次性|验证|verification|verify|code|otp|passcode|security code|confirmation",
    re.IGNORECASE,
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
DIGIT_CODE_RE = re.compile(r"(?<!\d)\d{4,8}(?!\d)")
ALNUM_CODE_RE = re.compile(
    r"\b(?=[A-Z0-9]{6,10}\b)(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{6,10}\b"
)
TAG_RE = re.compile(r"<[^>]+>")
MESSAGE_ID_RE = re.compile(r"<[^<>\r\n]+>")


class InboxSyncCancelledError(RuntimeError):
    pass


def _raise_if_sync_cancelled(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise InboxSyncCancelledError("IMAP sync was cancelled")


@dataclass(frozen=True)
class InboxConfig:
    host: str
    port: int
    username: str
    password: str
    folder: str = DEFAULT_FOLDER
    trash_folder: str = DEFAULT_TRASH_FOLDER
    use_ssl: bool = True
    sent_folder: str = DEFAULT_SENT_FOLDER
    junk_folder: str = ""

    def __post_init__(self) -> None:
        text_fields = {
            "IMAP host": (self.host, 255),
            "IMAP username": (self.username, 320),
            "IMAP password": (self.password, 4096),
            "IMAP folder": (self.folder, 255),
            "IMAP trash folder": (self.trash_folder, 255),
        }
        for label, (value, maximum) in text_fields.items():
            if not isinstance(value, str) or not value:
                raise ValueError(f"{label} is required")
            if len(value) > maximum or any(char in value for char in "\r\n\x00"):
                raise ValueError(f"{label} is invalid")
        optional_folders = {
            "IMAP sent folder": self.sent_folder,
            "IMAP junk folder": self.junk_folder,
        }
        for label, value in optional_folders.items():
            if not isinstance(value, str):
                raise ValueError(f"{label} is invalid")
            if len(value) > 255 or any(char in value for char in "\r\n\x00"):
                raise ValueError(f"{label} is invalid")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("IMAP port must be between 1 and 65535")
        if type(self.use_ssl) is not bool:
            raise ValueError("IMAP use_ssl must be a boolean")

    @property
    def account_key(self) -> str:
        return self.account_key_for(self.folder)

    def account_key_for(self, folder: str) -> str:
        identity = {
            "folder": folder,
            "host": self.host.casefold(),
            "port": int(self.port),
            "ssl": bool(self.use_ssl),
            "username": self.username,
        }
        return "imap:" + json.dumps(
            identity,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )

    def for_folder(self, folder: str) -> "InboxConfig":
        return InboxConfig(
            host=self.host,
            port=self.port,
            username=self.username,
            password=self.password,
            folder=folder,
            trash_folder=self.trash_folder,
            sent_folder=self.sent_folder,
            junk_folder=self.junk_folder,
            use_ssl=self.use_ssl,
        )

    @property
    def legacy_account_key(self) -> str:
        return f"{self.username}@{self.host}/{self.folder}"


@dataclass(frozen=True)
class MessageDeletion:
    message_id: int
    action: str
    folder: str
    uid: str


class MessageNotFoundError(LookupError):
    pass


class StaleMessageReferenceError(RuntimeError):
    pass


class ImapCapabilityError(RuntimeError):
    pass


class MessageOperationInProgressError(RuntimeError):
    pass


class MessageOperationUnknownError(RuntimeError):
    pass


class MessageOperationConflictError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect_db(db_file: str = DEFAULT_DB_FILE) -> sqlite3.Connection:
    conn = sqlite3.connect(db_file)
    secure_private_file(db_file)
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS addresses (
            email TEXT PRIMARY KEY,
            label TEXT,
            label_overridden INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'unused',
            source TEXT NOT NULL DEFAULT 'manual',
            note TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    address_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(addresses)").fetchall()
    }
    if "label_overridden" not in address_columns:
        conn.execute(
            "ALTER TABLE addresses ADD COLUMN label_overridden INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_key TEXT NOT NULL,
            folder TEXT NOT NULL,
            uid TEXT NOT NULL,
            uid_validity TEXT,
            sender TEXT,
            reply_to TEXT,
            recipients TEXT,
            hme_address TEXT,
            subject TEXT,
            message_id_header TEXT,
            references_header TEXT,
            code TEXT,
            body_preview TEXT,
            body_text TEXT,
            body_html TEXT,
            received_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(account_key, folder, uid)
        )
        """
    )
    route_columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(hme_outbound_routes)").fetchall()
    }
    if route_columns and "owner_address" not in route_columns:
        conn.execute("DROP TABLE hme_outbound_routes")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS hme_outbound_routes (
            owner_address TEXT NOT NULL,
            relay_address TEXT NOT NULL,
            hme_address TEXT NOT NULL,
            recipient TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(owner_address, relay_address)
        )
        """
    )
    message_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(messages)").fetchall()
    }
    if "uid_validity" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN uid_validity TEXT")
    if "body_text" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN body_text TEXT")
    if "body_html" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN body_html TEXT")
    if "reply_to" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN reply_to TEXT")
    if "message_id_header" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN message_id_header TEXT")
    if "references_header" not in message_columns:
        conn.execute("ALTER TABLE messages ADD COLUMN references_header TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS message_operations (
            message_id INTEGER PRIMARY KEY,
            action TEXT NOT NULL,
            account_key TEXT NOT NULL,
            source_folder TEXT NOT NULL,
            source_uid_validity TEXT NOT NULL,
            source_uid TEXT NOT NULL,
            destination_folder TEXT,
            state TEXT NOT NULL,
            destination_uid_validity TEXT,
            destination_uid TEXT,
            owner_token TEXT,
            lease_until REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.commit()


def load_config(config_file: str = DEFAULT_INBOX_CONFIG_FILE) -> InboxConfig:
    path = Path(config_file)
    if not path.exists():
        raise FileNotFoundError(f'No "{config_file}" found. Run inbox setup first.')
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("The saved IMAP configuration must be an object")
    port = data.get("port", 993)
    use_ssl = data.get("use_ssl", True)
    if type(port) is not int:
        raise ValueError("The saved IMAP port must be an integer")
    if type(use_ssl) is not bool:
        raise ValueError("The saved IMAP use_ssl value must be a boolean")
    password = data["password"]
    if not isinstance(password, str):
        raise ValueError("The saved IMAP password must be text")
    host = data["host"]
    sent_folder = data.get("sent_folder", default_sent_folder_for_host(host))
    junk_folder = data.get("junk_folder", default_junk_folder_for_host(host))
    if "junk_folder" not in data and junk_folder:
        existing_roles = (
            data.get("folder", DEFAULT_FOLDER),
            sent_folder,
            data.get("trash_folder", DEFAULT_TRASH_FOLDER),
        )
        if any(
            isinstance(role, str)
            and junk_folder.casefold() == role.casefold()
            for role in existing_roles
        ):
            junk_folder = ""
    config = InboxConfig(
        host=host,
        port=port,
        username=data["username"],
        password=reveal_local_secret(password),
        folder=data.get("folder", DEFAULT_FOLDER),
        trash_folder=data.get("trash_folder", DEFAULT_TRASH_FOLDER),
        sent_folder=sent_folder,
        junk_folder=junk_folder,
        use_ssl=use_ssl,
    )
    _validate_mailbox_roles(config)
    return config


def default_sent_folder_for_host(host: str) -> str:
    if isinstance(host, str) and host.strip().casefold() == "imap.mail.me.com":
        return DEFAULT_SENT_FOLDER
    return ""


def default_junk_folder_for_host(host: str) -> str:
    if isinstance(host, str) and host.strip().casefold() == "imap.mail.me.com":
        return DEFAULT_JUNK_FOLDER
    return ""


def _validate_mailbox_roles(config: InboxConfig) -> None:
    if (
        config.sent_folder
        and config.sent_folder.casefold() == config.folder.casefold()
    ):
        raise ValueError("IMAP inbox and sent folders must be different")
    if config.junk_folder and any(
        config.junk_folder.casefold() == folder.casefold()
        for folder in (config.folder, config.sent_folder, config.trash_folder)
        if folder
    ):
        raise ValueError(
            "IMAP junk folder must be different from inbox, sent, and trash folders"
        )


def save_config(
    config: InboxConfig, config_file: str = DEFAULT_INBOX_CONFIG_FILE
) -> None:
    _validate_mailbox_roles(config)
    data = {
        "host": config.host,
        "port": config.port,
        "username": config.username,
        "password": protect_local_secret(config.password),
        "folder": config.folder,
        "trash_folder": config.trash_folder,
        "sent_folder": config.sent_folder,
        "junk_folder": config.junk_folder,
        "use_ssl": config.use_ssl,
    }
    write_private_json(config_file, data)


def mask_account(value: str) -> str:
    if "@" not in value:
        return value[:2] + "***" if len(value) > 2 else "***"
    local, domain = value.split("@", 1)
    if len(local) <= 2:
        masked = local[:1] + "***"
    else:
        masked = local[:2] + "***" + local[-1:]
    return f"{masked}@{domain}"


def upsert_address(
    conn: sqlite3.Connection,
    email: str,
    label: str = "",
    state: str = "unused",
    source: str = "manual",
    note: str = "",
    *,
    force_state: bool = False,
) -> None:
    if state not in ADDRESS_STATES:
        raise ValueError(f"Unsupported address state: {state}")
    now = utc_now()
    conn.execute(
        """
        INSERT INTO addresses(email, label, state, source, note, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(email) DO UPDATE SET
            label = CASE
                WHEN addresses.label_overridden = 1 THEN addresses.label
                ELSE COALESCE(NULLIF(excluded.label, ''), addresses.label)
            END,
            state = CASE
                WHEN ? THEN excluded.state
                WHEN addresses.state = 'unused' THEN excluded.state
                ELSE addresses.state
            END,
            source = CASE
                WHEN addresses.source IN ('icloud', 'generated')
                     AND excluded.source NOT IN ('icloud', 'generated')
                THEN addresses.source
                ELSE excluded.source
            END,
            note = COALESCE(NULLIF(excluded.note, ''), addresses.note),
            updated_at = excluded.updated_at
        """,
        (email, label, state, source, note, now, now, int(force_state)),
    )
    conn.commit()


def _validated_route_address(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    normalized = value.strip().casefold()
    if len(normalized) > 320 or EMAIL_RE.fullmatch(normalized) is None:
        raise ValueError(f"{label} is invalid")
    return normalized


def upsert_hme_outbound_route(
    conn: sqlite3.Connection,
    owner_address: str,
    relay_address: str,
    hme_address: str,
    recipient: str,
    *,
    account_key: str = "",
    folder: str = "",
) -> int:
    owner = _validated_route_address(owner_address, "Route owner address")
    relay = _validated_route_address(relay_address, "Apple relay address")
    hidden = _validated_route_address(hme_address, "Hide My Email address")
    destination = _validated_route_address(recipient, "Route recipient")
    now = utc_now()
    reconciled = 0
    with conn:
        conn.execute(
            """
            INSERT INTO hme_outbound_routes(
                owner_address, relay_address, hme_address, recipient,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(owner_address, relay_address) DO UPDATE SET
                hme_address = excluded.hme_address,
                recipient = excluded.recipient,
                updated_at = excluded.updated_at
            """,
            (owner, relay, hidden, destination, now, now),
        )
        if account_key and folder:
            cursor = conn.execute(
                """
                UPDATE messages
                SET hme_address = ?, recipients = ?
                WHERE LOWER(sender) = ?
                  AND LOWER(recipients) = ?
                  AND COALESCE(hme_address, '') = ''
                  AND account_key = ?
                  AND folder = ?
                """,
                (hidden, destination, owner, relay, account_key, folder),
            )
            reconciled = cursor.rowcount
    return reconciled


def resolve_hme_reply_recipient(
    conn: sqlite3.Connection,
    hme_address: str,
    *header_values: str,
) -> str:
    candidates: list[str] = []
    for _, address in getaddresses([str(value or "") for value in header_values]):
        normalized = address.strip().casefold()
        if EMAIL_RE.fullmatch(normalized) and normalized not in candidates:
            candidates.append(normalized)

    hidden = str(hme_address or "").strip().casefold()
    if EMAIL_RE.fullmatch(hidden):
        for relay in candidates:
            routes = conn.execute(
                """
                SELECT DISTINCT recipient
                FROM hme_outbound_routes
                WHERE hme_address = ? AND relay_address = ?
                """,
                (hidden, relay),
            ).fetchall()
            if len(routes) == 1:
                recipient = str(routes[0]["recipient"] or "").strip().casefold()
                if EMAIL_RE.fullmatch(recipient):
                    return recipient

    return candidates[0] if candidates else ""


def update_address_label(
    conn: sqlite3.Connection,
    email: str,
    label: str,
    *,
    locally_overridden: bool = True,
) -> bool:
    cursor = conn.execute(
        """
        UPDATE addresses
        SET label = ?, label_overridden = ?, updated_at = ?
        WHERE email = ?
        """,
        (label, int(locally_overridden), utc_now(), email),
    )
    conn.commit()
    return cursor.rowcount > 0


def mark_address(conn: sqlite3.Connection, email: str, state: str) -> None:
    if state not in ADDRESS_STATES:
        raise ValueError(f"Unsupported address state: {state}")
    now = utc_now()
    conn.execute(
        """
        INSERT INTO addresses(email, state, source, created_at, updated_at)
        VALUES (?, ?, 'manual', ?, ?)
        ON CONFLICT(email) DO UPDATE SET state = excluded.state, updated_at = excluded.updated_at
        """,
        (email, state, now, now),
    )
    conn.commit()


def get_address(conn: sqlite3.Connection, email: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        """
        SELECT email, label, state, source, updated_at
        FROM addresses
        WHERE email = ?
        """,
        (email,),
    ).fetchone()


def delete_address(conn: sqlite3.Connection, email: str) -> bool:
    cursor = conn.execute("DELETE FROM addresses WHERE email = ?", (email,))
    conn.commit()
    return cursor.rowcount > 0


def list_addresses(
    conn: sqlite3.Connection, state: Optional[str] = None, limit: int = 50
) -> list[sqlite3.Row]:
    if state:
        return conn.execute(
            """
            SELECT email, label, state, source, updated_at
            FROM addresses
            WHERE state = ?
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (state, limit),
        ).fetchall()
    return conn.execute(
        """
        SELECT email, label, state, source, updated_at
        FROM addresses
        ORDER BY updated_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def strip_html(value: str) -> str:
    value = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value)
    value = TAG_RE.sub(" ", value)
    return html.unescape(value)


def get_message_contents(message: EmailMessage) -> tuple[str, str]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_disposition() == "attachment":
                continue
            content_type = part.get_content_type()
            try:
                content = part.get_content()
            except Exception:
                continue
            if not isinstance(content, str):
                continue
            if content_type == "text/plain":
                plain_parts.append(content)
            elif content_type == "text/html":
                html_parts.append(content)
    else:
        try:
            content = message.get_content()
        except Exception:
            content = ""
        if isinstance(content, str):
            if message.get_content_type() == "text/html":
                html_parts.append(content)
            else:
                plain_parts.append(content)
    body_html = "\n".join(part.strip() for part in html_parts if part.strip())
    body_text = "\n".join(part.strip() for part in plain_parts if part.strip())
    if not body_text and body_html:
        body_text = strip_html(body_html)
    return body_text, body_html


def get_message_body(message: EmailMessage) -> str:
    body_text, _ = get_message_contents(message)
    return body_text


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def extract_verification_code(subject: str, body: str) -> str:
    text = normalize_space(f"{subject}\n{body}")
    if not text:
        return ""

    candidates: list[tuple[int, str]] = []
    for regex, base_score in ((DIGIT_CODE_RE, 50), (ALNUM_CODE_RE, 20)):
        for match in regex.finditer(text):
            code = match.group(0)
            start, end = match.span()
            window = text[max(0, start - 80) : min(len(text), end + 80)]
            if not CODE_KEYWORDS.search(window):
                continue
            if re.fullmatch(r"(?:19|20)\d{2}", code):
                continue
            score = base_score
            if len(code) == 6:
                score += 20
            if len(code) in (4, 5, 7, 8):
                score += 5
            candidates.append((score, code))

    if not candidates:
        return ""
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def parse_received_at(message: EmailMessage) -> str:
    date_header = message.get("Date")
    if not date_header:
        return ""
    try:
        parsed = parsedate_to_datetime(date_header)
    except Exception:
        return date_header
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def header_addresses(message: EmailMessage, names: Iterable[str]) -> list[str]:
    raw_values: list[str] = []
    for name in names:
        raw_values.extend(message.get_all(name, []))
    parsed = getaddresses(raw_values)
    return [addr.lower() for _, addr in parsed if addr]


def header_message_ids(message: EmailMessage, names: Iterable[str]) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()
    for name in names:
        for raw_value in message.get_all(name, []):
            for message_id in MESSAGE_ID_RE.findall(str(raw_value)):
                key = message_id.casefold()
                if key not in seen:
                    seen.add(key)
                    values.append(message_id)
    return values


def find_hme_address(
    conn: sqlite3.Connection,
    message: EmailMessage,
    body: str,
    *,
    sent_mailbox: bool = False,
    account_username: str = "",
) -> tuple[str, str]:
    recipient_headers = [
        "To",
        "Delivered-To",
        "X-Original-To",
        "Envelope-To",
        "Apparently-To",
        "Original-Recipient",
        "Resent-To",
        "Cc",
    ]
    recipients = header_addresses(message, recipient_headers)
    if sent_mailbox:
        senders = header_addresses(message, ["From", "Sender", "Resent-From"])
        for owner_address in senders:
            for relay_address in recipients:
                route = conn.execute(
                    """
                    SELECT hme_address, recipient
                    FROM hme_outbound_routes
                    WHERE owner_address = ? AND relay_address = ?
                    """,
                    (owner_address.casefold(), relay_address.casefold()),
                ).fetchone()
                if route is not None:
                    return route["hme_address"], route["recipient"]
        known = {
            row["email"].casefold(): row["source"]
            for row in conn.execute("SELECT email, source FROM addresses").fetchall()
        }
        account = account_username.casefold()
        for email in senders:
            normalized = email.casefold()
            if normalized == account:
                continue
            if known.get(normalized) in {"icloud", "generated"}:
                return email, ", ".join(recipients)
        return "", ", ".join(recipients)

    haystack = "\n".join(
        [message.get(name, "") for name in recipient_headers] + [body]
    ).lower()

    known = conn.execute("SELECT email FROM addresses").fetchall()
    for row in known:
        email = row["email"].lower()
        if email in haystack:
            return email, ", ".join(recipients)

    for email in recipients:
        if email.endswith("@icloud.com"):
            return email, ", ".join(recipients)
    return (recipients[0] if recipients else "", ", ".join(recipients))


def message_to_record(
    conn: sqlite3.Connection,
    config: InboxConfig,
    uid: str,
    uid_validity: str,
    raw_message: bytes,
) -> dict:
    message = BytesParser(policy=policy.default).parsebytes(raw_message)
    subject = str(message.get("Subject", ""))
    sender = ", ".join(header_addresses(message, ["From"]))
    reply_to = ", ".join(header_addresses(message, ["Reply-To"]))
    message_ids = header_message_ids(message, ["Message-ID"])
    references = header_message_ids(message, ["References"])
    body, body_html = get_message_contents(message)
    sent_mailbox = config.folder.casefold() == config.sent_folder.casefold()
    hme_address, recipients = find_hme_address(
        conn,
        message,
        body,
        sent_mailbox=sent_mailbox,
        account_username=config.username,
    )
    code = None if sent_mailbox else extract_verification_code(subject, body)
    preview = normalize_space(body)[:500]
    received_at = parse_received_at(message)

    return {
        "account_key": config.account_key,
        "folder": config.folder,
        "uid": uid,
        "uid_validity": uid_validity,
        "sender": sender,
        "reply_to": reply_to,
        "recipients": recipients,
        "hme_address": hme_address,
        "subject": subject,
        "message_id_header": message_ids[0] if message_ids else "",
        "references_header": " ".join(references),
        "code": code,
        "body_preview": preview,
        "body_text": body,
        "body_html": body_html,
        "received_at": received_at,
        "created_at": utc_now(),
        "address_state": "used" if sent_mailbox else "unused",
        "address_source": "icloud" if sent_mailbox else "inbox",
        "address_note": "Seen in sent mailbox" if sent_mailbox else "Seen in inbox",
    }


def insert_message(conn: sqlite3.Connection, record: dict) -> bool:
    try:
        conn.execute(
            """
            INSERT INTO messages(
                account_key, folder, uid, uid_validity, sender, reply_to,
                recipients, hme_address, subject, message_id_header,
                references_header, code, body_preview, body_text, body_html,
                received_at, created_at
            )
            VALUES (
                :account_key, :folder, :uid, :uid_validity, :sender, :reply_to,
                :recipients, :hme_address, :subject, :message_id_header,
                :references_header, :code, :body_preview, :body_text,
                :body_html, :received_at, :created_at
            )
            """,
            record,
        )
    except sqlite3.IntegrityError:
        return False

    if record.get("hme_address"):
        upsert_address(
            conn,
            record["hme_address"],
            state=record.get("address_state", "unused"),
            source=record.get("address_source", "inbox"),
            note=record.get("address_note", "Seen in inbox"),
        )
    conn.commit()
    return True


def _selected_uid_validity(mailbox: imaplib.IMAP4) -> str:
    _, values = mailbox.response("UIDVALIDITY")
    if not values or not values[-1]:
        raise RuntimeError("IMAP server did not return UIDVALIDITY")
    return _imap_uint32(values[-1], "UIDVALIDITY")


def _prepare_message_epoch(
    conn: sqlite3.Connection, config: InboxConfig, uid_validity: str
) -> None:
    conn.execute(
        """
        DELETE FROM message_operations
        WHERE message_id IN (
            SELECT id FROM messages WHERE account_key = ? AND folder = ?
        )
        """,
        (config.legacy_account_key, config.folder),
    )
    conn.execute(
        "DELETE FROM messages WHERE account_key = ? AND folder = ?",
        (config.legacy_account_key, config.folder),
    )
    conn.commit()
    rows = conn.execute(
        """
        SELECT DISTINCT uid_validity
        FROM messages
        WHERE account_key = ? AND folder = ?
        """,
        (config.account_key, config.folder),
    ).fetchall()
    if rows and any(row["uid_validity"] != uid_validity for row in rows):
        conn.execute(
            """
            DELETE FROM message_operations
            WHERE message_id IN (
                SELECT id FROM messages WHERE account_key = ? AND folder = ?
            )
            """,
            (config.account_key, config.folder),
        )
        conn.execute(
            "DELETE FROM messages WHERE account_key = ? AND folder = ?",
            (config.account_key, config.folder),
        )
        conn.commit()


def _remove_missing_messages(
    conn: sqlite3.Connection, config: InboxConfig, server_uids: set[str]
) -> None:
    local_rows = {
        row["uid"]: row["id"]
        for row in conn.execute(
            """
            SELECT id, uid
            FROM messages
            WHERE account_key = ? AND folder = ?
            """,
            (config.account_key, config.folder),
        ).fetchall()
    }
    active_message_ids = {
        row["message_id"]
        for row in conn.execute(
            """
            SELECT message_id
            FROM message_operations
            WHERE owner_token IS NOT NULL AND lease_until > ?
            """,
            (time.time(),),
        ).fetchall()
    }
    missing_uids = {
        uid
        for uid, message_id in local_rows.items()
        if uid not in server_uids and message_id not in active_message_ids
    }
    if missing_uids:
        conn.executemany(
            "DELETE FROM message_operations WHERE message_id = ?",
            [(local_rows[uid],) for uid in sorted(missing_uids)],
        )
        conn.executemany(
            """
            DELETE FROM messages
            WHERE account_key = ? AND folder = ? AND uid = ?
            """,
            [(config.account_key, config.folder, uid) for uid in sorted(missing_uids)],
        )
        conn.commit()


def sync_inbox(
    config: InboxConfig,
    db_file: str = DEFAULT_DB_FILE,
    limit: int = 50,
    timeout: int = DEFAULT_IMAP_TIMEOUT_SECONDS,
    *,
    cancel_check: Callable[[], bool] | None = None,
    mailbox_observer: Callable[[imaplib.IMAP4 | None], None] | None = None,
) -> list[dict]:
    _raise_if_sync_cancelled(cancel_check)
    conn = connect_db(db_file)
    mailbox = None
    try:
        mailbox = (
            imaplib.IMAP4_SSL(config.host, config.port, timeout=timeout)
            if config.use_ssl
            else imaplib.IMAP4(config.host, config.port, timeout=timeout)
        )
        if mailbox_observer is not None:
            mailbox_observer(mailbox)
        _raise_if_sync_cancelled(cancel_check)
        mailbox.login(config.username, config.password)
        _raise_if_sync_cancelled(cancel_check)
        status, _ = mailbox.select(_mailbox_argument(config.folder), readonly=True)
        if status != "OK":
            raise RuntimeError(f"Could not select IMAP folder: {config.folder}")
        _raise_if_sync_cancelled(cancel_check)
        uid_validity = _selected_uid_validity(mailbox)

        status, data = mailbox.uid("search", None, "ALL")
        if status != "OK":
            raise RuntimeError("IMAP search failed")
        _raise_if_sync_cancelled(cancel_check)

        raw_uids: list[bytes] = []
        for value in data or []:
            if value is None:
                continue
            if not isinstance(value, bytes):
                raise RuntimeError("IMAP SEARCH returned an invalid UID list")
            raw_uids.extend(value.split())
        validated_uids = [
            (raw_uid, _imap_uint32(raw_uid, "SEARCH UID")) for raw_uid in raw_uids
        ]
        server_uids = {uid for _, uid in validated_uids}

        _raise_if_sync_cancelled(cancel_check)
        _prepare_message_epoch(conn, config, uid_validity)
        if config.folder.casefold() == config.sent_folder.casefold():
            conn.execute(
                "UPDATE messages SET code = NULL WHERE account_key = ? AND folder = ?",
                (config.account_key, config.folder),
            )
            conn.commit()
        _remove_missing_messages(conn, config, server_uids)
        existing_rows = conn.execute(
            """
            SELECT uid, body_text, body_html, message_id_header
            FROM messages
            WHERE account_key = ? AND folder = ?
            """,
            (config.account_key, config.folder),
        ).fetchall()
        existing_uids = {row["uid"] for row in existing_rows}
        new_uids = [
            (raw_uid, uid)
            for raw_uid, uid in validated_uids
            if uid not in existing_uids
        ]
        incomplete_uids = {
            row["uid"]
            for row in existing_rows
            if row["body_text"] is None
            or row["body_html"] is None
            or row["message_id_header"] is None
        }
        body_uids = [
            (raw_uid, uid)
            for raw_uid, uid in validated_uids
            if uid in incomplete_uids
        ]
        if limit > 0:
            new_uids = new_uids[-limit:]
            body_uids = body_uids[-limit:]
        uids = new_uids + body_uids

        inserted: list[dict] = []
        for raw_uid, uid in uids:
            _raise_if_sync_cancelled(cancel_check)
            status, msg_data = mailbox.uid("fetch", raw_uid, "(BODY.PEEK[])")
            if status != "OK" or not msg_data:
                raise RuntimeError(f"IMAP fetch failed for UID {uid}")
            _raise_if_sync_cancelled(cancel_check)

            raw_message = b""
            for part in msg_data:
                if isinstance(part, tuple):
                    raw_message += part[1]
            if not raw_message:
                raise RuntimeError(f"IMAP returned no message content for UID {uid}")

            record = message_to_record(conn, config, uid, uid_validity, raw_message)
            if uid in existing_uids:
                conn.execute(
                    """
                    UPDATE messages
                    SET body_text = ?, body_html = ?, sender = ?, reply_to = ?, recipients = ?,
                        hme_address = ?, subject = ?, message_id_header = ?,
                        references_header = ?, code = ?, received_at = ?
                    WHERE account_key = ? AND folder = ? AND uid = ?
                    """,
                    (
                        record["body_text"],
                        record["body_html"],
                        record["sender"],
                        record["reply_to"],
                        record["recipients"],
                        record["hme_address"],
                        record["subject"],
                        record["message_id_header"],
                        record["references_header"],
                        record["code"],
                        record["received_at"],
                        config.account_key,
                        config.folder,
                        uid,
                    ),
                )
                conn.commit()
            elif insert_message(conn, record):
                inserted.append(record)
        _raise_if_sync_cancelled(cancel_check)
        return inserted
    finally:
        if mailbox is not None:
            try:
                mailbox.logout()
            except Exception:
                pass
        if mailbox_observer is not None:
            mailbox_observer(None)
        conn.close()


def _imap_capabilities(mailbox: imaplib.IMAP4) -> set[str]:
    status, values = mailbox.capability()
    if status != "OK" or not values:
        raise RuntimeError("Could not read IMAP capabilities")
    raw = b" ".join(
        value
        if isinstance(value, bytes)
        else str(value).encode("ascii", errors="ignore")
        for value in values
    )
    return {item.upper() for item in raw.decode("ascii", errors="ignore").split()}


def _encode_imap_mailbox(value: str) -> str:
    encoded: list[str] = []
    unicode_run: list[str] = []

    def flush_unicode() -> None:
        if not unicode_run:
            return
        raw = "".join(unicode_run).encode("utf-16be")
        token = base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",")
        encoded.append(f"&{token}-")
        unicode_run.clear()

    for character in value:
        if " " <= character <= "~":
            flush_unicode()
            encoded.append("&-" if character == "&" else character)
        else:
            unicode_run.append(character)
    flush_unicode()
    return "".join(encoded)


def _mailbox_argument(value: str) -> str:
    if not value or any(character in value for character in "\r\n\x00"):
        raise ValueError("IMAP folder contains invalid characters")
    encoded = _encode_imap_mailbox(value)
    if re.fullmatch(r"[A-Za-z0-9._/-]+", encoded):
        return encoded
    escaped = encoded.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _require_imap_ok(status: str, action: str) -> None:
    if status != "OK":
        raise RuntimeError(f"IMAP server could not {action}")


def _imap_uint32(
    value: object,
    label: str,
    error_type: type[Exception] = RuntimeError,
) -> str:
    try:
        text = (
            value.decode("ascii", errors="strict")
            if isinstance(value, bytes)
            else str(value)
        ).strip()
    except (UnicodeDecodeError, UnicodeEncodeError) as exc:
        raise error_type(f"IMAP {label} is invalid") from exc
    if not re.fullmatch(r"[1-9][0-9]{0,9}", text):
        raise error_type(f"IMAP {label} is invalid")
    if int(text) > IMAP_UINT32_MAX:
        raise error_type(f"IMAP {label} is out of range")
    return text


def _ensure_writable_mailbox(mailbox: imaplib.IMAP4) -> None:
    _, values = mailbox.response("READ-ONLY")
    # imaplib returns ("READ-ONLY", [None]) when that response code is absent.
    if any(value is not None for value in values or []):
        raise ImapCapabilityError("The selected IMAP folder is read-only")


def _ensure_mailbox_exists(mailbox: imaplib.IMAP4, folder: str) -> None:
    if any(character in folder for character in "*%"):
        raise ValueError("IMAP trash folder cannot contain wildcard characters")
    status, values = mailbox.list('""', _mailbox_argument(folder))
    _require_imap_ok(status, f"find trash folder {folder}")
    if not values or not any(value for value in values):
        raise ValueError(f"IMAP trash folder does not exist: {folder}")


def _uid_exists(mailbox: imaplib.IMAP4, uid: str) -> bool:
    status, values = mailbox.uid("SEARCH", None, "UID", uid)
    _require_imap_ok(status, f"verify message UID {uid}")
    returned_uids: set[str] = set()
    for value in values or []:
        if value is None:
            continue
        text = (
            value.decode("ascii", errors="strict")
            if isinstance(value, bytes)
            else str(value)
        )
        for returned_uid in text.split():
            returned_uids.add(_imap_uint32(returned_uid, "SEARCH UID"))
    return uid in returned_uids


def _copyuid_result(mailbox: imaplib.IMAP4, source_uid: str) -> tuple[str, str]:
    response_code, values = mailbox.response("COPYUID")
    if response_code is None or not values:
        raise MessageOperationUnknownError(
            "IMAP COPY succeeded without COPYUID; the source message was retained to avoid a duplicate retry"
        )
    raw_value = next((value for value in reversed(values) if value), None)
    if raw_value is None:
        raise MessageOperationUnknownError(
            "IMAP COPY succeeded without COPYUID; the source message was retained to avoid a duplicate retry"
        )
    try:
        text = (
            raw_value.decode("ascii", errors="strict")
            if isinstance(raw_value, bytes)
            else str(raw_value)
        ).strip()
    except (UnicodeDecodeError, UnicodeEncodeError) as exc:
        raise MessageOperationUnknownError(
            "IMAP COPY returned a non-ASCII COPYUID; the source message was retained"
        ) from exc
    parts = text.split()
    if parts and parts[0].upper() == "COPYUID":
        parts = parts[1:]
    if len(parts) != 3:
        raise MessageOperationUnknownError(
            "IMAP COPY returned an ambiguous COPYUID; the source message was retained"
        )
    destination_uid_validity = _imap_uint32(
        parts[0], "COPYUID UIDVALIDITY", MessageOperationUnknownError
    )
    copied_source_uid = _single_uid_from_set(parts[1], "COPYUID source UID set")
    destination_uid = _single_uid_from_set(parts[2], "COPYUID destination UID set")
    if copied_source_uid != source_uid:
        raise MessageOperationUnknownError(
            "IMAP COPYUID did not match the selected source message; the source message was retained"
        )
    return destination_uid_validity, destination_uid


def _single_uid_from_set(value: str, label: str) -> str:
    candidate: Optional[str] = None
    for item in value.split(","):
        bounds = item.split(":")
        if len(bounds) == 1:
            current = _imap_uint32(bounds[0], label, MessageOperationUnknownError)
        elif len(bounds) == 2:
            start = _imap_uint32(bounds[0], label, MessageOperationUnknownError)
            end = _imap_uint32(bounds[1], label, MessageOperationUnknownError)
            if start != end:
                raise MessageOperationUnknownError(
                    f"IMAP {label} contains more than one UID"
                )
            current = start
        else:
            raise MessageOperationUnknownError(f"IMAP {label} is invalid")
        if candidate is None:
            candidate = current
        elif candidate != current:
            raise MessageOperationUnknownError(
                f"IMAP {label} contains more than one UID"
            )
    if candidate is None:
        raise MessageOperationUnknownError(f"IMAP {label} is empty")
    return candidate


def _claim_message_operation(
    conn: sqlite3.Connection,
    config: InboxConfig,
    message_id: int,
    action: str,
    owner_token: str,
    allowed_account_keys: frozenset[str] | None = None,
) -> tuple[dict, dict]:
    now = time.time()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT id, account_key, folder, uid, uid_validity
            FROM messages
            WHERE id = ?
            """,
            (message_id,),
        ).fetchone()
        if row is None:
            raise MessageNotFoundError("Message was not found")
        if (
            allowed_account_keys is not None
            and row["account_key"] not in allowed_account_keys
        ):
            raise MessageNotFoundError("Message was not found")
        if row["account_key"] != config.account_key_for(row["folder"]):
            raise StaleMessageReferenceError(
                "The message belongs to a different inbox configuration. Re-sync first."
            )
        uid = _imap_uint32(row["uid"], "stored UID", StaleMessageReferenceError)
        if not row["uid_validity"]:
            raise StaleMessageReferenceError(
                "The message has no UIDVALIDITY. Re-sync the inbox first."
            )
        uid_validity = _imap_uint32(
            row["uid_validity"],
            "stored UIDVALIDITY",
            StaleMessageReferenceError,
        )
        operation = conn.execute(
            "SELECT * FROM message_operations WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        expected_identity = (
            row["account_key"],
            row["folder"],
            uid_validity,
            uid,
        )
        if operation is not None:
            operation_identity = (
                operation["account_key"],
                operation["source_folder"],
                operation["source_uid_validity"],
                operation["source_uid"],
            )
            if operation["action"] != action or operation_identity != expected_identity:
                raise MessageOperationConflictError(
                    "A different message operation is already pending; reload before retrying"
                )
            if operation["owner_token"] and operation["lease_until"] > now:
                raise MessageOperationInProgressError(
                    "Another request is already processing this message"
                )
            if operation["state"] in {"copying", "copy_unknown"}:
                raise MessageOperationUnknownError(
                    "A previous trash copy could not be verified; inspect the server mailbox before retrying"
                )
            conn.execute(
                """
                UPDATE message_operations
                SET owner_token = ?, lease_until = ?, updated_at = ?
                WHERE message_id = ?
                """,
                (
                    owner_token,
                    now + MESSAGE_OPERATION_LEASE_SECONDS,
                    utc_now(),
                    message_id,
                ),
            )
        else:
            if (
                action == "trash"
                and row["folder"].casefold() == config.trash_folder.casefold()
            ):
                raise ValueError("Message is already in the configured trash folder")
            conn.execute(
                """
                INSERT INTO message_operations(
                    message_id, action, account_key, source_folder,
                    source_uid_validity, source_uid, destination_folder,
                    state, owner_token, lease_until, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'claimed', ?, ?, ?)
                """,
                (
                    message_id,
                    action,
                    row["account_key"],
                    row["folder"],
                    uid_validity,
                    uid,
                    config.trash_folder if action == "trash" else None,
                    owner_token,
                    now + MESSAGE_OPERATION_LEASE_SECONDS,
                    utc_now(),
                ),
            )
        conn.commit()
        claimed = conn.execute(
            "SELECT * FROM message_operations WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        return dict(row) | {"uid": uid, "uid_validity": uid_validity}, dict(claimed)
    except Exception:
        conn.rollback()
        raise


def _set_operation_state(
    conn: sqlite3.Connection,
    message_id: int,
    owner_token: str,
    state: str,
    *,
    destination_uid_validity: Optional[str] = None,
    destination_uid: Optional[str] = None,
    release: bool = False,
) -> None:
    cursor = conn.execute(
        """
        UPDATE message_operations
        SET state = ?,
            destination_uid_validity = COALESCE(?, destination_uid_validity),
            destination_uid = COALESCE(?, destination_uid),
            owner_token = ?,
            lease_until = ?,
            updated_at = ?
        WHERE message_id = ? AND owner_token = ?
        """,
        (
            state,
            destination_uid_validity,
            destination_uid,
            None if release else owner_token,
            0 if release else time.time() + MESSAGE_OPERATION_LEASE_SECONDS,
            utc_now(),
            message_id,
            owner_token,
        ),
    )
    conn.commit()
    if cursor.rowcount != 1:
        raise MessageOperationInProgressError(
            "The message operation lease was lost before completion"
        )


def _release_owned_operation(
    conn: sqlite3.Connection, message_id: int, owner_token: str
) -> None:
    operation = conn.execute(
        """
        SELECT state FROM message_operations
        WHERE message_id = ? AND owner_token = ?
        """,
        (message_id, owner_token),
    ).fetchone()
    if operation is None:
        return
    next_state = (
        "copy_unknown" if operation["state"] == "copying" else operation["state"]
    )
    conn.execute(
        """
        UPDATE message_operations
        SET state = ?, owner_token = NULL, lease_until = 0, updated_at = ?
        WHERE message_id = ? AND owner_token = ?
        """,
        (next_state, utc_now(), message_id, owner_token),
    )
    conn.commit()


def _finish_local_message_deletion(
    conn: sqlite3.Connection,
    message: dict,
) -> None:
    try:
        conn.execute("BEGIN IMMEDIATE")
        operation = conn.execute(
            "SELECT state FROM message_operations WHERE message_id = ?",
            (message["id"],),
        ).fetchone()
        if operation is not None and operation["state"] != "source_expunged":
            raise RuntimeError("Server deletion has not been confirmed")
        conn.execute(
            """
            DELETE FROM messages
            WHERE id = ? AND account_key = ? AND folder = ?
                AND uid = ? AND uid_validity = ?
            """,
            (
                message["id"],
                message["account_key"],
                message["folder"],
                message["uid"],
                message["uid_validity"],
            ),
        )
        conn.execute(
            "DELETE FROM message_operations WHERE message_id = ?",
            (message["id"],),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def resolve_message_operation(
    config: InboxConfig,
    message_id: int,
    *,
    resolution: str,
    destination_folder: str,
    operation_updated_at: str,
    db_file: str = DEFAULT_DB_FILE,
    allowed_account_keys: Iterable[str] | None = None,
) -> None:
    if resolution not in MESSAGE_OPERATION_RESOLUTIONS:
        raise ValueError(f"Unsupported message operation resolution: {resolution}")

    conn = connect_db(db_file)
    try:
        conn.execute("BEGIN IMMEDIATE")
        message = conn.execute(
            """
            SELECT id, account_key, folder, uid, uid_validity
            FROM messages
            WHERE id = ?
            """,
            (message_id,),
        ).fetchone()
        if message is None:
            raise MessageNotFoundError("Message was not found")
        if (
            allowed_account_keys is not None
            and message["account_key"] not in frozenset(allowed_account_keys)
        ):
            raise MessageNotFoundError("Message was not found")
        if message["account_key"] != config.account_key_for(message["folder"]):
            raise StaleMessageReferenceError(
                "The message belongs to a different inbox configuration. Re-sync first."
            )
        operation = conn.execute(
            "SELECT * FROM message_operations WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        if operation is None or operation["action"] != "trash":
            raise ValueError("This message has no unresolved trash operation")
        if operation["owner_token"] and operation["lease_until"] > time.time():
            raise MessageOperationInProgressError(
                "The message operation is still running; wait before resolving it"
            )
        if operation["state"] not in {"copying", "copy_unknown"}:
            raise ValueError("This message operation does not need manual resolution")
        if (
            operation["destination_folder"] != destination_folder
            or operation["updated_at"] != operation_updated_at
        ):
            raise MessageOperationConflictError(
                "The message operation changed; reload it before resolving"
            )

        next_state = "copy_confirmed" if resolution == "copied" else "claimed"
        cursor = conn.execute(
            """
            UPDATE message_operations
            SET state = ?, destination_uid_validity = NULL,
                destination_uid = NULL, owner_token = NULL,
                lease_until = 0, updated_at = ?
            WHERE message_id = ? AND destination_folder = ? AND updated_at = ?
                AND state IN ('copying', 'copy_unknown')
            """,
            (
                next_state,
                utc_now(),
                message_id,
                destination_folder,
                operation_updated_at,
            ),
        )
        if cursor.rowcount != 1:
            raise MessageOperationConflictError(
                "The message operation changed; reload it before resolving"
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_message(
    config: InboxConfig,
    message_id: int,
    *,
    action: str,
    db_file: str = DEFAULT_DB_FILE,
    timeout: int = DEFAULT_IMAP_TIMEOUT_SECONDS,
    allowed_account_keys: Iterable[str] | None = None,
) -> MessageDeletion:
    if action not in MESSAGE_DELETE_ACTIONS:
        raise ValueError(f"Unsupported message deletion action: {action}")

    conn = connect_db(db_file)
    mailbox = None
    owner_token = secrets.token_hex(16)
    operation_owned = False
    try:
        message, operation = _claim_message_operation(
            conn,
            config,
            message_id,
            action,
            owner_token,
            None
            if allowed_account_keys is None
            else frozenset(allowed_account_keys),
        )
        operation_owned = True
        state = operation["state"]
        if state == "source_expunged":
            _finish_local_message_deletion(conn, message)
            operation_owned = False
            return MessageDeletion(
                message_id=message_id,
                action=action,
                folder=message["folder"],
                uid=message["uid"],
            )

        mailbox = (
            imaplib.IMAP4_SSL(config.host, config.port, timeout=timeout)
            if config.use_ssl
            else imaplib.IMAP4(config.host, config.port, timeout=timeout)
        )
        mailbox.login(config.username, config.password)
        capabilities = _imap_capabilities(mailbox)
        if "UIDPLUS" not in capabilities:
            raise ImapCapabilityError(
                "The IMAP server does not support UIDPLUS, so one-message deletion is unavailable"
            )

        status, _ = mailbox.select(_mailbox_argument(message["folder"]), readonly=False)
        _require_imap_ok(status, f"select folder {message['folder']}")
        _ensure_writable_mailbox(mailbox)
        current_uid_validity = _selected_uid_validity(mailbox)
        if current_uid_validity != message["uid_validity"]:
            raise StaleMessageReferenceError(
                "The mailbox UIDVALIDITY changed. Re-sync before deleting this message."
            )

        uid = message["uid"]
        source_exists = _uid_exists(mailbox, uid)
        if not source_exists:
            if action == "trash" and state == "claimed":
                raise StaleMessageReferenceError(
                    "The source message no longer exists. Re-sync before moving it to trash."
                )
            _set_operation_state(conn, message_id, owner_token, "source_expunged")
            state = "source_expunged"

        if action == "trash" and state == "claimed":
            destination_folder = operation["destination_folder"]
            _ensure_mailbox_exists(mailbox, destination_folder)
            _set_operation_state(conn, message_id, owner_token, "copying")
            state = "copying"
            status, _ = mailbox.uid("COPY", uid, _mailbox_argument(destination_folder))
            if status != "OK":
                _set_operation_state(
                    conn, message_id, owner_token, "claimed", release=True
                )
                operation_owned = False
                _require_imap_ok(status, "copy message to trash")
            try:
                destination_uid_validity, destination_uid = _copyuid_result(
                    mailbox, uid
                )
            except Exception:
                _set_operation_state(
                    conn,
                    message_id,
                    owner_token,
                    "copy_unknown",
                    release=True,
                )
                operation_owned = False
                raise
            _set_operation_state(
                conn,
                message_id,
                owner_token,
                "copy_confirmed",
                destination_uid_validity=destination_uid_validity,
                destination_uid=destination_uid,
            )
            state = "copy_confirmed"

        if state in {"claimed", "copy_confirmed"}:
            status, _ = mailbox.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)")
            _require_imap_ok(status, "mark message for deletion")
            _set_operation_state(conn, message_id, owner_token, "source_marked")
            state = "source_marked"

        if state == "source_marked":
            status, _ = mailbox.uid("EXPUNGE", uid)
            _require_imap_ok(status, "permanently remove the selected message")
            if _uid_exists(mailbox, uid):
                raise RuntimeError(
                    "The source message still exists after UID EXPUNGE; the local record was retained"
                )
            _set_operation_state(conn, message_id, owner_token, "source_expunged")
            state = "source_expunged"

        if state != "source_expunged":
            raise RuntimeError(
                "The server message operation did not reach a final state"
            )
        _finish_local_message_deletion(conn, message)
        operation_owned = False
        return MessageDeletion(
            message_id=message_id,
            action=action,
            folder=message["folder"],
            uid=uid,
        )
    except Exception:
        if operation_owned:
            try:
                _release_owned_operation(conn, message_id, owner_token)
            except Exception:
                pass
        raise
    finally:
        if mailbox is not None:
            try:
                mailbox.logout()
            except Exception:
                pass
        conn.close()


def _account_key_filter(
    column: str,
    account_keys: Iterable[str] | None,
) -> tuple[str, list[str]]:
    if account_keys is None:
        return "", []
    keys = tuple(
        dict.fromkeys(
            key for key in account_keys if isinstance(key, str) and key
        )
    )
    if not keys:
        return "0 = 1", []
    placeholders = ",".join("?" for _ in keys)
    return f"{column} IN ({placeholders})", list(keys)


def list_messages(
    conn: sqlite3.Connection,
    only_codes: bool = False,
    limit: int = 50,
    query: str = "",
    folder: str | None = None,
    account_keys: Iterable[str] | None = None,
) -> list[sqlite3.Row]:
    clauses: list[str] = []
    parameters: list[object] = []
    if only_codes:
        clauses.append("m.code IS NOT NULL AND m.code != ''")
    if folder is not None:
        clauses.append("m.folder = ?")
        parameters.append(folder)
    account_clause, account_parameters = _account_key_filter(
        "m.account_key",
        account_keys,
    )
    if account_clause:
        clauses.append(account_clause)
        parameters.extend(account_parameters)
    if query:
        escaped = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        pattern = f"%{escaped}%"
        search_columns = (
            "m.folder",
            "m.sender",
            "m.recipients",
            "m.hme_address",
            "m.subject",
            "m.code",
            "m.body_preview",
            "m.body_text",
            "m.received_at",
        )
        clauses.append(
            "("
            + " OR ".join(
                f"COALESCE({column}, '') LIKE ? ESCAPE '!'" for column in search_columns
            )
            + ")"
        )
        parameters.extend([pattern] * len(search_columns))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    parameters.append(limit)
    return conn.execute(
        f"""
        SELECT m.id, m.folder, m.received_at, m.hme_address, m.sender,
            m.recipients,
            m.subject, m.code, m.body_preview,
            op.action AS operation_action,
            op.state AS operation_state,
            op.destination_folder AS operation_destination_folder,
            op.lease_until AS operation_lease_until,
            op.updated_at AS operation_updated_at
        FROM messages AS m
        LEFT JOIN message_operations AS op ON op.message_id = m.id
        {where}
        ORDER BY COALESCE(m.received_at, m.created_at) DESC
        LIMIT ?
        """,
        parameters,
    ).fetchall()


def get_message_detail(
    conn: sqlite3.Connection,
    message_id: int,
    account_keys: Iterable[str] | None = None,
) -> sqlite3.Row | None:
    clauses = ["id = ?"]
    parameters: list[object] = [message_id]
    account_clause, account_parameters = _account_key_filter(
        "account_key",
        account_keys,
    )
    if account_clause:
        clauses.append(account_clause)
        parameters.extend(account_parameters)
    return conn.execute(
        f"""
        SELECT id, folder, received_at, hme_address, sender, recipients,
            reply_to, subject, code, body_preview, body_text, body_html,
            uid, message_id_header, references_header
        FROM messages
        WHERE {' AND '.join(clauses)}
        """,
        parameters,
    ).fetchone()


def get_message_reply_context(
    conn: sqlite3.Connection,
    message_id: int,
    account_keys: Iterable[str] | None = None,
) -> sqlite3.Row | None:
    clauses = ["id = ?"]
    parameters: list[object] = [message_id]
    account_clause, account_parameters = _account_key_filter(
        "account_key",
        account_keys,
    )
    if account_clause:
        clauses.append(account_clause)
        parameters.extend(account_parameters)
    return conn.execute(
        f"""
        SELECT id, folder, uid, sender, reply_to, hme_address, subject,
            message_id_header, references_header
        FROM messages
        WHERE {' AND '.join(clauses)}
        """,
        parameters,
    ).fetchone()


def export_csv_files(
    db_file: str = DEFAULT_DB_FILE, export_dir: str = DEFAULT_EXPORT_DIR
) -> dict[str, Path]:
    conn = connect_db(db_file)
    out_dir = Path(export_dir)
    out_dir.mkdir(exist_ok=True)

    outputs = {
        "addresses": out_dir / "addresses.csv",
        "messages": out_dir / "messages.csv",
    }
    queries = {
        "addresses": "SELECT email, label, state, source, note, created_at, updated_at FROM addresses ORDER BY updated_at DESC",
        "messages": "SELECT folder, received_at, hme_address, sender, recipients, subject, code, body_preview FROM messages ORDER BY COALESCE(received_at, created_at) DESC",
    }
    try:
        for key, query in queries.items():
            cursor = conn.execute(query)
            rows = cursor.fetchall()
            with outputs[key].open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                columns = [column[0] for column in cursor.description or ()]
                writer.writerow(columns)
                for row in rows:
                    writer.writerow([row[column] for column in columns])
            secure_private_file(outputs[key])
        return outputs
    finally:
        conn.close()
