import json
import re
import smtplib
import ssl
from contextlib import suppress
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Iterable

from hidemyemail_generator.security import (
    protect_local_secret,
    reveal_local_secret,
    write_private_json,
)


DEFAULT_SMTP_CONFIG_FILE = "smtp_config.json"
DEFAULT_SMTP_TIMEOUT_SECONDS = 30
SMTP_SECURITY_MODES = ("starttls", "ssl")
SMTP_CONTENT_TYPE_RE = re.compile(
    r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}$",
    re.IGNORECASE,
)
SMTP_CONTENT_ID_RE = re.compile(
    r"^[a-z0-9][a-z0-9._-]{0,126}@[a-z0-9][a-z0-9.-]{0,126}$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    username: str
    password: str
    security: str = "starttls"

    def __post_init__(self) -> None:
        if not isinstance(self.host, str) or not self.host:
            raise ValueError("SMTP host is required")
        if len(self.host) > 255 or any(char in self.host for char in "\r\n\x00"):
            raise ValueError("SMTP host is invalid")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("SMTP port must be between 1 and 65535")
        if not isinstance(self.username, str) or not self.username:
            raise ValueError("SMTP username is required")
        if len(self.username) > 320 or any(
            char in self.username for char in "\r\n\x00"
        ):
            raise ValueError("SMTP username contains invalid characters")
        if not isinstance(self.password, str) or not self.password:
            raise ValueError("SMTP password is required")
        if len(self.password) > 4096:
            raise ValueError("SMTP password is too long")
        if (
            not isinstance(self.security, str)
            or self.security not in SMTP_SECURITY_MODES
        ):
            raise ValueError("SMTP security must be starttls or ssl")


@dataclass(frozen=True)
class SmtpDelivery:
    message_id: str
    accepted: int
    rejected: int
    rejected_addresses: tuple[str, ...] = ()


@dataclass(frozen=True)
class SmtpAttachment:
    filename: str
    content_type: str
    data: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.filename, str) or not self.filename.strip():
            raise ValueError("Attachment filename is required")
        filename = self.filename.strip()
        if (
            len(filename) > 255
            or filename in {".", ".."}
            or "/" in filename
            or "\\" in filename
            or any(ord(char) < 32 or ord(char) == 127 for char in filename)
        ):
            raise ValueError("Attachment filename is invalid")
        if not isinstance(self.content_type, str):
            raise ValueError("Attachment content type is invalid")
        content_type = self.content_type.strip().lower()
        if not SMTP_CONTENT_TYPE_RE.fullmatch(content_type):
            raise ValueError("Attachment content type is invalid")
        if not isinstance(self.data, bytes):
            raise ValueError("Attachment data must be bytes")
        object.__setattr__(self, "filename", filename)
        object.__setattr__(self, "content_type", content_type)


@dataclass(frozen=True)
class SmtpInlineImage(SmtpAttachment):
    content_id: str

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.content_type.startswith("image/"):
            raise ValueError("Inline content must be an image")
        if not isinstance(self.content_id, str):
            raise ValueError("Inline image content ID is invalid")
        content_id = self.content_id.strip()
        if not SMTP_CONTENT_ID_RE.fullmatch(content_id):
            raise ValueError("Inline image content ID is invalid")
        object.__setattr__(self, "content_id", content_id)


def load_smtp_config(
    config_file: str | Path = DEFAULT_SMTP_CONFIG_FILE,
) -> SmtpConfig:
    path = Path(config_file)
    if not path.exists():
        raise FileNotFoundError(
            f'No "{config_file}" found. Configure SMTP in the web console first.'
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("The saved SMTP configuration must be an object")
    port = data.get("port", 587)
    if type(port) is not int:
        raise ValueError("The saved SMTP port must be an integer")
    host = data["host"]
    username = data["username"]
    password = data["password"]
    security = data.get("security", "starttls")
    if not all(
        isinstance(value, str) for value in (host, username, password, security)
    ):
        raise ValueError("The saved SMTP configuration contains invalid fields")
    return SmtpConfig(
        host=host.strip(),
        port=port,
        username=username.strip(),
        password=reveal_local_secret(password),
        security=security.strip().lower(),
    )


def save_smtp_config(
    config: SmtpConfig,
    config_file: str | Path = DEFAULT_SMTP_CONFIG_FILE,
) -> None:
    write_private_json(
        config_file,
        {
            "host": config.host,
            "port": config.port,
            "username": config.username,
            "password": protect_local_secret(config.password),
            "security": config.security,
        },
    )


def _close_smtp(client: smtplib.SMTP) -> None:
    try:
        client.quit()
    except Exception:
        with suppress(Exception):
            client.close()


def _connect_smtp(config: SmtpConfig) -> smtplib.SMTP:
    context = ssl.create_default_context()
    client = (
        smtplib.SMTP_SSL(
            config.host,
            config.port,
            timeout=DEFAULT_SMTP_TIMEOUT_SECONDS,
            context=context,
        )
        if config.security == "ssl"
        else smtplib.SMTP(
            config.host,
            config.port,
            timeout=DEFAULT_SMTP_TIMEOUT_SECONDS,
        )
    )

    try:
        if config.security == "starttls":
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        client.login(config.username, config.password)
    except Exception:
        _close_smtp(client)
        raise
    return client


def check_smtp_connection(config: SmtpConfig) -> None:
    client = _connect_smtp(config)
    _close_smtp(client)


def _clean_recipients(values: Iterable[str]) -> list[str]:
    recipients = []
    for value in values:
        address = str(value).strip()
        if not address or any(char in address for char in "\r\n"):
            raise ValueError("Recipient contains invalid characters")
        recipients.append(address)
    return recipients


def send_smtp_message(
    config: SmtpConfig,
    *,
    to: Iterable[str],
    subject: str,
    body: str,
    cc: Iterable[str] = (),
    bcc: Iterable[str] = (),
    html_body: str | None = None,
    attachments: Iterable[SmtpAttachment] = (),
    inline_images: Iterable[SmtpInlineImage] = (),
) -> SmtpDelivery:
    to_addresses = _clean_recipients(to)
    cc_addresses = _clean_recipients(cc)
    bcc_addresses = _clean_recipients(bcc)
    recipients = [*to_addresses, *cc_addresses, *bcc_addresses]
    if not to_addresses:
        raise ValueError("At least one recipient is required")
    if any(char in subject for char in "\r\n"):
        raise ValueError("Subject contains invalid characters")
    if html_body is not None and (
        not isinstance(html_body, str) or not html_body.strip()
    ):
        raise ValueError("HTML body must contain text")
    attachment_values = list(attachments)
    if not all(isinstance(item, SmtpAttachment) for item in attachment_values):
        raise ValueError("Attachments must be SmtpAttachment instances")
    inline_image_values = list(inline_images)
    if not all(isinstance(item, SmtpInlineImage) for item in inline_image_values):
        raise ValueError("Inline images must be SmtpInlineImage instances")
    if inline_image_values and html_body is None:
        raise ValueError("Inline images require an HTML body")

    message = EmailMessage()
    sender_domain = config.username.rsplit("@", 1)[-1]
    message_id = make_msgid(domain=sender_domain)
    message["Message-ID"] = message_id
    message["Date"] = formatdate(localtime=False)
    message["From"] = config.username
    message["To"] = ", ".join(to_addresses)
    if cc_addresses:
        message["Cc"] = ", ".join(cc_addresses)
    message["Subject"] = subject
    message.set_content(body)
    if html_body is not None:
        message.add_alternative(html_body, subtype="html")
        html_part = message.get_payload()[-1]
        for image in inline_image_values:
            maintype, subtype = image.content_type.split("/", 1)
            html_part.add_related(
                image.data,
                maintype=maintype,
                subtype=subtype,
                cid=f"<{image.content_id}>",
                disposition="inline",
                filename=image.filename,
            )
    for attachment in attachment_values:
        maintype, subtype = attachment.content_type.split("/", 1)
        message.add_attachment(
            attachment.data,
            maintype=maintype,
            subtype=subtype,
            filename=attachment.filename,
        )

    client = _connect_smtp(config)
    try:
        refused = client.send_message(
            message,
            from_addr=config.username,
            to_addrs=recipients,
        )
    finally:
        _close_smtp(client)
    rejected_addresses = tuple(str(address) for address in (refused or {}))
    refused_count = len(rejected_addresses)
    accepted_count = len(recipients) - refused_count
    if accepted_count <= 0:
        raise smtplib.SMTPRecipientsRefused(refused)
    return SmtpDelivery(
        message_id=message_id,
        accepted=accepted_count,
        rejected=refused_count,
        rejected_addresses=rejected_addresses,
    )
