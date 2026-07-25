import json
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
) -> SmtpDelivery:
    to_addresses = _clean_recipients(to)
    cc_addresses = _clean_recipients(cc)
    bcc_addresses = _clean_recipients(bcc)
    recipients = [*to_addresses, *cc_addresses, *bcc_addresses]
    if not to_addresses:
        raise ValueError("At least one recipient is required")
    if any(char in subject for char in "\r\n"):
        raise ValueError("Subject contains invalid characters")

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
