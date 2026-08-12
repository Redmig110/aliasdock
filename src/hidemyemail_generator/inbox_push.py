from __future__ import annotations

import imaplib
import logging
import re
import select
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from hidemyemail_generator.inbox import (
    DEFAULT_IMAP_TIMEOUT_SECONDS,
    InboxConfig,
    InboxSyncCancelledError,
    _mailbox_argument,
    load_config,
    sync_inbox,
    utc_now,
)


LOGGER = logging.getLogger(__name__)
DEFAULT_IDLE_RENEW_SECONDS = 25 * 60
DEFAULT_IDLE_POLL_SECONDS = 0.5
DEFAULT_FULL_SYNC_SECONDS = 60.0
DEFAULT_RETRY_INITIAL_SECONDS = 2.0
DEFAULT_RETRY_MAX_SECONDS = 60.0
DEFAULT_PUSH_SYNC_LIMIT = 200
MAX_DRAIN_BATCHES = 50
IDLE_CHANGE_RE = re.compile(
    rb"^\*\s+\d+\s+(?:EXISTS|EXPUNGE|RECENT|FETCH)\b",
    re.IGNORECASE,
)

PushEventCallback = Callable[[dict[str, object]], None]


class ImapIdleUnsupportedError(RuntimeError):
    pass


class InboxPushSyncError(RuntimeError):
    pass


@dataclass(frozen=True)
class MailboxSyncResult:
    inbox: list[dict]
    sent: list[dict]
    sent_error: str | None = None
    junk: list[dict] = field(default_factory=list)
    junk_error: str | None = None


def _close_mailbox(mailbox: imaplib.IMAP4 | None) -> None:
    if mailbox is None:
        return
    try:
        mailbox.logout()
    except Exception:
        try:
            mailbox.shutdown()
        except Exception:
            pass


def open_idle_mailbox(
    config: InboxConfig,
    timeout: int = DEFAULT_IMAP_TIMEOUT_SECONDS,
) -> imaplib.IMAP4:
    mailbox = None
    try:
        mailbox = (
            imaplib.IMAP4_SSL(config.host, config.port, timeout=timeout)
            if config.use_ssl
            else imaplib.IMAP4(config.host, config.port, timeout=timeout)
        )
        mailbox.login(config.username, config.password)
        status, data = mailbox.capability()
        if status != "OK":
            raise RuntimeError("IMAP CAPABILITY failed after login")
        capabilities = {
            capability.upper()
            for item in data or []
            if isinstance(item, bytes)
            for capability in item.decode("ascii", "replace").split()
        }
        if "IDLE" not in capabilities:
            raise ImapIdleUnsupportedError(
                "The configured IMAP server does not advertise IDLE after login"
            )
        status, _ = mailbox.select(_mailbox_argument(config.folder), readonly=True)
        if status != "OK":
            raise RuntimeError(f"Could not select IMAP folder: {config.folder}")
        return mailbox
    except Exception:
        _close_mailbox(mailbox)
        raise


def wait_for_idle_change(
    mailbox: imaplib.IMAP4,
    stop_event: threading.Event,
    reconnect_event: threading.Event,
    *,
    wake_event: threading.Event | None = None,
    renew_seconds: float = DEFAULT_IDLE_RENEW_SECONDS,
    poll_seconds: float = DEFAULT_IDLE_POLL_SECONDS,
    selector=select.select,
    monotonic=time.monotonic,
) -> bool:
    if renew_seconds < 0 or poll_seconds <= 0:
        raise ValueError("IMAP IDLE timing values are invalid")

    # Python 3.12 and 3.13 do not expose a public imaplib IDLE API.
    tag = mailbox._new_tag()
    mailbox.send(tag + b" IDLE\r\n")

    changed = False
    while True:
        response = mailbox._get_response()
        if mailbox.tagged_commands.get(tag) is not None:
            status, _ = mailbox._command_complete("IDLE", tag)
            if status != "OK":
                raise RuntimeError("IMAP IDLE was rejected")
            return False
        if response is None:
            break
        if IDLE_CHANGE_RE.match(response):
            changed = True
        mailbox._check_bye()

    deadline = monotonic() + renew_seconds
    while (
        not changed
        and not stop_event.is_set()
        and not reconnect_event.is_set()
        and not (wake_event and wake_event.is_set())
    ):
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        readable, _, _ = selector(
            [mailbox.sock],
            [],
            [],
            min(poll_seconds, remaining),
        )
        if not readable:
            continue
        response = mailbox._get_response()
        mailbox._check_bye()
        if response and IDLE_CHANGE_RE.match(response):
            changed = True
            break
        if mailbox.tagged_commands.get(tag) is not None:
            status, _ = mailbox._command_complete("IDLE", tag)
            if status != "OK":
                raise RuntimeError("IMAP IDLE ended unexpectedly")
            return changed

    mailbox.send(b"DONE\r\n")
    status, _ = mailbox._command_complete("IDLE", tag)
    if status != "OK":
        raise RuntimeError("IMAP IDLE could not be completed")
    return changed


class InboxPushService:
    def __init__(
        self,
        config_file: Path | str,
        db_file: Path | str,
        on_event: PushEventCallback,
        *,
        event_scope: str = "default",
        sync_limit: int = DEFAULT_PUSH_SYNC_LIMIT,
        idle_renew_seconds: float = DEFAULT_IDLE_RENEW_SECONDS,
        full_sync_seconds: float = DEFAULT_FULL_SYNC_SECONDS,
        retry_initial_seconds: float = DEFAULT_RETRY_INITIAL_SECONDS,
        retry_max_seconds: float = DEFAULT_RETRY_MAX_SECONDS,
        config_loader=load_config,
        sync_runner=sync_inbox,
        mailbox_factory=open_idle_mailbox,
        idle_waiter=wait_for_idle_change,
        monotonic=time.monotonic,
    ) -> None:
        if full_sync_seconds <= 0:
            raise ValueError("Full mailbox sync interval must be positive")
        self.config_file = str(config_file)
        self.db_file = str(db_file)
        self.event_scope = str(event_scope or "default")
        self.on_event = on_event
        self.sync_limit = sync_limit
        self.idle_renew_seconds = idle_renew_seconds
        self.full_sync_seconds = full_sync_seconds
        self.retry_initial_seconds = retry_initial_seconds
        self.retry_max_seconds = retry_max_seconds
        self._config_loader = config_loader
        self._sync_runner = sync_runner
        self._mailbox_factory = mailbox_factory
        self._idle_waiter = idle_waiter
        self._monotonic = monotonic
        self._stop_event = threading.Event()
        self._reconnect_event = threading.Event()
        self._sync_request_event = threading.Event()
        self._sync_lock = threading.Lock()
        self._sync_reason_lock = threading.Lock()
        self._generation_lock = threading.Lock()
        self._mailbox_lock = threading.Lock()
        self._path_lock = threading.Lock()
        self._generation = 0
        self._idle_mailbox: imaplib.IMAP4 | None = None
        self._sync_mailbox: imaplib.IMAP4 | None = None
        self._sync_reason = "requested"
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self._reconnect_event.clear()
        self._sync_request_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="hidemyemail-imap-idle",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = DEFAULT_IMAP_TIMEOUT_SECONDS + 5.0) -> None:
        self._stop_event.set()
        self._reconnect_event.set()
        self._sync_request_event.set()
        self._interrupt_mailboxes()
        thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError(
                    f"IMAP IDLE watcher did not stop within {timeout:.1f} seconds"
                )
            self._thread = None

    def request_reconnect(self) -> None:
        with self._generation_lock:
            self._generation += 1
        self._reconnect_event.set()
        self._interrupt_mailboxes()

    def reconfigure(
        self,
        config_file: Path | str,
        db_file: Path | str,
        *,
        event_scope: str | None = None,
    ) -> None:
        with self._path_lock:
            self.config_file = str(config_file)
            self.db_file = str(db_file)
            if event_scope is not None:
                self.event_scope = str(event_scope)
        self.request_reconnect()

    def request_sync(self, *, reason: str = "requested") -> None:
        with self._sync_reason_lock:
            self._sync_reason = reason or "requested"
        self._sync_request_event.set()

    def sync_configured(self, limit: int, *, reason: str) -> list[dict]:
        with self._sync_lock:
            config: InboxConfig | None = None
            try:
                generation = self._current_generation()
                config_file, db_file, event_scope = self._current_target()
                config = self._config_loader(config_file)
                return self._sync_locked(
                    config,
                    limit,
                    reason=reason,
                    drain=False,
                    generation=generation,
                    db_file=db_file,
                    event_scope=event_scope,
                )
            except Exception as exc:
                raise InboxPushSyncError(self._safe_error(exc, config)) from None

    def sync_mailboxes_configured(
        self,
        limit: int,
        *,
        reason: str,
        drain: bool = False,
    ) -> MailboxSyncResult:
        with self._sync_lock:
            config: InboxConfig | None = None
            try:
                generation = self._current_generation()
                config_file, db_file, event_scope = self._current_target()
                config = self._config_loader(config_file)
                return self._sync_mailboxes_locked(
                    config,
                    limit,
                    reason=reason,
                    drain=drain,
                    generation=generation,
                    db_file=db_file,
                    event_scope=event_scope,
                )
            except Exception as exc:
                raise InboxPushSyncError(self._safe_error(exc, config)) from None

    def sync_mailboxes_once(
        self,
        config: InboxConfig,
        limit: int,
        *,
        reason: str,
        drain: bool = False,
        generation: int | None = None,
        db_file: str | None = None,
        event_scope: str | None = None,
    ) -> MailboxSyncResult:
        with self._sync_lock:
            active_generation = (
                self._current_generation() if generation is None else generation
            )
            _, current_db_file, current_event_scope = self._current_target()
            active_db_file = db_file or current_db_file
            active_event_scope = (
                current_event_scope if event_scope is None else event_scope
            )
            return self._sync_mailboxes_locked(
                config,
                limit,
                reason=reason,
                drain=drain,
                generation=active_generation,
                db_file=active_db_file,
                event_scope=active_event_scope,
            )

    def _sync_mailboxes_locked(
        self,
        config: InboxConfig,
        limit: int,
        *,
        reason: str,
        drain: bool,
        generation: int,
        db_file: str,
        event_scope: str,
    ) -> MailboxSyncResult:
        inbox = self._sync_folder_locked(
            config,
            limit,
            drain=drain,
            generation=generation,
            db_file=db_file,
        )
        sent: list[dict] = []
        sent_error = None
        if (
            config.sent_folder
            and config.sent_folder.casefold() != config.folder.casefold()
        ):
            sent_config = config.for_folder(config.sent_folder)
            try:
                sent = self._sync_folder_locked(
                    sent_config,
                    limit,
                    drain=drain,
                    generation=generation,
                    db_file=db_file,
                )
            except InboxSyncCancelledError:
                raise
            except Exception as exc:
                self._raise_if_cancelled(generation)
                sent_error = self._safe_error(exc, sent_config)
        junk: list[dict] = []
        junk_error = None
        if (
            config.junk_folder
            and config.junk_folder.casefold() != config.folder.casefold()
        ):
            junk_config = config.for_folder(config.junk_folder)
            try:
                junk = self._sync_folder_locked(
                    junk_config,
                    limit,
                    drain=drain,
                    generation=generation,
                    db_file=db_file,
                )
            except InboxSyncCancelledError:
                raise
            except Exception as exc:
                self._raise_if_cancelled(generation)
                junk_error = self._safe_error(exc, junk_config)
        event: dict[str, object] = {
            "type": "inbox_updated",
            "reason": reason,
            "inserted": len(inbox) + len(sent) + len(junk),
            "inboxInserted": len(inbox),
            "sentInserted": len(sent),
            "junkInserted": len(junk),
            "at": utc_now(),
        }
        if sent_error:
            event["sentError"] = sent_error
        if junk_error:
            event["junkError"] = junk_error
        self._publish(event, event_scope=event_scope)
        return MailboxSyncResult(
            inbox=inbox,
            sent=sent,
            junk=junk,
            sent_error=sent_error,
            junk_error=junk_error,
        )

    def sync_once(
        self,
        config: InboxConfig,
        limit: int,
        *,
        reason: str,
        drain: bool = False,
        generation: int | None = None,
        db_file: str | None = None,
        event_scope: str | None = None,
    ) -> list[dict]:
        with self._sync_lock:
            active_generation = (
                self._current_generation() if generation is None else generation
            )
            _, current_db_file, current_event_scope = self._current_target()
            active_db_file = db_file or current_db_file
            active_event_scope = (
                current_event_scope if event_scope is None else event_scope
            )
            return self._sync_locked(
                config,
                limit,
                reason=reason,
                drain=drain,
                generation=active_generation,
                db_file=active_db_file,
                event_scope=active_event_scope,
            )

    def _sync_locked(
        self,
        config: InboxConfig,
        limit: int,
        *,
        reason: str,
        drain: bool,
        generation: int,
        db_file: str,
        event_scope: str,
    ) -> list[dict]:
        inserted = self._sync_folder_locked(
            config,
            limit,
            drain=drain,
            generation=generation,
            db_file=db_file,
        )
        self._publish(
            {
                "type": "inbox_updated",
                "reason": reason,
                "inserted": len(inserted),
                "at": utc_now(),
            },
            event_scope=event_scope,
        )
        return inserted

    def _sync_folder_locked(
        self,
        config: InboxConfig,
        limit: int,
        *,
        drain: bool,
        generation: int,
        db_file: str,
    ) -> list[dict]:
        inserted: list[dict] = []
        batches = MAX_DRAIN_BATCHES if drain else 1
        for _ in range(batches):
            self._raise_if_cancelled(generation)
            batch = self._sync_runner(
                config,
                db_file=db_file,
                limit=limit,
                cancel_check=lambda: self._is_cancelled(generation),
                mailbox_observer=self._set_sync_mailbox,
            )
            inserted.extend(batch)
            if not drain or len(batch) < limit:
                break
        self._raise_if_cancelled(generation)
        return inserted

    def _current_generation(self) -> int:
        with self._generation_lock:
            return self._generation

    def _current_target(self) -> tuple[str, str, str]:
        with self._path_lock:
            return self.config_file, self.db_file, self.event_scope

    def _consume_sync_request(self) -> str | None:
        if not self._sync_request_event.is_set():
            return None
        with self._sync_reason_lock:
            reason = self._sync_reason
            self._sync_request_event.clear()
        return reason

    def _is_cancelled(self, generation: int) -> bool:
        return self._stop_event.is_set() or generation != self._current_generation()

    def _raise_if_cancelled(self, generation: int) -> None:
        if self._is_cancelled(generation):
            raise InboxSyncCancelledError("IMAP push operation was cancelled")

    def _publish(
        self,
        event: dict[str, object],
        *,
        event_scope: str | None = None,
    ) -> None:
        payload = dict(event)
        payload["accountId"] = (
            self._current_target()[2] if event_scope is None else event_scope
        )
        try:
            self.on_event(payload)
        except Exception:
            LOGGER.exception("Failed to publish an IMAP push event")

    def _publish_status(
        self,
        status: str,
        *,
        error: str | None = None,
        retry_in: float | None = None,
        event_scope: str | None = None,
    ) -> None:
        event: dict[str, object] = {
            "type": "inbox_status",
            "status": status,
            "connected": status == "connected",
            "at": utc_now(),
        }
        if error:
            event["lastError"] = error
        if retry_in is not None:
            event["retryIn"] = round(retry_in, 1)
        self._publish(event, event_scope=event_scope)

    def _safe_error(self, exc: Exception, config: InboxConfig | None) -> str:
        detail = str(exc).strip() or type(exc).__name__
        if config and config.password:
            detail = detail.replace(config.password, "***")
        return detail[:300]

    def _set_idle_mailbox(self, mailbox: imaplib.IMAP4 | None) -> None:
        with self._mailbox_lock:
            self._idle_mailbox = mailbox

    def _set_sync_mailbox(self, mailbox: imaplib.IMAP4 | None) -> None:
        with self._mailbox_lock:
            self._sync_mailbox = mailbox

    def _interrupt_mailboxes(self) -> None:
        with self._mailbox_lock:
            mailboxes = (self._idle_mailbox, self._sync_mailbox)
        for mailbox in {item for item in mailboxes if item is not None}:
            try:
                mailbox.shutdown()
            except Exception:
                pass

    def _run(self) -> None:
        retry_delay = self.retry_initial_seconds
        while not self._stop_event.is_set():
            self._reconnect_event.clear()
            generation = self._current_generation()
            config: InboxConfig | None = None
            mailbox: imaplib.IMAP4 | None = None
            try:
                config_file, db_file, event_scope = self._current_target()
                config = self._config_loader(config_file)
            except FileNotFoundError:
                self._publish_status("unconfigured", event_scope=event_scope)
                self._reconnect_event.wait(60.0)
                continue
            except Exception as exc:
                self._publish_status(
                    "reconnecting",
                    error=self._safe_error(exc, None),
                    retry_in=retry_delay,
                    event_scope=event_scope,
                )
                self._reconnect_event.wait(retry_delay)
                retry_delay = min(retry_delay * 2, self.retry_max_seconds)
                continue

            try:
                self._publish_status("connecting", event_scope=event_scope)
                mailbox = self._mailbox_factory(config)
                self._set_idle_mailbox(mailbox)
                self._raise_if_cancelled(generation)
                self.sync_mailboxes_once(
                    config,
                    self.sync_limit,
                    reason="connected",
                    drain=True,
                    generation=generation,
                    db_file=db_file,
                    event_scope=event_scope,
                )
                self._publish_status("connected", event_scope=event_scope)
                retry_delay = self.retry_initial_seconds
                next_full_sync = self._monotonic() + self.full_sync_seconds

                while (
                    not self._stop_event.is_set() and not self._reconnect_event.is_set()
                ):
                    seconds_until_full_sync = max(
                        0.0,
                        next_full_sync - self._monotonic(),
                    )
                    changed = self._idle_waiter(
                        mailbox,
                        self._stop_event,
                        self._reconnect_event,
                        wake_event=self._sync_request_event,
                        renew_seconds=min(
                            self.idle_renew_seconds,
                            seconds_until_full_sync,
                        ),
                    )
                    if self._stop_event.is_set() or self._reconnect_event.is_set():
                        break
                    requested_reason = self._consume_sync_request()
                    now = self._monotonic()
                    full_sync_due = now >= next_full_sync
                    if not changed and requested_reason is None and not full_sync_due:
                        continue
                    reason = requested_reason or ("idle" if changed else "poll")
                    self.sync_mailboxes_once(
                        config,
                        self.sync_limit,
                        reason=reason,
                        drain=True,
                        generation=generation,
                        db_file=db_file,
                        event_scope=event_scope,
                    )
                    next_full_sync = now + self.full_sync_seconds
            except InboxSyncCancelledError:
                pass
            except ImapIdleUnsupportedError as exc:
                if not self._stop_event.is_set():
                    self._publish_status(
                        "unsupported",
                        error=self._safe_error(exc, config),
                        event_scope=event_scope,
                    )
                    self._reconnect_event.wait(300.0)
            except Exception as exc:
                if not self._stop_event.is_set() and not self._reconnect_event.is_set():
                    self._publish_status(
                        "reconnecting",
                        error=self._safe_error(exc, config),
                        retry_in=retry_delay,
                        event_scope=event_scope,
                    )
                    self._reconnect_event.wait(retry_delay)
                    retry_delay = min(retry_delay * 2, self.retry_max_seconds)
            finally:
                self._set_idle_mailbox(None)
                _close_mailbox(mailbox)

        self._publish_status("stopped", event_scope=self._current_target()[2])
