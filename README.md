# mccb

Migrates mailboxes with their calendars, contacts and tasks between servers, in bulk, from a web dashboard.

[Docs](https://selfhostr.io/mccb/docs/) · Source: [GitHub](https://github.com/selfhostr/mccb) · [CodeFloe (mirror)](https://codefloe.com/selfhostr/mccb)

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

## Quickstart

```bash
curl -fsSLO https://raw.githubusercontent.com/selfhostr/mccb/main/docker-compose.yml
docker compose up -d
docker compose logs web | grep -A2 "Admin password"
```

Open `http://<host>:22362` and sign in with the printed password (shown once). Port 22362 speaks plain HTTP: put it behind a reverse proxy with HTTPS. Images: `ghcr.io/selfhostr/mccb` and `codefloe.com/selfhostr/mccb`. Back up `./data`, including `secret.key`: without it the stored mailbox passwords cannot be decrypted. More in the [docs](https://selfhostr.io/mccb/docs/).

## Features

- Sources: PST and OST, mbox, Maildir, `.eml`, `.msg`, `.ics`, `.vcf`, IMAP, CalDAV, CardDAV, Exchange, Microsoft 365, JMAP, Google.
- Batches: add mailboxes one by one or by CSV, run them in parallel, read one report per mailbox.
- Large sources: resumable uploads, a drop folder, server-side fetch, preview and dry run.
- Safe to interrupt: a resume checks the target and does not duplicate an item.
- Folder mapping, date and size filters, allowed hours, bandwidth limit, final resync.
- Command line with API tokens, and ntfy, webhook or e-mail notifications.

## Limits

- Exchange, Microsoft 365 and Google were tested against simulated servers only, never the real services. Try one mailbox first.
- JMAP calendars are not carried: use CalDAV with the same provider.
- One administrator and SQLite on a local disk: one host, no high availability.
- A source is read in one pass, not synchronised: later changes at the source are not carried over.
- Results depend on the target IMAP and DAV server.

## License

MIT, see [LICENSE](LICENSE). Provided "as is", without warranty of any kind.
