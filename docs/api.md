# API

JSON over HTTP, `/api` prefix, session cookie or `Authorization: Bearer <API token>`. `/docs`, `/redoc` and `/openapi.json` are disabled.

- `POST /api/login {password}` ; `POST /api/logout` ; `GET /api/me`
- `POST /api/password {current, new}`, change the admin password (`new` ≥ 8 characters). Requires a valid session and a correct
  `current`. Returns **409** if the `ADMIN_PASSWORD` env var is set (the env var always wins, so the password cannot be changed
  through the API). On success, the new hash is stored in `data/admin.json`, **all other sessions are invalidated** and a
  fresh session cookie is returned for the caller.
- Servers: `GET/POST /api/servers`, `GET/PUT/DELETE /api/servers/{id}`, `POST /api/servers/{id}/test`
  Server = `{id,name,imap_host,imap_port,imap_security:'ssl'|'starttls'|'none',verify_tls,`
  `last_test:float|null,last_test_result:{imap,caldav,carddav}|null,` (stored by the test, cleared when a connection setting changes)
  `root_folder:str|null,caldav_url:str|null,carddav_url:str|null,dav_enabled:bool,workers:int,notes,`
  `tuning:'auto'|'manual',builders:int|null}` (manual: `workers` IMAP connections, `builders` builder processes, null =
  machine default; `tuning` omitted on creation = `manual` if `workers` is not 2 or 4 (earlier defaults) else `auto`, omitted on update = unchanged)
  (`caldav_url`/`carddav_url`: empty = `.well-known` auto-discovery, otherwise a template with `{email}`, `{user}`, `{domain}`)
- Mailboxes (`account` in the API): `GET /api/accounts?server_id=`, `POST /api/accounts {server_id,email,password,login?}`
  (or `{target_connection_id,email,target_config?}` for a mailbox of a tenant, see "A tenant as destination" below),
  `PUT/DELETE /api/accounts/{id}`, `POST /api/accounts/{id}/test` → `{imap:{ok,msg,quota},caldav:{ok,msg},carddav:{ok,msg}}`,
  `POST /api/accounts/import-csv` (multipart file + server_id; columns `email;password[;login]`, `,` or `;`, optional header)
  → `{created,updated,errors:[{line,msg}]}` ; `GET /api/accounts/csv-template`.
  Account = `{id,server_id,email,login,has_password,status:'new'|'ok'|'auth_failed'|'error',last_test,`
  `pst_id|null,source:{kind,config,has_secret},target:{kind|null,config,has_secret},options:{mail:bool,calendar:bool,contacts:bool},`
  `source_size:{bytes|null,count|null,at|null,approx,basis:'quota'|'file'|null,computing,measurable,imported},job:{...}|null}`.
  `source_size` is the mail at the current source (null: unknown, never 0): measured in the background when the source is
  set (IMAP: `STATUS SIZE`, else the sum of `RFC822.SIZE`; read only), refreshed by each job's listing when the source gives
  item sizes, an estimate (`approx`) from the quota or the uploaded file otherwise. `imported` = bytes of mail written to the
  target for this source; a job carries the live value in `bytes_ok`. `POST /api/accounts/{id}/size` measures again
  (422 when the source can only be measured by a job).
- Repair (see [Repair a damaged mailbox](repair.md)), a list separate from the accounts:
  `GET/POST /api/repair/boxes {server_id,email,password,login?}`, `PUT/DELETE /api/repair/boxes/{id}` (409 while a repair or duplicates run is active),
  `POST /api/repair/boxes/{id}/test` → `{imap:{ok,msg,quota,uidplus}}`, `POST /api/repair/boxes/import-csv` (multipart file + server_id)
  → `{created,updated,errors,ids}`. Box = `{id,server_id,email,login,has_password,status,last_test,last_test_result,last_scan:Run|null,active_run:Run|null}`.
  `POST /api/repair/runs {box_ids,mode:'scan'|'repair'|'restore',folder?}` → 202 `{runs:[Run],skipped_busy:[id]}`; `GET /api/repair/runs/{id}`
  (with `report:{issues,folders,examples,errors,notes}`), `GET /api/repair/boxes/{id}/runs`, `POST /api/repair/runs/{id}/stop`.
  Run = `{id,box_id,mode,status:'queued'|'running'|'stopping'|'stopped'|'done'|'done_with_errors'|'failed',folder,progress:{total,seen,affected,repaired,restored,skipped,errors,folder,folders_done,folders_total},error,issues}`.
  `POST /api/repair/boxes/{id}/preview {folder,uid}` → `{issues,already,before:{subject,text,parts},after|null,fixes,left,error}` (reads only).
- Duplicates (see [Remove duplicates](duplicates.md)), on the IMAP-target accounts and the mailboxes added by hand (`/api/repair/boxes`, one list for both tabs; a mailbox with a password wins over an account without one, and no migration is needed):
  `GET /api/dedup/boxes` → `[Box]`, Box = `{key:'account:<id>'|'repair:<id>',source,ref_id,server_id,email,login,status,dav,usable,`
  `unusable_reason:null|'no_password',busy:null|'migration'|'repair',last_scan:Run|null,last_run:Run|null,active_run:Run|null}`.
  `POST /api/dedup/runs {box_keys,mode:'scan'|'dedup',kinds?:['mail','calendar','contacts'],confirm?}` → 202 `{runs:[Run],skipped_busy:[key]}`
  (`dedup` deletes permanently and needs `confirm:true`, else 422; a mailbox a migration or repair writes to is skipped);
  `GET /api/dedup/runs/{id}` (with `report:{folders:[{kind,name,items,groups,duplicates,deleted,skipped,refused}],examples,errors,notes,log}`),
  `GET /api/dedup/boxes/{key}/runs`, `POST /api/dedup/runs/{id}/stop`.
  Run = `{id,box_key,email,mode,kinds,status,progress:{phase,folder,folders_done,folders_total,seen,total,groups,duplicates,deleted,skipped,errors},`
  `totals:{<kind>:{items,groups,duplicates,deleted,skipped}},error,created_at,started_at,finished_at}`.
- Connectors (see [Connectors](connectors.md)):
  `GET /api/connectors` → `[{kind,label,description,source:Role|null,target:Role|null}]`, with
  Role = `{items:[...],capabilities:[...],fields:[{name,label,type,required,secret,default,options?,help?}]}`.
  Render forms from it: `type` is `text`, `password`, `number`, `boolean`, `select` or `url`, and new kinds need no UI change.
  `GET/PUT /api/accounts/{id}/source`, `PUT` body `{kind,config,secrets?}`, returns the account. `kind:"pst"` goes back to the PST
  (`config:{pst_id}` optional). Migration state is kept per source: pointing at a source again resumes it without duplicates.
  `PUT /api/accounts/{id}/pst` only changes the linked file (**409** while a job of the mailbox is active; what was written
  from the previous file stays known, pointing back to it resumes without duplicates): it does not switch an account away from another source, except between a PST (`kind:"pst"`) and any other uploaded file (`kind:"files"`, `config:{pst_id}`), which it sets itself.
  `GET/PUT /api/accounts/{id}/target`, same body, `kind:null` goes back to the server of the account. The target serves the items
  it declares, the server covers the others. Pointing at another mailbox forgets the account's items: everything is sent again.
  Secrets: `secrets` omitted keeps them, `{}` clears them, a value replaces that field. They are never returned (`has_secret` only).
  **422** invalid config or unknown kind, **409** while a job is active for the account.
  `POST /api/connectors/{kind}/test {role:'source'|'target',config,secrets?,account_id?}` tries a config without saving it
  (`secrets` omitted with `account_id`: those stored on the account for this kind) →
  `{ok:true,msg,folders:[{path,kind,special,count}]}` for a source, `{ok:true,msg,quota,...}` for a target,
  `{ok:false,error_kind:'auth'|'config'|'unreachable'|'transient'|'rejected'|'quota'|'folder_missing',msg}` when refused.
  Exchange kinds and their fields: see [Exchange](exchange.md). A job's `progress` and report gain `tasks` on routes that carry tasks.
  `POST /api/accounts/{id}/rules {delimiter?,root_folder?,trash_folder?,managesieve?:{host?,port?,security?,verify_tls?,login?,password?,script_name?,activate?}}`
  reads the inbox rules of a source with the `rules` capability and converts them to Sieve, best effort →
  `{ok:true,script,converted:[name],partial:[{name,dropped:[...]}],not_converted:[{name,reasons:[...]}],warnings:[...],uploaded,activated,upload_error:{error_kind,msg}|null}`,
  `{ok:false,error_kind,msg}` if the source refuses. `managesieve` uploads the script (default host, login and password: those of the account);
  it is not activated unless `activate` is true. **422** if the source cannot read rules.
  Fields gain `scope:'mailbox'|'connection'` and connectors `directory:bool` (true: they can be a source connection).
  An account source gains `connection:{id,name}|null` (absent for a PST); `has_secret` is then that of the connection.
  `PUT /api/accounts/{id}/source {connection_id,config}` reads the source through that connection: `config` carries the
  mailbox fields only (others **422**, so do `secrets`); a `PUT` without `connection_id` drops the link.
  Through a shared server (a connection of a kind without directory, see below) the account keeps its own settings and
  secrets: `config` and `secrets` carry what the server does not set, the server's values win, and the whole is validated
  (**422** names the missing field). `has_secret` is then true when the server or the account holds one.
  The CSV export writes the merged settings of a linked account (never the secret); importing them back keeps the link,
  other settings replace it.
- Source connections (one credential for many accounts: a Microsoft 365 tenant, see [Exchange](exchange.md); or a server
  shared by mailboxes, for any other kind that reads mailboxes, PST and uploaded files excepted):
  `GET /api/source-connections` → `[Connection]`, `POST` `{name,kind,config,secrets,notes?}` → 201 Connection,
  `GET/PUT/DELETE /api/source-connections/{id}`. Connection = `{id,name,kind,config,has_secret,secret_names,notes,last_test,last_test_result,accounts,created_at}`
  (`accounts`: linked count; `secret_names`: which secrets are stored, never their value). A kind with a directory:
  `config` holds its `connection` fields only (others **422**). A kind without one (IMAP, JMAP, CalDAV...) is a shared
  server: `config` and `secrets` take any part of the kind's settings, none required, and each mailbox gives the rest.
  `PUT`: fields omitted are kept, `secrets` as for accounts; changing a connection field or the secret
  clears the last test. **409** when changing `tenant_id` or `cloud`, or deleting, while accounts are linked
  (`detail:{msg,accounts}` on delete); for a shared server, **409** when a linked mailbox would miss a setting or
  would become another mailbox (its address cannot change: create another server).
  The routes below (test, mailboxes, match, link, provision) need a directory: **422** for a shared server, which is
  checked with each mailbox.
  `POST /api/source-connections/test {kind,config,secrets?,id?}` (unsaved; `id` fills omitted secrets) and
  `POST /api/source-connections/{id}/test` (stored, saves the result) → `{ok,checks:[{key,ok,level:'required'|'optional',msg,missing?}],tenant_name?}`;
  a refusal is an answer, not an HTTP error.
  `GET /api/source-connections/{id}/mailboxes?refresh=0|1` → `{fetched_at,purpose_checked,mailboxes:[{id,display_name,mail,upn,aliases,kind,enabled,licensed,guess?}],hidden:{guests,no_mailbox}}`,
  kept 5 minutes in memory (`refresh=1` reads again); **502** when the tenant refuses.
  `GET /api/source-connections/{id}/match?server_id=N&refresh=0|1` (no `server_id`: the server with the most matches) →
  `{connection:{id,name},server:{id,name,dav_enabled,caldav_ok,carddav_ok},rows,counts,fetched_at,purpose_checked,hidden}`,
  row = `{state:'ready'|'linked'|'no_target'|'no_source'|'other_source'|'conflict',mailbox|null,account:{id,email,status,last_test,last_test_result,source_kind,source_connection_id,free}|null,`
  `matched_by:'mail'|'upn'|'alias'|'manual'|null,matched_address|null,conflict_with?,coverage:{mail,calendar,contacts,tasks},last_job:{id,status}|null}`,
  coverage values `on|off|no_dav|failed|unknown|no_permission`. An account linked to the connection stays paired with the
  mailbox it reads, whatever its address (`manual` when no address of the mailbox is its own; `ready` until a job has run).
  `free`: no source of its own worth keeping, or already linked to this connection.
  `POST /api/source-connections/{id}/link {server_id,links:[{account_id,mailbox_id,manual?}],include_tasks?,start?,mode?,batch_name?}`
  → `{linked:[account_id],errors:[{account_id,msg}],jobs:[Job],batch_id}`. Per account: on that server, no active job, no
  other source (a PST without a valid file is none); others go on. An account already linked, or configured alone for the same
  tenant, keeps its `mailbox` value: same migration state, no duplicates. `include_tasks` omitted: the last test's tasks
  check (true if never tested). `start` queues the jobs as `POST /api/runs` does. **409** `detail:{msg,errors}` when none is linked.
  An account linked to another mailbox of the tenant is refused. `manual: true` (a destination chosen by hand): the other
  accounts of the server linked to that mailbox go back to their own source (refused while one has an active job).
  `PUT /api/accounts/{id}/source {}` undoes a link (back to automatic).
  Connection gains `provisioned:{app_object_id,sp_object_id,created_at,access:'read'|'write',roles:[...]}|null` (set when made by
  Connect with Microsoft, not secret), `targets` (accounts writing to it) and `can_target` (its kind can be a destination).
- A tenant as destination (a connection whose kind writes and has `connection` fields, today `m365_graph`):
  `PUT /api/accounts/{id}/target {connection_id,kind?,config}` writes the account's items to the tenant: `config` carries
  the mailbox fields of the target only (`mailbox`, default the address of the account, `import_mode`, `root_folder`,
  `time_zone`, `send_invitations`); a connection field in it is **422**, so are `secrets` (those of the connection serve), a
  `kind` other than the connection's, and a connection that cannot be a destination (a shared server). A `PUT` without
  `connection_id` drops the link. The account's target gains `connection:{id,name,kind}|null`, `has_secret` is then that of
  the connection. Another tenant or mailbox forgets the account's items, as any change of target does.
  `POST /api/accounts {target_connection_id,email,target_config?,options?,pst_id?}` (no `server_id`, no password) creates a
  mailbox for the tenant: it goes to the internal server of the connection, created on first use, named like it and
  kept in step with its name. `GET /api/servers` does not list such servers (`?internal=1` does, with `connection_id`
  set); `PUT/DELETE` on one, and `PUT /api/servers/{id}/policy` (set the policy of each mailbox instead), is **409**.
  One account per tenant mailbox: the pair (connection, `mailbox`) is unique, the mailbox compared without case, on every
  path (create, `PUT .../target`, CSV, a change of address); a mailbox taken is **409**
  `{code:'mailbox_exists',msg,account_id,pst_id}` (the account that has it and its file, so that a client can offer to use
  the new file for it). `POST /api/accounts` and `PUT /api/accounts/{id}` answer the same **409** for an address already on
  the server. Such a mailbox keeps the tenant as its destination: `PUT .../target` to anything else, or moving it to
  another server, is **422**; no account moves into the internal server either. It has no password nor login: `PUT
  /api/accounts/{id}` with `password`, or a `login` other than its address, is **422**. Changing its address also changes
  its `mailbox` when that was its address (compared without case). `POST /api/accounts/import-csv` takes `connection_id`
  instead of `server_id`: the addresses alone are enough, each new mailbox is linked to the tenant (column
  `target_mailbox` for another mailbox); a row is checked before anything is written for it. The export has the
  columns `target_connection` (the name of the connection) and `target_mailbox`; imported into any server, such a row goes
  back to that tenant. `POST /api/accounts/{id}/test` of a mailbox written to a tenant answers `{target:{ok,msg}}`
  (whatever password is stored), and `{target:{ok:true,warning:true,msg}}` when the tenant can be read but not written
  (`Mail.ReadWrite` missing: fill missing can compare, a run that writes stops before writing). Deleting the connection, or
  removing its application (`deprovision`), is **409** while accounts read from it or write to it; its internal server
  goes with it. Two jobs never write the same tenant mailbox at once (an older account with its own target of the same
  tenant and mailbox included): the second waits in the queue, as two jobs of one account do.
  What was written stays known while the identity of the target stays the same (the tenant and the mailbox, without
  case): another import mode, time zone or invitation setting, or another case of the mailbox, keeps it, and so does an own
  `m365_graph` target made a link to the connection of the same tenant. Another tenant or mailbox forgets it (everything
  is sent again). Another `root_folder`, once something was written, is **409** `{code:'root_folder_changed',msg}` unless
  the body says `resend`: `true` forgets what was written (everything sent again under the new root folder), `false`
  keeps it where it is (only new items go under the new one). A route whose source and destination are the same mailbox
  of the same tenant is **422** (`PUT .../source`, `PUT .../target`, linking a tenant).
  Writing needs the write permissions of the tenant. Before writing (a normal run, a final resync, the mirror, applying
  fill missing) a job reads the application roles of its token: without `Mail.ReadWrite` (calendars: `Calendars.ReadWrite`,
  contacts: `Contacts.ReadWrite`) it fails before any write, naming the permission; without `Tasks.ReadWrite.All` the tasks
  are left out with a warning; with `import_mode` `import_mime` and no `Mail-Advanced.ReadWrite.All` the log warns. A dry run
  of fill missing only reads: no write permission needed. `POST /api/connectors/{kind}/test {role:'target',connection_id,config}`
  tests a target through the connection (its secret), `ok:true` with `warning` (the missing permission) when
  `Mail.ReadWrite` is missing. With `role:'source'`, a connection field in `config` is ignored: the connection's own serve.
  The tenant test (`POST /api/source-connections/{id}/test?target=1`, or without `target` once accounts write to it; the
  unsaved test takes `target` in its body) adds the checks `mail_write` (required), `calendars_write`, `contacts_write`,
  `tasks_write` and `mail_import` (optional); every tenant test answers `write:bool|null` (Mail.ReadWrite granted).
- Connect with Microsoft (device code flow, see [Exchange](exchange.md)): the `m365_graph` entry of `GET /api/connectors`
  gains `provision:bool` (`M365_BOOTSTRAP_CLIENT_ID` not empty).
  `POST /api/source-connections/provision {cloud?,name?,access?}` (cloud default `global`, name default the organisation's,
  access `read` (default) or `write`) → 201 `{flow_id,user_code,verification_uri,expires_in,interval,message}`: sign in at
  `verification_uri` with `user_code` as an administrator of the client tenant. mccb then creates the app "mccb migration"
  with the read-only application permissions (`access:'write'`: also `Mail.ReadWrite`, `Calendars.ReadWrite`,
  `Contacts.ReadWrite`, `Tasks.ReadWrite.All`, and `Mail-Advanced.ReadWrite.All` when the tenant offers it),
  grants admin consent, adds a client secret (1 year), waits for propagation (about 3 minutes at most), saves the connection
  and stores the check as a Test. **409** when turned off, **422** unknown cloud or access, **502** when the login service refuses.
  `POST /api/source-connections/{id}/grant-write` → same answer: a new sign-in, then the write permissions are added to the
  application created by Connect with Microsoft and granted (admin consent), the permissions it had kept, nothing granted
  twice; no second application, same client ID and secret. The flow waits until a new token carries `Mail.ReadWrite`, then
  stores the check as a Test and sets `provisioned.access` to `write`. Its steps are `signin`, `consent`, `propagation`.
  **409** for a connection not made by Connect with Microsoft (add the permissions to its application by hand), without
  its tenant ID or client ID, or turned off; the flow ends with `other_tenant` when the account signed in belongs to
  another tenant, and with `app_changed`, before anything is changed, when the application recorded is no longer the one
  the connection signs in with (its `appId`, and that of its service principal, differ from the client ID). Changing the
  client ID or the tenant ID of a connection clears `provisioned`: Grant write access and Remove then refuse it.
  `POST /api/source-connections/{id}/deprovision` → same answer: a new sign-in, then only the application mccb created is
  deleted and `provisioned` cleared (the connection stays; `DELETE` it if wanted). **409** if not provisioned or turned off.
  `GET /api/source-connections/provision/{flow_id}` → `{status:'waiting'|'working'|'done'|'error'|'expired',
  step:null|'signin'|'app'|'consent'|'secret'|'propagation'|'test'|'remove',error:null|string,
  error_code:null|'not_admin'|'consent_refused'|'expired'|'step_refused'|'propagation_timeout'|'login_refused'|'unreachable'|
  'other_tenant'|'cancelled'|'unexpected',connection:Connection|null}` (poll every `interval` seconds; `connection` set
  on `done`). `error_code` is stable, for the UI to translate; `error` is the English text, with what Graph answered
  (e.g. `Graph 403 Authorization_RequestDenied: …`). Done with `step:'propagation'` and an `error`: the credentials
  did not work in time, the connection is saved all the same, run its Test again later. A failure before saving removes the
  half-made application. **404** unknown or expired flow (kept 15 minutes after the end).
  `DELETE /api/source-connections/provision/{flow_id}` cancels (204, also for an unknown flow). The delegated token stays in
  memory for the flow only; the secret is never returned.
- PST upload (resumable):
  `POST /api/uploads {filename,size,last_modified}` → `{id,chunk_size,received:[n...]}` (same file = same upload, resume)
  `PUT /api/uploads/{id}/chunks/{n}` binary body, `X-Chunk-Sha256` header → 200 `{n,ok}` / 422 if wrong hash
  `GET /api/uploads/{id}` → `{id,filename,size,chunk_size,received:[...],status}`
  `POST /api/uploads/{id}/complete` → starts validation (signature + scan); `GET /api/psts`, `GET /api/psts/{id}`,
  `DELETE /api/psts/{id}` ; `GET /api/psts/{id}/preview?limit=20` (limit 1..200) → zip (.eml/.ics/.vcf per folder, sample spread across mails/appointments/contacts) generated by the engine in a subprocess (`app.server.preview`, 120 s timeout); 404 unknown, 409 if PST not `valid`, 500 `{detail:"crash libpff pendant l'aperçu"}` if the subprocess dies; PST = `{id,filename,size,status:'uploading'|'validating'|'valid'|'invalid',scan:{...},error}`. An uploaded file that is not a PST (mbox, Maildir in a zip, .eml, .msg, .ics, .vcf, .zip) is analysed too: `scan = {format:'files',contents:[...],folders:[{path,kind,count}],totals:{mail,calendar,contacts},skipped:[...],n_skipped}`, and `/preview` answers 409 for it. Validation errors name both the PST and the file formats
  `PUT /api/accounts/{id}/pst {pst_id}`
- Server-side intake (see [Server-side intake](server-intake.md)):
  `POST /api/psts/fetch` starts a download on the server and returns the PST row (status `fetching`). Body, by `kind`:
  `http` `{url, token? | username?, password?}`; `sftp` `{host, port?, path, username, password? | private_key?, passphrase?,
  host_key_sha256?}`; `s3` `{endpoint, bucket, key, region?, access_key, secret_key}`; all accept `filename?`.
  422 if the destination is refused (link-local, metadata) or the body is incomplete, 507 if the disk is too full.
  Secrets are encrypted and never returned.
  `POST /api/psts/{id}/cancel` → `{ok, state:'cancelling'|'removed'}` (409 if the PST is not being fetched);
  `POST /api/psts/{id}/retry-fetch` (only from `fetch_failed`) → PST.
  `GET /api/intake/inbox` → `{path, enabled, settle_seconds, files:[{name,size,modified_ago}]}`.
  PST rows gain `source:'upload'|'inbox'|'fetch'`, `origin` (label without secrets), `received_bytes` (progress while
  `fetching`; `size` is 0 until the total is known) and `chain` (outcome of the automatic assignment, or null:
  `{result:'assigned'|'ambiguous'|'no_match'|'account_has_pst'|'already_assigned'|'error', account_id?, job_id?, ...}`).
  PST `status` also takes `fetching`, `cancelling` and `fetch_failed` (reason in `error`).
- Settings: `GET /api/intake/settings`, `PUT /api/intake/settings` (partial update, same shape) →
  `{notifications:{enabled,mask_addresses,group_window,disk_low_mb,events:{<event>:bool},`
  `ntfy:{enabled,url,topic,priority,has_token},webhook:{enabled,url,has_token},`
  `email:{enabled,host,port,security,username,from,to,has_password}},`
  `inbox:{enabled,settle_seconds,path},auto_chain:{enabled,start_import,default_domains:{server_id:domain}}}`.
  Secrets (`ntfy.token`, `webhook.token`, `email.password`) are write-only: omit to keep, `""` to clear. 422 with a message on invalid input.
  `POST /api/intake/notifications/test {channel?}` → `{ok, results:{<channel>:{ok,error}}}`; no `channel` = every enabled one.
- Jobs: `POST /api/runs {account_ids:[...]}` (queues), `POST /api/jobs/{id}/pause|resume|stop|retry`,
  `GET /api/jobs?active=1`, `GET /api/jobs/{id}` → `{id,account_id,status:'queued'|'running'|'paused'|'stopping'|'stopped'|'done'|'done_with_errors'|'failed',`
  `phase:'precheck'|'mail'|'calendar'|'contacts'|'verify',progress:{mail:{done,total,errors},calendar:{...},contacts:{...}},`
  `current_folder,rate,eta,started_at,finished_at,error,tuning:{mode,builders,connections,fallback}|null}`
  `GET /api/jobs/{id}/log?after=` (lines), `GET /api/jobs/{id}/report` (JSON), `GET /api/jobs/{id}/errors`,
  `POST /api/jobs/{id}/retry-errors`
- Planning (see [Plan, filter and control a migration](planning.md)):
  `POST /api/runs/plan {account_ids}` → **202** `{id,status:'queued'|'running'|'done'|'failed',account_ids,error,result}`; `GET /api/plans/{id}` (full result:
  `{accounts:[{account_id,email,status:'ok'|'warning'|'error',source,targets,kinds,folders,quota,target_limit,warnings,notes}],totals,done,total}`), `GET /api/plans`.
  Nothing is written to a target. `POST /api/runs` also takes `name` (creates a batch), `mode:'full'|'delta'|'mirror'|'fill'` and `priority`.
  `mode:'mirror'` also takes `dry_run` (default true: `{accounts:[{account_id,email,ready,to_add,to_update,to_delete,blocked,sample}]}`,
  nothing written), `max_delete_percent` (20) and `allow_large_delete` (false); with `dry_run:false` → `{accounts,jobs}`. The account
  option `options.mirror` (GET/PUT `/api/accounts/{id}`) enables it. See [Mirror](planning.md#mirror).
- Fill missing: `POST /api/runs {account_ids, mode:'fill', dry_run?:true, fill?:{scope:'mailbox'|'folder', into:'original'|'recovered',
  recovered_folder?, before?:'YYYY-MM-DD', after?:'YYYY-MM-DD', tolerance?:5}}` → `{accounts:[{account_id,email,ready,blocked,notes,job_id?}],jobs}`
  (one job of mode `fill` per mailbox, a dry run included). The job view has `fill:{options,dry_run,kinds,folders,notes,incomplete,target_folders}`.
  `pst_id` (top level): compare with, and on apply write from, that uploaded file instead of the source of each mailbox
  (a PST and an OST of the same person); the mailbox keeps its own file, what each file wrote stays apart (items are kept
  per file), the job view gains `fill.pst_id` and `fill.pst:{id,filename}`, kept by `fill-apply` and by a rerun. **404**
  unknown file, **422** a file not valid yet. One job at a time per mailbox, whatever file it reads.
  `GET /api/jobs/{id}/missing?kind=&status=&weak=&offset=&limit=` → `{total,items:[{kind,folder,target,item_key,date,sender,subject,status,error}],incomplete}`
  (`weak=true`: only the items found present by a weaker rule, `present_by_headers`/`present_by_content`; `false`: all but those),
  `GET /api/jobs/{id}/missing.csv`, `POST /api/jobs/{id}/fill-apply` → the apply job, logged as `AUDIT` (**409** another job active, or not a finished fill job).
  Review before writing: the rows also carry `id, recipients, size, attachments, selected, forced`, the list takes
  `folder, q, sort, order, selected` and answers `selected, selected_bytes, selected_forced`;
  `PUT /api/jobs/{id}/missing/selection {selected, ids?, kind?, status?, weak?, folder?, q?}` ticks rows of a finished dry
  run (kept on it), `GET /api/jobs/{id}/missing/summary` is the confirmation step, `GET /api/jobs/{id}/missing/{row}/preview`
  reads one item at the source (header, text, attachment names), and `fill-apply {into?, recovered_folder?}` from a dry run
  writes only the rows ticked (**409** none), weak matches ticked included (`forced`); rows not ticked end `not_selected`.
  `retry` and `retry-errors` of a fill job, and `retry-failed` of its batch, keep the mode `fill`; `POST /api/jobs/{id}/delta` refuses it (**409**). See [Fill missing](fill-missing.md).
  `GET/PUT /api/servers/{id}/policy` and `GET/PUT /api/accounts/{id}/policy`: `{policy}` (account: also `effective`); body
  `{folder_map:[{source,target}],exclude_folders:[...],date_from,date_to,max_size_mb}` plus, for a server, `window:{days?,start,end,tz}` and `rate_mb_s`;
  `null` or `{}` clears; **422** with the reason when invalid.
  `GET /api/batches`, `GET /api/batches/{id}` → `{id,name,created_at,state:'queued'|'running'|'paused'|'finished',jobs,by_status,items,failed,with_errors,finished_at,job_list?}`;
  `POST /api/batches/{id}/pause|resume|stop|retry-failed` → batch plus `{changed,skipped}`.
  `POST /api/jobs/reorder {job_ids}` → `{queue:[...]}`; `PUT /api/jobs/{id}/priority {priority}`; `POST /api/jobs/{id}/delta` (final resync of a finished job).
  `POST /api/jobs/{id}/compare {detail?}` → **202**; `GET /api/jobs/{id}/compare[?run=1&detail=1]` → `{id,status,result:{ok,totals,folders:[{kind,target,folders,expected,on_target,missing,extra,sent,errors,pending,filtered,skipped,missing_items?}]}}` or `{status:'none'}`;
  `GET /api/jobs/{id}/compare/csv`. `GET /api/jobs/{id}/filtered`, `GET /api/jobs/{id}/oversized`.
  Jobs gain `priority`, `batch_id` and `pause_reason` (`'window'`: waiting for the allowed hours, resumes by itself; `null`: paused by the administrator).
  The report gains `filtered`, `oversized`, `policy`, `totals.<kind>.filtered` and, after a comparison, `compare`.
- Mailboxes as CSV: `POST /api/accounts/import-csv` accepts the optional columns of [Import mailboxes](import-accounts.md) and may answer `warnings:[{line,msg}]`;
  `GET /api/accounts/export-csv[?server_id=]` writes them back (never a password or a secret).
- API tokens (see [Command line and API tokens](cli.md)): `GET /api/tokens`, `POST /api/tokens {name}` → **201** with `token` (shown once), `DELETE /api/tokens/{id}`.
  Any route accepts `Authorization: Bearer <token>`; the token routes themselves need a session (**403** with a token).
- Real time: `GET /api/events` (SSE) emits `job` / `pst` / `account` with the full object, `plan` and `compare` (plans without their folder lists), and `upload` with `{id,status,received_count}`.
- `GET /api/health`.
