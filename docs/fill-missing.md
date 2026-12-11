# Fill missing items

By the end of this page you will have compared a source (an old PST or OST, or any other mccb source) with what a mailbox already holds, read the list of what is missing, and added only those items, without touching anything else in the mailbox.

Typical case: a mailbox was migrated by another tool (the provider's own migration, a script, a client that synced badly), and a user says some mail is missing. Her old Outlook data file still exists. mccb only recognises what it wrote itself (the `X-PST-Import-Id` header), so a normal run would copy everything a second time. Fill missing compares the content instead, and writes only what the mailbox lacks.

It works with every source, and with every target that can list what it holds (see the capability `index` in [Connectors](connectors.md)): IMAP, Exchange (EWS), Microsoft 365 (Graph), JMAP, CalDAV and CardDAV.

## How an item is recognised

Only header-level fields are read on the target: no message body is downloaded. The source is read the same way (headers only from an IMAP source; a PST item is built, as in a migration, and only its header is kept).

| Kind | Present on the target when |
|---|---|
| Mail | The same `Message-ID` is there, with a `Date` less than a day apart and the same subject (or no subject on one side): Message-IDs some mailers reuse are told apart. Without a `Date` on one side, the same non-empty subject is needed. Otherwise (weaker, listed for a check) a message with the same `Date` (within a few seconds, 5 by default), the same subject and the same sender, and no `Message-ID` of its own that differs from the source's. |
| Events | The same `UID` (with its `RECURRENCE-ID` for a lone occurrence). Otherwise (weaker) the same `SUMMARY` and the same start (compared as an instant in UTC, or as a date for an all-day event). |
| Contacts | The same `UID`. Otherwise (weaker) the same full name (`FN`) and the same set of e-mail addresses. |
| Events and contacts on CalDAV or CardDAV | A resource of the name mccb would write it under (`<UID>.ics`, `<UID>.vcf`, case ignored) is in the collection: writing it would land on that resource. |
| Any | The item carries the import id mccb would give it (a rerun, an earlier mccb migration). An item mccb wrote earlier for this mailbox is checked on the target like any other: gone from it since, it is missing. |

Details that matter:

- Subjects and senders are compared decoded (RFC 2047), with whitespace folded and case ignored. Dates are compared in UTC.
- Every source item is first compared by the ids both sides share (import id, `Message-ID`, `UID`, resource name), then the rest by the weaker rules. A target item matched by a weaker rule answers for one source item only: ten copies at the source of a message the target holds once are one present and nine missing. Several source items with the same `Message-ID` may all be the one message the target holds.
- The items found present only by a weaker rule are listed in the job (status `present_by_headers` or `present_by_content`, also in the CSV): worth a look.
- A target message whose own `Message-ID` differs from the source's is never taken for it, even with the same date, subject and sender: a server that gave a message a new `Message-ID` gets a second copy, never a lost one.
- A sender without an SMTP address on one side (Exchange gives internal senders an X.500 address) does not make two messages differ.
- The size is never compared: a conversion (PST to MIME, MIME to Exchange) changes the bytes.
- A `Message-ID` mccb generated for a PST item that had none (`...@pst-import.invalid`) counts as none.
- Tasks are not compared, and are left out of a fill job.

By default an item counts as present wherever it is in the mailbox: a mail the user moved to another folder after the migration, or deleted to Deleted Items, is not added back. With **same folder only**, only the folder the item maps to counts.

## Into a Microsoft 365 mailbox

The usual case: the mailbox is in Exchange Online, the user's old PST or OST is uploaded to mccb.

1. **Register the tenant once, with write access.** In **Settings**, **Servers**, add the Microsoft 365 tenant, choose **Read and write** under **Use** and press **Connect with Microsoft**. A tenant already connected read only: **Grant write access** in its menu. See [Migrate into a Microsoft 365 tenant](exchange.md#migrate-into-a-microsoft-365-tenant).
2. **Create the mailbox.** On **Files**, on the PST or OST, **Migrate to**, pick the tenant under **Destination** and type the address of the mailbox in the tenant. No password: the tenant holds the credentials. The panel of the mailbox says `Destination: tenant <name>, mailbox <address>`.
3. **Compare, then add**, as below. Do not press **Start**: a normal migration would copy what the other tool already copied.

The comparison only reads the mailbox: a tenant without write access can be compared. Adding the items needs `Mail.ReadWrite` (and `Calendars.ReadWrite`, `Contacts.ReadWrite` for those kinds): without it the job stops before writing anything and names the missing permission. Mail is written with `import_mode` `import_mime`, which keeps it a normal message; if Exchange refuses it, set **Mail import** to `draft` in **Source and destination** of the mailbox (see [Exchange](exchange.md#mail-into-exchange-online-choose-the-path)). Changing the mail import, the time zone or the invitations keeps what was already written; only another tenant or another mailbox starts afresh, and another root folder is asked (send everything again, or keep what is there).

## PST and OST of the same person

One person, one mailbox in the tenant, two files: an old PST and the OST of her Outlook, for example. Each file may hold mail the other lacks. Use both against the same mailbox, one after the other; never create a second mccb mailbox for the same tenant mailbox (mccb refuses it: one mccb mailbox per tenant mailbox).

1. **Upload both files** on **Files** and wait until both are analysed.
2. **Create the mailbox from the first file**: **Migrate to** on the PST, the tenant under **Destination**, the address of the mailbox. Then compare and add, as below (or **Start**, if nothing was copied into the mailbox before).
3. **Compare with the second file.** In the panel of the mailbox, choose **Compare with another file**: the **Fill missing** dialog opens with a file picked under **Compare with** (the same choice is in that dialog when opened by **Fill missing**). Pick the OST. The comparison reads the OST instead of the file of the mailbox, which keeps its PST. Read the result, then **Add the N selected items**: they are written from the OST. Only what the OST adds is written; what the PST wrote is found present.
4. **Or point the mailbox at the second file**: **Migrate to** on the OST with the same address offers **Use this file for the existing mailbox (the history of <first file> is kept)**; the mailboxes of the destination that already have a file are also listed under **Add to an existing mailbox**. The mailbox then reads the OST from now on; what the PST wrote stays known, and pointing back to the PST resumes without duplicates.

Each file keeps its own history: mccb records what it wrote per file, so a rerun from either file never writes an item twice. Two jobs never run at once for the same mailbox, whichever file they read. CLI: `mccb fill ACCOUNT_ID --pst FILE_ID`, then `mccb fill-apply JOB_ID`.

## Compare first

1. On **Migrations**, select the mailbox (its source and target set as for a migration) and choose **Fill missing**.
2. Choose the scope (whole mailbox, or same folder only), an optional date range (for example only items dated before the day of the migration), and where to write (see below).
3. Click **Compare (dry run)**. This is a dry run: a job (mode `fill`) connects, lists and compares, and writes nothing anywhere. It runs in the worker like any job: pause, stop and resume work, and a PST is read in the job's own process.
4. Open the job: per kind and per folder, the items at the source, present, missing, left out by the dates or the filters of the mailbox, given up by an earlier run (an item the PST library crashed on, one refused for its size: not compared, not a source problem), and unreadable at the source. Below, the list of the missing items (date, sender, subject, folder), the items found present by a weaker rule only, and **Download CSV**.

A dry run that cannot list a target folder in full (an error of the server, a calendar object it cannot parse, an answer it says is incomplete) goes on, but says **comparison incomplete** and names the folders, in the job, the API and the first lines of the CSV: what those folders hold is not counted, so items listed as missing may be there. An apply refuses to run until they can be listed.

Read the list before going further. If it is far longer than expected, check the scope and the dates, and look at a few items in the mailbox by hand.

## Review and choose what is added

Nothing is written until you have seen the list and confirmed it.

- **The list.** Each item shows its date, sender, recipients, subject, folder, size, number of attachments (when the source gave the whole message; an IMAP source gives the header only) and why it is listed. Search it (subject, sender, recipients, folder), sort it by any column, filter it by folder, page through it.
- **Preview.** **Preview** on an item reads it at the source now, read only: its header (from, to, cc, date, subject), the start of its text and the names of its attachments. A PST or OST is read in a separate process, as the file preview is.
- **Selection.** Every missing item is ticked at first. Untick items one by one, a whole folder at once (pick it under **Folder**, then **Select none in this folder**), or everything the current search shows (**Select all**, **Select none** act on the filter). The count of what is ticked, and its size, stays above the list. The items found present by a weaker rule (same date, sender and subject, no id both sides share) are listed apart (**List**, **Found by date, sender and subject, or by content**) and unticked: tick one to add it anyway (**Add anyway**) when you judge it is really missing. The selection is saved on the comparison: a reload, or another administrator, sees the same.
- **Confirmation.** **Add the N selected items** opens a summary before anything is written: the number of items and their size, the mailbox (tenant or server) and the folder they go to, with "Nothing on the destination is deleted, moved or changed." The folder is chosen there too, and **Add them** starts the job.
- **A separate folder by default.** The confirmation (and the comparison dialog) pre-selects **A separate folder**, `Recovered items YYYY-MM-DD`: undoing the whole addition is deleting that one folder in the mailbox. Choose **The folders they map to** only when the user wants them in place.
- **The report.** The job that adds the items lists the same items with what became of each: **Written**, **Already there** (`skipped`, found on the target when written), **Error**, or **Not selected** (`not_selected`, missing but not ticked, not written), with a filter per status. **Download CSV** gives that list.

## Add the missing items

Click **Add the N selected items** on a finished comparison and confirm with **Add them**. A new job compares again (the mailbox may have changed since), then writes only what is still missing among the items ticked (and the weak matches ticked, written all the same):

- Into a separate folder, `Recovered items YYYY-MM-DD` by default, with the same folder tree below it (pre-selected in the interface: undoing is deleting that folder, and the user can look and move what she wants), or into the folders they map to, with the [folder mapping](planning.md#folder-mapping) of the mailbox (the default of the API and of `mccb fill` without `--recovered`). Calendars and contacts always go to the collections they map to.
- With their read, answered and starred flags and their original dates, as in a migration.
- Each written item carries mccb's import id, and is recorded like any migrated item: a pause, a crash or a rerun never writes it twice (see [Pause, resume and retry](resume.md)). Running fill missing again finds them present.

Nothing on the target is ever deleted, moved or changed:

- The flags of items already on the target are left as they are (a normal run repairs them, fill missing does not); the items it writes get their flags with the write itself.
- On CalDAV and CardDAV an event or a contact is only written where no resource of its name is (`If-None-Match: *`). A server that says one is there (412, or a 500 when the resource turns out to exist) gets nothing: the item is recorded as already there (status `skipped`, counted as `present_at_write`), never written over.
- The clean-up of collections earlier mccb versions left on a DAV target does not run.
- A target folder that cannot be listed in full stops an apply before anything is written: its items would otherwise be written a second time.

A dry run reaches the target through a wrapper that lets only reads through, and creates nothing either (a CalDAV or CardDAV account without any collection is planned without creating one). The source is read through a read-only wrapper in both cases.

> **Warning.** "Missing" means "not in the mailbox now". A mail the user deleted for good after the migration is missing too, and is added back. Use the date range (only items dated before the migration) and read the list before adding.

**Retry**, **Retry errors** and the **retry failed** of a batch run a fill job again as a fill job (compare, then write what is still missing; a dry run stays a dry run). A fill job has no final resync. Do not start a normal migration on the same mailbox afterwards: it does not know what the other tool copied, and would copy it again.

## API

- `POST /api/runs {account_ids, mode: "fill", dry_run, fill: {scope, into, recovered_folder, before, after, tolerance}, pst_id?}`. `dry_run` is `true` by default. `pst_id`: compare with (and on apply, write from) that uploaded file instead of the source of each mailbox; the job view then has `fill.pst_id` and `fill.pst: {id, filename}`, kept by `fill-apply` and by a rerun (see [PST and OST of the same person](#pst-and-ost-of-the-same-person)). `scope`: `mailbox` (default) or `folder`. `into`: `original` (default) or `recovered`, below `recovered_folder` (default `Recovered items YYYY-MM-DD`, the day of the request). `before` and `after`: `YYYY-MM-DD`, UTC; items without a date are never left out. `tolerance`: seconds between two `Date` headers of one message (5). Answer: `{accounts: [{account_id, email, ready, blocked, notes, job_id?}], jobs}`. Blocked codes: `job_active`, `no_index` (the target cannot list what it holds), `no_kind`, `source_problem`, `unknown_account`.
- `GET /api/jobs/{id}`: `fill: {options, dry_run, kinds: {mail, calendar, contacts: {source, present, missing, filtered, skipped, unreadable, written, errors, present_at_write, by}}, folders, notes, incomplete, target_folders}`. `by` says why items are present: `message_id`, `headers`, `uid`, `content`, `resource`, `import_id`, `migrated`. `incomplete`: `[{kind, folder, error}]`, the target folders that could not be listed.
- `GET /api/jobs/{id}/missing?kind=&status=&weak=&folder=&q=&sort=&order=&selected=&offset=&limit=`: `{total, items: [{id, kind, folder, target, item_key, date, sender, recipients, subject, size, attachments, status, error, selected, forced}], incomplete, selected, selected_bytes, selected_forced}`. `sort`: `date`, `sender`, `recipients`, `subject`, `folder`, `size`, `attachments`, `kind`, `status`; `order`: `asc` or `desc`. `attachments` is null when only the header was read. `status` is `missing` after a dry run, `written`, `error`, `pending`, `skipped` (found on the target when written) or `not_selected` after an apply, and `present_by_headers` or `present_by_content` for an item found present by a weaker rule. `weak=true` lists only those, `weak=false` all but those.
- `PUT /api/jobs/{id}/missing/selection {selected, ids?, kind?, status?, weak?, folder?, q?}`: ticks or unticks these rows, or every row matching the filters, on a finished dry run (**409** otherwise); only missing rows and weak matches. Answer: `{selected, selected_bytes, selected_forced}`.
- `GET /api/jobs/{id}/missing/summary`: `{items, bytes, forced, kinds, destination: {account_id, mailbox, tenant, server}, options, pst, note}`, the confirmation step.
- `GET /api/jobs/{id}/missing/{row}/preview`: `{id, kind, folder, size, headers: {from, to, cc, date, subject}, text, truncated, attachments: [{name, type, size}]}`, read at the source now (**404** the item is gone, **502** or **504** the source failed).
- `POST /api/jobs/{id}/fill-apply {into?, recovered_folder?}`: from a dry run, writes only the rows ticked (**409** when none is); `into` and `recovered_folder` replace where they go. The apply job has `fill.selection: {id, from_job, items, forced}` and per kind `not_selected` and `forced`; its list gives each item's outcome, `not_selected` included. The CSV adds the columns `to`, `size`, `attachments`, `selected`, `forced`.
- `GET /api/jobs/{id}/missing.csv`: the same list as CSV (UTF-8 with BOM, dates in UTC). A comparison that is incomplete starts with one `not_compared` row per target folder that could not be listed.
- `POST /api/jobs/{id}/fill-apply`: an apply job with the options of a finished fill job (the selection, see above), logged as `AUDIT` like `POST /api/runs` with `dry_run: false`. **409** when another job of the mailbox is active.

Command line: `mccb fill ID... [--apply] [--scope folder] [--before D] [--after D] [--recovered] [--watch]`, `mccb missing JOB [--csv]`, `mccb fill-apply JOB [--watch]` (see [Command line](cli.md)).

## Limits

- Exchange (EWS), Microsoft 365 (Graph) and Google were tested against simulated servers only, never the real services. Compare first, read the list, and recover into a separate folder before writing into the user's folders.
- Matching is by headers, not by content: two different messages without a `Message-ID`, with the same `Date`, subject and sender within the tolerance, count as one. A message whose subject the target rewrote (a `[EXT]` tag), or that the target gave another `Message-ID`, counts as missing and gets a second copy.
- A mail deleted at the target after the migration is missing and is added back (see the warning above).
- The whole target is listed at every run: a mailbox of hundreds of thousands of items takes minutes before the comparison starts. Messages flagged `\Deleted` on an IMAP target are not counted.
- Events whose occurrences the target stores as separate items are compared by their series only; a recurring event changed on one side may be added again.
- Tasks are not compared.
- What each target lists: IMAP every selectable folder of the personal namespace (other users' and shared folders are left out); Microsoft 365 every mail folder Graph shows (hidden folders are not listed), every calendar and contact folder; Exchange (EWS) every folder of the kind (search folders left out; for mail `IPF.Note` and its subclasses, `IPF.Imap` and folders without a class); JMAP every mailbox and address book (a mail in several mailboxes counts in each); CalDAV and CardDAV every calendar holding events and every address book.
- On CalDAV and CardDAV, a server that answers `500` to every `If-None-Match` write (not only over an existing resource) gets no event or contact from an apply: they end in error, never written without the condition.
- Microsoft 365 gives events its own UID and contacts none: there they are matched by summary and start, or by name and e-mail addresses.
