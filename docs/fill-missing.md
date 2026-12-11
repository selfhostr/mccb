# Fill missing items

By the end of this page you will have compared a source (an old PST or OST, or any other mccb source) with what a mailbox already holds, read the list of what is missing, and added only those items, without touching anything else in the mailbox.

Typical case: a mailbox was migrated by another tool (the provider's own migration, a script, a client that synced badly), and a user says some mail is missing. Her old Outlook data file still exists. mccb only recognises what it wrote itself (the `X-PST-Import-Id` header), so a normal run would copy everything a second time. Fill missing compares the content instead, and writes only what the mailbox lacks.

It works with every source, and with every target that can list what it holds (see the capability `index` in [Connectors](connectors.md)): IMAP, Exchange (EWS), Microsoft 365 (Graph), JMAP, CalDAV and CardDAV.

## How an item is recognised

Only header-level fields are read on the target: no message body is downloaded. The source is read the same way (headers only from an IMAP source; a PST item is built, as in a migration, and only its header is kept).

| Kind | Present on the target when |
|---|---|
| Mail | The same `Message-ID` is there (and, against Message-IDs some mailers reuse, the same subject or a date less than a day apart). Otherwise a message with the same `Date` (within a few seconds, 5 by default), the same subject and the same sender. |
| Events | The same `UID` (with its `RECURRENCE-ID` for a lone occurrence). Otherwise the same `SUMMARY` and the same start (compared as an instant in UTC, or as a date for an all-day event). |
| Contacts | The same `UID`. Otherwise the same full name (`FN`) and the same set of e-mail addresses. |
| Any | The item carries the import id mccb would give it (a rerun, an earlier mccb migration), or mccb already wrote it for this mailbox. |

Details that matter:

- Subjects and senders are compared decoded (RFC 2047), with whitespace folded and case ignored. Dates are compared in UTC.
- The `Date` fallback is also tried when a `Message-ID` is not found: a server that gave a message a `Message-ID` of its own still has it.
- A sender without an SMTP address on one side (Exchange gives internal senders an X.500 address) does not make two messages differ.
- The size is never compared: a conversion (PST to MIME, MIME to Exchange) changes the bytes.
- A `Message-ID` mccb generated for a PST item that had none (`...@pst-import.invalid`) counts as none.
- Tasks are not compared, and are left out of a fill job.

By default an item counts as present wherever it is in the mailbox: a mail the user moved to another folder after the migration, or deleted to Deleted Items, is not added back. With **same folder only**, only the folder the item maps to counts.

## Compare first

1. On **Migrations**, select the mailbox (its source and target set as for a migration) and choose **Fill missing**.
2. Choose the scope (whole mailbox, or same folder only), an optional date range (for example only items dated before the day of the migration), and where to write (see below).
3. Click **Compare**. This is a dry run: a job (mode `fill`) connects, lists and compares, and writes nothing anywhere. It runs in the worker like any job: pause, stop and resume work, and a PST is read in the job's own process.
4. Open the job: per kind and per folder, the items at the source, present, missing, left out by the dates or the filters of the mailbox, and unreadable at the source. Below, the list of the missing items (date, sender, subject, folder) and **Download CSV**.

Read the list before going further. If it is far longer than expected, check the scope and the dates, and look at a few items in the mailbox by hand.

## Add the missing items

Click **Add the N missing items** on a finished comparison. A new job compares again (the mailbox may have changed since), then writes only what is still missing:

- Into the folders they map to (default), with the [folder mapping](planning.md#folder-mapping) of the mailbox, or into a separate folder, `Recovered items YYYY-MM-DD` by default, with the same folder tree below it. A separate folder is the cautious choice for a first run: the user can look and move what she wants. Calendars and contacts always go to the collections they map to.
- With their read, answered and starred flags and their original dates, as in a migration.
- Each written item carries mccb's import id, and is recorded like any migrated item: a pause, a crash or a rerun never writes it twice (see [Pause, resume and retry](resume.md)). Running fill missing again finds them present.

Nothing on the target is ever deleted, moved or changed. A dry run reaches the target through a wrapper that lets only reads through.

> **Warning.** "Missing" means "not in the mailbox now". A mail the user deleted for good after the migration is missing too, and is added back. Use the date range (only items dated before the migration) and read the list before adding.

**Retry** on a fill job runs the same job again (compare, then write what is still missing; a dry run stays a dry run). A fill job has no final resync. Do not start a normal migration on the same mailbox afterwards: it does not know what the other tool copied, and would copy it again.

## API

- `POST /api/runs {account_ids, mode: "fill", dry_run, fill: {scope, into, recovered_folder, before, after, tolerance}}`. `dry_run` is `true` by default. `scope`: `mailbox` (default) or `folder`. `into`: `original` (default) or `recovered`, below `recovered_folder` (default `Recovered items YYYY-MM-DD`, the day of the request). `before` and `after`: `YYYY-MM-DD`, UTC; items without a date are never left out. `tolerance`: seconds between two `Date` headers of one message (5). Answer: `{accounts: [{account_id, email, ready, blocked, notes, job_id?}], jobs}`. Blocked codes: `job_active`, `no_index` (the target cannot list what it holds), `no_kind`, `source_problem`, `unknown_account`.
- `GET /api/jobs/{id}`: `fill: {options, dry_run, kinds: {mail, calendar, contacts: {source, present, missing, filtered, unreadable, written, errors, by}}, folders, notes, target_folders}`. `by` says why items are present: `message_id`, `headers`, `uid`, `content`, `import_id`, `migrated`.
- `GET /api/jobs/{id}/missing?kind=&status=&offset=&limit=`: `{total, items: [{kind, folder, target, item_key, date, sender, subject, status, error}]}`. `status` is `missing` after a dry run, `written`, `error`, `pending` or `skipped` after an apply.
- `GET /api/jobs/{id}/missing.csv`: the same list as CSV (UTF-8 with BOM, dates in UTC).
- `POST /api/jobs/{id}/fill-apply`: an apply job with the options of a finished fill job. **409** when another job of the mailbox is active.

Command line: `mccb fill ID... [--apply] [--scope folder] [--before D] [--after D] [--recovered] [--watch]`, `mccb missing JOB [--csv]`, `mccb fill-apply JOB [--watch]` (see [Command line](cli.md)).

## Limits

- Exchange (EWS), Microsoft 365 (Graph) and Google were tested against simulated servers only, never the real services. Compare first, read the list, and recover into a separate folder before writing into the user's folders.
- Matching is by headers, not by content: two different messages with the same `Date`, subject and sender within the tolerance count as one, and a message whose subject the target rewrote, without a `Message-ID` in common, counts as missing.
- A mail deleted at the target after the migration is missing and is added back (see the warning above).
- The whole target is listed at every run: a mailbox of hundreds of thousands of items takes minutes before the comparison starts. Messages flagged `\Deleted` on an IMAP target are not counted.
- Events whose occurrences the target stores as separate items are compared by their series only; a recurring event changed on one side may be added again.
- Tasks are not compared.
- What each target lists: IMAP every selectable folder; Microsoft 365 every mail folder Graph shows (hidden folders are not listed), every calendar and contact folder; Exchange (EWS) every folder of the kind (search folders left out, mail folders of a subclass such as `IPF.Note.xxx` not read); JMAP every mailbox and address book (a mail in several mailboxes counts in each); CalDAV and CardDAV every calendar holding events and every address book.
- Microsoft 365 gives events its own UID and contacts none: there they are matched by summary and start, or by name and e-mail addresses.
