# IC-VeilMail

<p align="center">
  <strong>A local-first console for iCloud Hide My Email aliases, inbox messages, verification codes, and outbound mail.</strong>
</p>

<p align="center">
  <a href="./README.md">English</a> | <a href="./README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white">
  <img alt="Local web UI" src="https://img.shields.io/badge/UI-Local%20Web-2E7D6B">
  <img alt="License MIT" src="https://img.shields.io/badge/License-MIT-222222">
</p>

IC-VeilMail turns the original Hide My Email command-line workflow into a complete browser-based local console. The UI is served directly by Python, so it needs no Node.js frontend build and no EXE.

## Features

- Reserve aliases normally or establish labeled mail-route Hide My Email addresses in batches.
- Sync existing aliases and edit labels in iCloud or only in the local database.
- Track aliases as available, used, or trashed; permanently delete eligible cloud aliases after confirmation.
- Automatically sync inbox, sent, and junk mail through IMAP, use IMAP IDLE to trigger updates, and extract verification codes locally.
- Search, inspect, select, move, and permanently delete mailbox messages.
- Send new mail or reply with ordinary attachments from the matching Hide My Email address by reusing the saved iCloud web session.
- Send plain-text or rich HTML mail with CC, BCC, attachments, and CID-backed inline images through a separately configured SMTP account.
- Export address and message data as CSV.
- Support global iCloud and iCloud China regions.
- Store credentials and mailbox data only on the local machine.

## Quick Start

Requirements: Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Redmig110/ic-veilmail.git
cd ic-veilmail
uv sync --python 3.12
uv run ic-veilmail
```

Open [http://127.0.0.1:8665](http://127.0.0.1:8665). The server binds to the loopback interface by default.

Windows users can also double-click `start-ic-veilmail.bat`.

Use a separate data directory when preferred:

```bash
uv run ic-veilmail --data-dir ./data --region global
```

The legacy `uv run hidemyemail-web` and `uv run hidemyemail` commands remain available for compatibility.

## iCloud Access

IC-VeilMail needs an authenticated iCloud web Cookie to generate, sync, or modify aliases. Paste a Cookie or cURL request in **Settings**, or install the optional browser capture dependency:

```bash
uv sync --python 3.12 --extra capture
```

Cookie capture uses a dedicated browser profile. It does not read your everyday browser profile.

The saved Cookie is reused automatically. You do not need to sign in for every send; browser capture is only needed again after Apple expires or revokes the web session, or requests additional verification.

### Multiple iCloud Accounts

Use the account selector in the top bar to manage and switch between up to five iCloud accounts in one interface. The adjacent account-management button adds, renames, or removes non-primary accounts and keeps the global/China region setting account-specific.

Existing data remains attached to the protected **Primary account**. New accounts are stored under `accounts/<account-id>/` inside the selected data directory. Each account has its own Cookie, browser profile, alias database, inbox messages, IMAP/SMTP settings, and exports. Switching accounts also rebinds the live inbox service to that account's files.

## Inbox And Sending

Configure IMAP in **Settings** to receive forwarded mail. For iCloud Mail, use:

- IMAP host: `imap.mail.me.com`
- Port: `993`
- SSL: enabled
- Account: your full iCloud Mail address
- Password: an Apple app-specific password
- Inbox folder: `INBOX`
- Sent folder: `Sent Messages`
- Junk folder: `Junk`
- Trash folder: `Deleted Messages`

The mail console can switch between **Inbox / Sent / Junk**. IMAP IDLE watches the inbox; each change triggers a sync of every configured folder. A full-folder fallback sync also runs about every 60 seconds, and a successful send wakes the sync immediately. **Sync Mail** remains available for manual refresh. Sent and Junk are optional: leave either folder blank to disable that view, or enter the provider's actual folder name. Existing iCloud configurations migrate to `Sent Messages` and `Junk` automatically. iCloud automatically deletes messages from Junk after 30 days, as described in [Apple's iCloud Mail guide](https://support.apple.com/en-euro/guide/icloud/mm6b1a2ced/icloud).

Apple stores Hide My Email Sent copies with the primary account and an internal relay address instead of the public hidden sender. IC-VeilMail records that local route when sending and can recover older messages during iCloud address sync from Apple's exact owner, relay, hidden-address, and recipient mapping. Unresolved messages remain unidentified instead of presenting the primary account as a hidden address.

The compose window provides two outbound modes:

- **Hide My Email** uses the saved iCloud Cookie, accepts exactly one recipient, supports ordinary attachments through iCloud's authenticated web-mail upload path, and asks iCloud to create or reuse the recipient-specific hidden sender. Before sending, the UI displays the exact hidden sender, recipient, and attachment summary selected for delivery and requires confirmation. The server checks the address again during the actual send so a route change cannot pass silently. The compose UI labels this behavior as **Auto Hide** because Apple does not expose an arbitrary existing-alias selector. After delivery, the sender is recorded locally when possible; a local write failure is reported without retrying the already-sent message. Replies use the Apple relay route stored with the received message and are checked against the original hidden address on the server.
- **SMTP** uses a separately configured mail account and supports CC, BCC, attachments, and inline images.

The dashboard generator offers **Normal Reserve / Mail Route** modes. Normal reserve is subject to Apple's ordinary alias creation quota. Mail Route creates unique recipients from a base mailbox that supports `+tag` addressing, then asks Apple to create or reuse one mail-origin hidden address per route. It registers routes without delivering messages. These addresses are saved as used because each is already bound to its recipient route. Each request handles up to 50 routes; Apple's own rate limits still apply.

Mail Route and Auto Hide sending require an enabled iCloud Mail mailbox. In Hide My Email settings, set **Forward To** to the account's `@icloud.com` address or an iCloud custom-domain address; Apple rejects outbound route registration when forwarding only to a third-party mailbox. See [Apple's iCloud.com Hide My Email guide](https://support.apple.com/en-us/guide/icloud/mmca4d729d79/icloud).

Configure SMTP when you need the second mode:

- SMTP host: `smtp.mail.me.com`
- Port: `587`
- Security: `STARTTLS`
- Account: your full iCloud Mail address
- Password: an Apple app-specific password

Hide My Email aliases are still not SMTP login accounts. IC-VeilMail's Hide My Email mode uses the authenticated iCloud web-mail session, while SMTP mode sends from the real account configured in SMTP settings.

Other providers, including QQ Mail, can be used when they offer SMTP with STARTTLS or implicit TLS. Use that provider's SMTP host, port, full account name, and app password or authorization code; its own sending limits still apply.

The rich-text editor supports formatted text plus inline GIF, JPEG, PNG, or WebP images selected from the toolbar, pasted from the clipboard, or dropped into the message body. Inline images use CID MIME parts for broad mail-client compatibility rather than Data URLs.

IC-VeilMail accepts up to 10 files with a 14 MiB per-file and combined raw size limit. In SMTP mode, ordinary attachments and inline images share this allowance. This leaves room for MIME encoding under iCloud Mail's 20 MB message limit.

Ordinary attachments work in both outbound modes. CID-backed inline images remain limited to SMTP mode, and Mail Drop is not implemented.

## Local Data

The following runtime files are intentionally ignored by Git:

- `cookies.txt` and Cookie backups
- `.cookie-browser-profile/` and browser authentication state
- `inbox_config.json` and `smtp_config.json`
- `hidemyemail.db` and SQLite sidecar files
- `emails.txt`, `exports/`, logs, caches, and `.omx/`

On Windows, saved IMAP and SMTP passwords are protected with DPAPI for the current user.

## Development

```bash
uv sync --python 3.12 --group dev
$env:PYTHONPATH = "src"
uv run pytest -q
uv run ruff check src tests
uv build
```

The test command above uses PowerShell syntax for `PYTHONPATH`.

## Security Notes

- Keep the console bound to `127.0.0.1`; it has no public-facing authentication layer.
- Never commit Cookie files, mailbox credentials, databases, exports, or browser profiles.
- iCloud web endpoints can change independently of this project.
- Hide My Email sending depends on private iCloud web-mail endpoints and may require updates when Apple changes them.
- Revoke provider credentials immediately if they are exposed.

## Credits And License

IC-VeilMail is derived from [rtunazzz/hidemyemail-generator](https://github.com/rtunazzz/hidemyemail-generator) and preserves its Git history and MIT license. See [LICENSE](./LICENSE).
