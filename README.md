<p align="center">
	<img src="https://img.shields.io/badge/license-MIT-blue.svg?style=for-the-badge">
	<a href="https://github.com/selfhostr/mccb/stargazers">
		<img src="https://img.shields.io/github/stars/selfhostr/mccb.svg?style=for-the-badge">
	</a>
	<br><br>
	<picture>
		<source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
		<img src="docs/assets/logo-light.svg" width="300" alt="mccb">
	</picture>
</p>

mccb comes as a pre-built Docker image that migrates mailboxes, with their calendars, contacts and tasks,
from one server to another. In bulk, from a web dashboard.

- [Quick Setup](#quick-setup)
- [Full Setup](https://selfhostr.io/mccb/docs/)
- [Screenshots](https://selfhostr.io/mccb/docs/screenshots/)

## Project Goal

Moving mail between providers should not mean exporting files by hand, one user at a time. mccb takes a
batch of mailboxes, copies everything across and can be stopped and resumed at any time without creating
duplicates.

## Features

- Sources: PST and OST, mbox, Maildir, `.eml`, `.msg`, `.ics`, `.vcf`, IMAP, CalDAV, CardDAV, Exchange, Microsoft 365, JMAP and Google
- Add mailboxes one by one or by CSV, run them in parallel, read one report per mailbox
- Resumable uploads, a drop folder, server-side fetch, preview and dry run for large sources
- Folder mapping, date and size filters, allowed hours, bandwidth limit and a final resync
- Command line with API tokens, and ntfy, webhook or e-mail notifications

## Quick Setup

1. [Install Docker](https://docs.docker.com/install/)
2. Create a docker-compose.yml file similar to this:

```yml
services:
  web:
    image: ghcr.io/selfhostr/mccb:latest   # or codefloe.com/selfhostr/mccb:latest
    command: ['python', '-m', 'app.server.web']
    restart: unless-stopped
    environment:
      DATA_DIR: /data
    ports:
      - '22362:22362'
    volumes:
      - ./data:/data

  worker:
    image: ghcr.io/selfhostr/mccb:latest
    command: ['python', '-m', 'app.server.worker']
    restart: unless-stopped
    depends_on:
      - web
    environment:
      DATA_DIR: /data
    volumes:
      - ./data:/data
```

This is the bare minimum configuration required. See the [documentation](https://selfhostr.io/mccb/docs/) for more.

3. Bring up your stack by running

```bash
docker compose up -d
```

4. Log in to the dashboard

Read the admin password, shown once, with `docker compose logs web | grep -A2 "Admin password"`, then open
[http://127.0.0.1:22362](http://127.0.0.1:22362). Back up `./data` with its `secret.key`.

## Contributing

Pull requests are welcome against `main`. All checks must pass before a change is merged.

The code is also mirrored on [CodeFloe](https://codefloe.com/selfhostr/mccb).

## Getting Support

1. [Found a bug?](https://github.com/selfhostr/mccb/issues)
2. [Documentation](https://selfhostr.io/mccb/docs/)

## License

MIT
