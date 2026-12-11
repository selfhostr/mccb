/** Mirrors app/server/repo.py. */
export interface Server {
	id: number;
	name: string;
	imap_host: string;
	imap_port: number;
	imap_security: 'ssl' | 'starttls' | 'none';
	verify_tls: boolean;
	root_folder: string | null;
	caldav_url: string | null;
	carddav_url: string | null;
	dav_enabled: boolean;
	workers: number;
	notes: string;
	tuning: 'auto' | 'manual';
	builders: number | null;
	/** Last connection test, stored by the server; cleared when a connection setting changes. */
	last_test?: number | null;
	last_test_result?: TestResult | null;
	/** Set on the internal server of a tenant used as destination (GET /api/servers?internal=1 only). */
	connection_id?: number | null;
}

export type ServerInput = Omit<Server, 'id' | 'last_test' | 'last_test_result' | 'connection_id'>;

export interface ProbeResult {
	ok: boolean;
	msg: string;
	quota?: unknown;
	/** Server test with DAV switched off: true when the CalDAV/CardDAV entry point answers anyway. */
	found?: boolean;
	/** It works, with a reservation said in `msg` (a tenant read only: fill missing can compare, not write). */
	warning?: boolean | string | null;
}

export interface TestResult {
	imap?: ProbeResult;
	caldav?: ProbeResult;
	carddav?: ProbeResult;
	/** A mailbox written to a tenant: its access to the tenant (write permission included). */
	target?: ProbeResult;
}

export type AccountStatus = 'new' | 'ok' | 'auth_failed' | 'error';
export interface AccountOptions {
	mail: boolean;
	calendar: boolean;
	contacts: boolean;
	/** Mirror mode: a rerun makes the destination identical to the source (deletions and changes included). Never touches the source. */
	mirror?: boolean;
}

export interface Account {
	id: number;
	server_id: number;
	email: string;
	login: string | null;
	has_password: boolean;
	status: AccountStatus;
	last_test: number | null;
	last_test_result: TestResult | null;
	pst_id: number | null;
	/** Where the items come from. kind 'pst' (or a missing source) = the linked PST. */
	source?: Endpoint;
	/** The account's own target. kind null = the account's server. */
	target?: Endpoint;
	options: AccountOptions;
	/** Whether the source can bring calendars and contacts; null when it cannot be known without reading it (PST, files). */
	source_carries?: { calendar: boolean; contacts: boolean } | null;
	/** IMAP source: the saved server of its host and port, whose CalDAV/CardDAV is read with the source's login; problem: why it is not. */
	source_dav?: { server_id: number | null; problem: SourceDavProblem | null } | null;
	/** Mail at the source and bytes already imported from it. */
	source_size?: SourceSize;
	job: Job | null;
}

/** bytes/count null: unknown (never measured, or the source cannot tell before a job lists it). */
export interface SourceSize {
	bytes: number | null;
	count: number | null;
	/** When it was measured (epoch seconds). */
	at: number | null;
	/** An estimate: see `basis`. */
	approx: boolean;
	/** How the estimate was made: the quota usage of the account (every folder), or the size of the uploaded file. */
	basis?: 'quota' | 'file' | null;
	/** A measure is running in the background. */
	computing: boolean;
	/** It can be measured before a job (POST /accounts/{id}/size); false for a PST or uploaded files. */
	measurable?: boolean;
	/** Bytes of mail imported from this source, every run counted. */
	imported: number | null;
}

export type SourceDavProblem = 'no_server' | 'ambiguous' | 'dav_off' | 'same_mailbox';

export type JobStatus = 'queued' | 'running' | 'paused' | 'stopping' | 'stopped' | 'done' | 'done_with_errors' | 'failed';
export type JobPhase = 'precheck' | 'index' | 'compare' | 'mail' | 'calendar' | 'contacts' | 'verify';
export interface StreamProgress {
	done: number;
	total: number;
	errors: number;
}

export interface Job {
	id: number;
	/** Higher runs first among queued jobs. */
	priority?: number;
	batch_id?: number | null;
	/** 'window': waiting for the allowed hours of the server, resumes by itself. null: paused by the administrator. */
	pause_reason?: 'window' | null;
	account_id: number;
	status: JobStatus;
	phase: JobPhase | null;
	progress: { mail: StreamProgress; calendar: StreamProgress; contacts: StreamProgress; tasks?: StreamProgress };
	current_folder: string | null;
	rate: number | null;
	rate_bytes: number | null;
	/** Bytes of mail imported from this source so far, every run counted. null: not counted yet. */
	bytes_ok?: number | null;
	eta: number | null;
	started_at: number | null;
	finished_at: number | null;
	error: string | null;
	mode?: string | null;
	/** Mirror job: the options, the counters by kind and what stopped it (see MirrorReport); null for the others. */
	mirror?: MirrorReport | null;
	/** Fill missing job (mode "fill"): its options and what the comparison found; null for the others. */
	fill?: FillState | null;
	/** POST /runs: a job of the mailbox that was still active is given back as it is, not created. */
	existing?: boolean;
	created_at?: number | null;
	tuning: { mode: string; builders: number; connections: number; fallback?: boolean } | null;
}

export interface LogLine {
	n: number;
	ts: number | string | null;
	level: string;
	msg: string;
}

export interface JobError {
	id: number;
	kind: string;
	folder: string | null;
	item_key: string | null;
	subject: string | null;
	error: string | null;
	updated_at?: number | string | null;
}

export interface ScanFolder {
	path: string[] | string;
	kind: string;
	count: number;
}

export type PstStatus = 'uploading' | 'validating' | 'valid' | 'invalid' | 'fetching' | 'cancelling' | 'fetch_failed';
export type PstSource = 'upload' | 'inbox' | 'fetch';

/** Outcome of the automatic assignment; unknown results and extra fields are kept as served. */
export interface PstChain {
	result: 'assigned' | 'ambiguous' | 'no_match' | 'account_has_pst' | 'already_assigned' | 'error' | (string & {});
	account_id?: number;
	job_id?: number;
	error?: string;
	[key: string]: unknown;
}

export interface Pst {
	id: number;
	filename: string;
	size: number;
	status: PstStatus;
	scan: {
		/** 'files' for an upload that is not a PST (mbox, .eml, .msg, .ics, .vcf, .zip). */
		format?: string;
		/** The formats found in a 'files' upload. */
		contents?: string[];
		folders?: ScanFolder[];
		totals?: Record<string, number>;
		errors?: unknown[];
		n_skipped?: number;
	} | null;
	error: string | null;
	pst_sha?: string | null;
	created_at?: number | null;
	updated_at?: number | null;
	source?: PstSource;
	/** Label without secrets: the URL host, the drop folder, ... */
	origin?: string | null;
	/** Progress while fetching; `size` is 0 until the remote total is known. */
	received_bytes?: number | null;
	chain?: PstChain | null;
}

export type FetchKind = 'http' | 'sftp' | 's3';

export interface UploadInfo {
	id: number;
	filename?: string;
	size?: number;
	chunk_size: number;
	received: number[];
	status?: string;
	pst_id?: number;
}

export interface CsvResult {
	created: number;
	updated: number;
	errors: { line: number; msg: string }[];
	warnings?: { line: number; msg: string }[];
}

export interface Health {
	ok: boolean;
	worker?: { alive: boolean; last_seen: number | null };
	version?: string;
}

/** GET /api/connectors: the catalogue. Forms are drawn from `fields`, so a kind the UI has never seen still works. */
export type ConnectorFieldType = 'text' | 'password' | 'number' | 'boolean' | 'select' | 'url' | (string & {});

export interface ConnectorField {
	name: string;
	label: string;
	type: ConnectorFieldType;
	required: boolean;
	secret: boolean;
	default: unknown;
	options?: string[];
	help?: string;
	/** 'connection' fields live on a source connection (tenant), 'mailbox' ones on the account. */
	scope?: 'mailbox' | 'connection';
}

export interface ConnectorRole {
	items: string[];
	capabilities: string[];
	fields: ConnectorField[];
}

export interface Connector {
	kind: string;
	label: string;
	description: string;
	source: ConnectorRole | null;
	target: ConnectorRole | null;
	/** True when the connector can register a connection and list its mailboxes (m365_graph). */
	directory?: boolean;
	/** True when "Connect with Microsoft" is available (a bootstrap app is configured). */
	provision?: boolean;
}

/** Source or own target of an account as the API shows it. Secrets never come back. */
export interface Endpoint {
	kind: string | null;
	config: Record<string, unknown>;
	has_secret: boolean;
	/** Set when the source is read through, or the target writes to, a connection (tenant). */
	connection?: { id: number; name: string; kind?: string } | null;
}

export interface EndpointInput {
	kind: string | null;
	config?: Record<string, unknown>;
	/** Omitted keeps the stored secrets, {} clears them, a value replaces that field (empty removes it). */
	secrets?: Record<string, string>;
	/** A saved connection (server, tenant) that holds the shared settings; config and secrets give the mailbox's part. */
	connection_id?: number;
	/** A target in a tenant whose root folder changes: true sends everything again under it, false keeps the history. */
	resend?: boolean;
}

export type ConnectorErrorKind = 'auth' | 'config' | 'unreachable' | 'transient' | 'rejected' | 'quota' | 'folder_missing';

export interface ConnectorProbe {
	ok: boolean;
	msg: string;
	error_kind?: ConnectorErrorKind | (string & {});
	folders?: { path: string[] | string; kind: string; special?: string | null; count: number }[];
	/** Source test: the mail it holds, when it could be measured in a few seconds. */
	size?: { bytes: number; count: number | null; approx: boolean } | null;
	quota?: unknown;
	/** It works, with a reservation (a tenant without the write permission): the text says which. */
	warning?: string | boolean | null;
}

/** GET/PUT /api/intake/settings. Secrets are write-only: `has_*` says they are set. */
export type NotificationEvent =
	| 'upload_finished'
	| 'analysis_valid'
	| 'analysis_invalid'
	| 'job_done'
	| 'job_done_with_errors'
	| 'job_failed'
	| 'job_stopped'
	| 'phase_mail'
	| 'phase_calendar'
	| 'phase_contacts'
	| 'batch_finished'
	| 'disk_low'
	| 'repeated_crash';

export interface NotifyChannels {
	ntfy: { enabled: boolean; url: string; topic: string; priority: number; has_token: boolean };
	webhook: { enabled: boolean; url: string; has_token: boolean };
	email: { enabled: boolean; host: string; port: number; security: 'ssl' | 'starttls' | 'none'; username: string; from: string; to: string; has_password: boolean };
}

export interface IntakeSettings {
	notifications: {
		enabled: boolean;
		mask_addresses: boolean;
		group_window: number;
		disk_low_mb: number;
		events: Record<NotificationEvent, boolean>;
	} & NotifyChannels;
	inbox: { enabled: boolean; settle_seconds: number; path: string };
	auto_chain: { enabled: boolean; start_import: boolean; default_domains: Record<string, string> };
}

/** PUT body: partial at every level; secrets (`token`, `password`) only when changed, "" clears. */
export type IntakeSettingsPatch = {
	notifications?: Partial<Omit<IntakeSettings['notifications'], 'ntfy' | 'webhook' | 'email' | 'events'>> & {
		events?: Partial<Record<NotificationEvent, boolean>>;
		ntfy?: Partial<Omit<NotifyChannels['ntfy'], 'has_token'>> & { token?: string };
		webhook?: Partial<Omit<NotifyChannels['webhook'], 'has_token'>> & { token?: string };
		email?: Partial<Omit<NotifyChannels['email'], 'has_password'>> & { password?: string };
	};
	inbox?: Partial<Omit<IntakeSettings['inbox'], 'path'>>;
	auto_chain?: Partial<IntakeSettings['auto_chain']>;
};

export type NotifyChannel = 'ntfy' | 'webhook' | 'email';

export interface NotifyTestResult {
	ok: boolean;
	results: Record<string, { ok: boolean; error: string | null }>;
}

export interface InboxListing {
	path: string;
	enabled: boolean;
	settle_seconds: number;
	files: { name: string; size: number; modified_ago: number }[];
}

/** POST /api/runs body. `name` makes a batch; `mode: 'delta'` is the final resync. */
export interface RunInput {
	account_ids: number[];
	name?: string;
	mode?: 'full' | 'delta' | 'mirror' | 'fill';
	/** Fill missing only (mode "fill"): what is compared and where the missing items go. */
	fill?: FillOptionsInput;
	/** Fill missing only: compare with (and add from) this valid file instead of the mailbox's own source. */
	pst_id?: number;
	/** Mirror and fill missing. true (the default on the server): nothing is written, the answer is a MirrorPlan. */
	dry_run?: boolean;
	/** Mirror only: the most the run may delete on a mailbox, in percent of what the destination holds. */
	max_delete_percent?: number;
	/** Mirror only: lets a run delete more than the limit above. */
	allow_large_delete?: boolean;
	/** Mirror only: the percentage above only applies from this many deletions of a kind (integer from 0; 10 by default on the server). */
	min_delete_count?: number;
	/** Mirror only: the keys of the folders (the `folder` of a `source_empty` block) whose empty listing is accepted: their items are deleted. */
	allow_empty_folders?: string[];
}

export type MirrorKind = 'mail' | 'calendar' | 'contacts' | 'tasks';
export type MirrorAction = 'add' | 'update' | 'delete';
export type MirrorCounts = Partial<Record<MirrorKind, number>>;

export interface MirrorBlock {
	/** mirror_off, source_unlistable, too_many_deletes, source_empty, no_prior_run, uidvalidity_changed, target_unreachable, job_active, unknown_account. */
	code: string;
	message: string;
	/** job_active: the job still queued or running. */
	job_id?: number;
	/** source_empty and too_many_deletes: the kind of item concerned. */
	kind?: MirrorKind;
	/** source_empty: the key of the folder, to pass in `allow_empty_folders`. */
	folder?: string;
	/** too_many_deletes: the `max_delete_percent` that would let the deletions through. */
	needed_percent?: number;
}

/** Not a block: what the mirror run will do that is worth knowing (soft_delete, hard_delete, no_copy_kept, shared_resource, target_modified; a code this version does not know shows its message). */
export interface MirrorNote {
	code: string;
	message: string;
}

export interface MirrorSample {
	kind: MirrorKind;
	action: MirrorAction;
	folder: string;
	subject: string;
	date: string;
}

/** What a mirror run would do to one mailbox's destination. */
export interface MirrorAccountPlan {
	account_id: number;
	email: string;
	ready: boolean;
	to_add: MirrorCounts;
	to_update: MirrorCounts;
	to_delete: MirrorCounts;
	blocked: MirrorBlock[];
	sample: MirrorSample[];
	notes?: MirrorNote[];
}

/** The answer of POST /runs with mode mirror and dry_run true. */
export interface MirrorPlan {
	accounts: MirrorAccountPlan[];
}

/** What a mirror run did to one kind of item. */
export interface MirrorCounters {
	added: number;
	updated: number;
	deleted: number;
	skipped_by_safety: number;
	errors: number;
}

/** job.report.mirror (and job.mirror): the options, what stopped the run, and the counters keyed by kind. */
export type MirrorReport = {
	options?: { max_delete_percent: number; allow_large_delete: boolean };
	blocked?: MirrorBlock[];
	notes?: MirrorNote[];
} & Partial<Record<MirrorKind, MirrorCounters>>;

/** One entry of the answer of POST /runs with mode mirror and dry_run false. */
export interface MirrorStart {
	account_id: number;
	email: string | null;
	ready: boolean;
	blocked: MirrorBlock[];
	job_id?: number;
}

/** The answer of POST /runs with mode mirror and dry_run false: a job per mailbox that may run, the others stay blocked. */
export interface MirrorRun {
	accounts: MirrorStart[];
	jobs: Job[];
}

export type PlanStatus = 'queued' | 'running' | 'done' | 'failed';
export type PlanAccountStatus = 'ok' | 'warning' | 'error';
export type PlanKind = 'mail' | 'calendar' | 'contacts';

export interface PlanKindTotals {
	folders: number;
	items: number;
	bytes: number | null;
	done: number;
	to_migrate: number;
	to_migrate_bytes: number | null;
	bytes_estimated?: boolean;
	filtered: Record<string, number>;
	oversized: number;
	oversized_bytes: number;
	folders_to_create: number;
	excluded_folders: number;
	excluded_items: number;
}

export interface PlanFolder {
	path: string[] | string;
	kind?: string;
	items: number;
	bytes: number | null;
	to_migrate: number;
	/** The folder it will land in. */
	target: string | null;
	/** null when the target cannot say (DAV). */
	create: boolean | null;
	excluded: boolean;
	filtered?: Record<string, number>;
	oversized?: number;
	error?: string;
}

export interface PlanAccount {
	account_id: number;
	email?: string | null;
	status: PlanAccountStatus;
	error?: string;
	source?: { kind: string | null; ok: boolean; msg: string; error_kind?: string } | null;
	targets?: Record<string, { ok: boolean; msg?: string; quota?: unknown; append_limit?: number | null }>;
	kinds?: Partial<Record<PlanKind, PlanKindTotals>>;
	/** Absent in events. */
	folders?: PlanFolder[];
	quota?: { used: number | null; limit: number | null; free: number; need: number; enough: boolean } | null;
	target_limit?: number | null;
	warnings?: string[];
	notes?: string[];
}

export interface PlanResult {
	accounts: PlanAccount[];
	totals: { accounts: number; ok: number; warning: number; error: number; to_migrate: number; to_migrate_bytes: number; oversized: number; filtered: number };
	done: number;
	total: number;
}

/** POST /api/runs/plan (202) then GET /api/plans/{id} until `status` is done or failed. */
export interface Plan {
	id: number;
	status: PlanStatus;
	account_ids: number[];
	error: string | null;
	result: PlanResult | null;
}

export type BatchState = 'queued' | 'running' | 'paused' | 'finished' | 'empty';
export type BatchAction = 'pause' | 'resume' | 'stop' | 'retry-failed';

export interface Batch {
	id: number;
	name: string;
	created_at: number;
	state: BatchState;
	jobs: number;
	by_status: Partial<Record<JobStatus, number>>;
	items: Record<PlanKind, StreamProgress>;
	failed: number;
	with_errors: number;
	finished_at: number | null;
	/** Only from GET /api/batches/{id} and the actions. */
	changed?: number;
	skipped?: number;
}

export interface FolderRule {
	source: string;
	target: string;
}

export interface PolicyWindow {
	days?: number[];
	start: string;
	end: string;
	tz: string;
}

/** Server or account policy. `window` and `rate_mb_s` belong to servers. */
export interface Policy {
	folder_map?: FolderRule[];
	exclude_folders?: string[];
	date_from?: string;
	date_to?: string;
	max_size_mb?: number;
	window?: PolicyWindow;
	rate_mb_s?: number;
}

/** GET /api/servers/{id}/policy and /api/accounts/{id}/policy (the account also gets `effective`). */
export interface PolicyDoc {
	policy: Policy | null;
	effective?: Policy;
}

export interface CompareFolder {
	kind: string;
	target: string | null;
	folders: string[];
	expected: number;
	on_target: number | null;
	missing: number;
	extra?: number | null;
	sent: number;
	errors: number;
	pending: number;
	filtered: number;
	skipped: number;
	error?: string;
}

export interface Compare {
	id?: number;
	status: 'queued' | 'running' | 'done' | 'failed' | 'none';
	error?: string | null;
	result: {
		ok: boolean;
		totals: Record<string, number>;
		folders: CompareFolder[];
	} | null;
}

/** GET /api/jobs/{id}/filtered and /oversized. */
export interface LeftOutItem {
	id: number;
	kind: string;
	folder: string | null;
	item_key: string | null;
	subject: string | null;
	size: number | null;
	error: string | null;
	reason?: string;
}

export interface ApiToken {
	id: number;
	name: string;
	prefix: string;
	created_at: number;
	last_used_at: number | null;
	revoked_at: number | null;
}

/** POST /api/tokens: `token` is in this answer only. */
export interface CreatedToken extends ApiToken {
	token: string;
}

// ---------------------------------------------------------------- repair tab (docs/repair.md)
export type RepairIssue = 'replacement_chars' | 'mojibake' | 'attachment_names' | 'detached_images' | 'unreadable';
export type RepairMode = 'scan' | 'repair' | 'restore';
export type RepairRunStatus = 'queued' | 'running' | 'stopping' | 'stopped' | 'done' | 'done_with_errors' | 'failed';

export interface RepairProgress {
	total: number;
	seen: number;
	affected: number;
	repaired: number;
	restored: number;
	skipped: number;
	errors: number;
	folder: string | null;
	folders_done: number;
	folders_total: number;
}

export interface RepairFolder {
	seen: number;
	affected: number;
	repaired: number;
	issues: Partial<Record<RepairIssue, number>>;
}

export interface RepairExample {
	folder: string;
	uid: string;
	subject: string;
	date: string;
	issues: RepairIssue[];
	fixed: RepairIssue[] | null;
}

export interface RepairReport {
	issues: Partial<Record<RepairIssue, number>>;
	folders: Record<string, RepairFolder>;
	examples: RepairExample[];
	errors: { folder: string; uid: string | null; msg: string }[];
	notes: string[];
}

export interface RepairRun {
	id: number;
	box_id: number;
	mode: RepairMode;
	status: RepairRunStatus;
	folder: string | null;
	progress: RepairProgress;
	error: string | null;
	created_at: number;
	started_at: number | null;
	finished_at: number | null;
	issues: Partial<Record<RepairIssue, number>>;
	report?: RepairReport;
}

export interface RepairBox {
	id: number;
	server_id: number;
	email: string;
	login: string;
	has_password: boolean;
	status: AccountStatus;
	last_test: number | null;
	last_test_result: TestResult | null;
	created_at: number;
	last_scan: RepairRun | null;
	active_run: RepairRun | null;
}

export interface RepairSummary {
	subject: string;
	text: string;
	parts: { name: string; type: string; inline: boolean; size: number | null }[];
}

export interface RepairPreview {
	issues: RepairIssue[];
	already: boolean;
	before: RepairSummary;
	after: RepairSummary | null;
	fixes: RepairIssue[];
	left: RepairIssue[];
	error: string | null;
}

// ---------------------------------------------------------------- duplicates tab
export type DedupKind = 'mail' | 'calendar' | 'contacts';
export type DedupMode = 'scan' | 'dedup';
export type DedupRunStatus = RepairRunStatus;

export interface DedupProgress {
	phase: DedupKind | null;
	folder: string | null;
	folders_done: number;
	folders_total: number;
	seen: number;
	total: number;
	groups: number;
	duplicates: number;
	deleted: number;
	skipped: number;
	errors: number;
}

export interface DedupTotal {
	items: number;
	groups: number;
	duplicates: number;
	deleted: number;
	skipped: number;
}

export interface DedupFolder extends DedupTotal {
	kind: DedupKind;
	name: string;
	/** 'no_uidplus', 'no_etag' or free text. */
	refused: string | null;
}

export interface DedupExample {
	kind: DedupKind;
	folder: string;
	label: string;
	detail: string;
	copies: number;
	keep: string;
	remove: string[];
}

export interface DedupReport {
	folders: DedupFolder[];
	examples: DedupExample[];
	errors: { kind: DedupKind; folder: string; msg: string }[];
	/** 'no_uidplus', 'dav_disabled'. */
	notes: string[];
	log: { ts: number; level: 'info' | 'warning' | 'error'; msg: string }[];
}

export interface DedupRun {
	id: number;
	box_key: string;
	email: string;
	mode: DedupMode;
	kinds: DedupKind[];
	status: DedupRunStatus;
	progress: DedupProgress;
	totals: Partial<Record<DedupKind, DedupTotal>>;
	error: string | null;
	created_at: number;
	started_at: number | null;
	finished_at: number | null;
	report?: DedupReport;
}

export interface DedupBox {
	key: string;
	source: 'account' | 'repair';
	ref_id: number;
	server_id: number;
	email: string;
	login: string;
	status: AccountStatus;
	dav: boolean;
	usable: boolean;
	unusable_reason: null | 'no_password';
	busy: null | 'migration' | 'repair';
	last_scan: DedupRun | null;
	last_run: DedupRun | null;
	active_run: DedupRun | null;
}

/** Source connections (Microsoft 365 tenants). Secrets never come back. */
export interface CheckItem {
	key: string;
	ok: boolean;
	level: 'required' | 'optional';
	msg: string;
	missing?: string[];
}

export interface CheckResult {
	ok: boolean;
	checks: CheckItem[];
	tenant_name?: string;
	/** The tenant can be written (a destination): Mail.ReadWrite granted. Null: unknown. */
	write?: boolean | null;
}

export interface SourceConnection {
	id: number;
	name: string;
	kind: string;
	config: Record<string, unknown>;
	has_secret: boolean;
	/** Names of the secrets the server holds (never their values): a mailbox only gives the others. */
	secret_names?: string[];
	notes: string | null;
	last_test: number | null;
	last_test_result: CheckResult | null;
	accounts: number;
	/** Accounts writing to it (a destination). */
	targets?: number;
	/** Its kind can be a destination (a tenant). */
	can_target?: boolean;
	/** Set when the app was created in the tenant by "Connect with Microsoft". */
	provisioned?: { app_object_id: string; sp_object_id: string; created_at: number; access?: ProvisionAccess; roles?: string[] } | null;
	created_at: number;
}

/** What "Connect with Microsoft" asks: read only (a source) or read and write (a destination too). */
export type ProvisionAccess = 'read' | 'write';

export interface ProvisionFlow {
	flow_id: string;
	user_code: string;
	verification_uri: string;
	expires_in: number;
	interval: number;
	message: string;
}

export type ProvisionStatus = 'waiting' | 'working' | 'done' | 'error' | 'expired';
export type ProvisionStep = 'signin' | 'app' | 'consent' | 'secret' | 'propagation' | 'test' | 'remove';

/** Why a flow failed (or ended with a warning), stable: the UI translates it, `error` stays the English details. */
export type ProvisionErrorCode =
	| 'not_admin'
	| 'app_changed'
	| 'consent_refused'
	| 'expired'
	| 'step_refused'
	| 'propagation_timeout'
	| 'login_refused'
	| 'unreachable'
	| 'other_tenant'
	| 'cancelled'
	| 'unexpected';

export interface ProvisionState {
	status: ProvisionStatus;
	step: ProvisionStep | null;
	error: string | null;
	error_code: ProvisionErrorCode | null;
	connection: SourceConnection | null;
}

export interface SourceConnectionInput {
	name: string;
	kind: string;
	config: Record<string, unknown>;
	/** On update: omitted keeps stored secrets, {} clears them, a value replaces that field. */
	secrets?: Record<string, string>;
	notes?: string | null;
}

export type TenantMailboxKind = 'user' | 'shared' | 'room' | 'equipment' | 'unknown';

export interface TenantMailbox {
	id: string;
	display_name: string;
	mail: string;
	upn: string;
	aliases: string[];
	kind: TenantMailboxKind;
	enabled: boolean;
	licensed: boolean;
}

export interface TenantMailboxes {
	fetched_at: number;
	purpose_checked: boolean;
	mailboxes: TenantMailbox[];
	hidden: { guests: number; no_mailbox: number };
}

export type MatchState = 'ready' | 'linked' | 'other_source' | 'no_target' | 'no_source' | 'conflict';
export type CoverageState = 'on' | 'off' | 'no_dav' | 'failed' | 'unknown' | 'no_permission';

export interface Coverage {
	mail: CoverageState;
	calendar: CoverageState;
	contacts: CoverageState;
	tasks: CoverageState;
}

/** The server side of a matching row: the mccb account, as the matching screen needs it. */
export interface MatchAccount {
	id: number;
	email: string;
	status: AccountStatus;
	last_test: number | null;
	last_test_result: TestResult | null;
	/** Source kind of the account today (null or 'pst' without a valid file: free to link). */
	source_kind: string | null;
	/** Set when the account is already read through a source connection. */
	source_connection_id: number | null;
	/** No source of its own worth keeping, or already read through this tenant: it can be chosen as a destination. */
	free?: boolean;
}

/**
 * One row of the matching screen, one pair (or one lone side).
 * - mailbox is null only for 'no_source', account is null only for 'no_target';
 * - matched_by and matched_address say how the pair was made ('alias' shows "via alias x", 'manual': the destination
 *   was chosen by hand, the account is linked to this mailbox whatever its address);
 * - conflict_with: for 'conflict', the address of the tenant mailbox that won the account;
 * - last_job: the account's latest job (linked rows show it), null when none.
 */
export interface MatchRow {
	state: MatchState;
	mailbox: TenantMailbox | null;
	account: MatchAccount | null;
	matched_by: 'mail' | 'upn' | 'alias' | 'manual' | null;
	matched_address: string | null;
	conflict_with?: string | null;
	coverage: Coverage;
	last_job: { id: number; status: JobStatus } | null;
}

export interface MatchResponse {
	connection: { id: number; name: string };
	server: { id: number; name: string; dav_enabled: boolean; caldav_ok: boolean | null; carddav_ok: boolean | null };
	rows: MatchRow[];
	counts: Partial<Record<MatchState, number>>;
	/** From the mailbox listing the match was computed on. */
	fetched_at: number;
	purpose_checked: boolean;
	hidden: { guests: number; no_mailbox: number };
}

export interface LinkInput {
	server_id: number;
	/** manual: a destination chosen by hand (any other box of the server linked to this mailbox lets it go). */
	links: { account_id: number; mailbox_id: string; manual?: boolean }[];
	include_tasks?: boolean;
	start?: boolean;
	mode?: 'full' | 'delta';
	batch_name?: string;
}

export interface LinkResponse {
	linked: number[];
	errors: { account_id: number; msg: string }[];
	jobs: Job[];
	batch_id: number | null;
}

// ------------------------------------------------------------------ fill missing (docs/fill-missing.md)
export type FillScope = 'mailbox' | 'folder';
export type FillInto = 'original' | 'recovered';
export type FillKind = 'mail' | 'calendar' | 'contacts';
export type FillReason = 'import_id' | 'message_id' | 'headers' | 'uid' | 'content' | 'migrated' | 'resource';

/** The `fill` of POST /runs with mode "fill". Dates are YYYY-MM-DD (UTC midnight). */
export interface FillOptionsInput {
	scope?: FillScope;
	into?: FillInto;
	recovered_folder?: string;
	before?: string;
	after?: string;
	tolerance?: number;
}

export interface FillOptions {
	scope: FillScope;
	into: FillInto;
	recovered_folder: string | null;
	before: string | null;
	after: string | null;
	tolerance: number;
}

export interface FillCounters {
	source: number;
	present: number;
	missing: number;
	filtered: number;
	/** Given up by an earlier run (a crash of the source library, too large...): not compared, not a source problem. */
	skipped?: number;
	unreadable: number;
	written: number;
	errors: number;
	/** Apply: a resource of its name found on the destination when written (DAV), left as it was. */
	present_at_write?: number;
	/** Apply from a reviewed dry run: missing items left unticked, and weak matches ticked to be added anyway. */
	not_selected?: number;
	forced?: number;
	by: Partial<Record<FillReason | (string & {}), number>>;
}

export interface FillFolder {
	kind: FillKind;
	folder: string;
	target: string | null;
	source: number;
	present: number;
	missing: number;
	filtered: number;
	skipped?: number;
	unreadable: number;
}

/** A destination folder a fill job could not list: what it holds is not counted. */
export interface FillIncomplete {
	kind: FillKind;
	folder: string;
	error: string;
}

/** Job.fill: the options of a fill job and what its comparison found (filled in as the job runs). */
export interface FillState {
	options: FillOptions;
	dry_run: boolean;
	kinds?: Partial<Record<FillKind, FillCounters>>;
	folders?: FillFolder[];
	notes?: string[];
	/** Destination folders that could not be listed: the comparison is incomplete (a dry run), an apply refuses. */
	incomplete?: FillIncomplete[];
	target_folders?: Partial<Record<FillKind, { folders: number; items: number }>>;
	/** Compared with another file than the mailbox's own source (POST /runs pst_id). */
	pst_id?: number | null;
	pst?: { id: number; filename: string } | null;
	/** Apply from a reviewed dry run: that job, and how many rows it ticked. */
	selection?: { id: number; from_job: number; items: number; forced: number } | null;
	started_at?: number | null;
	finished_at?: number | null;
}

export type FillBlockCode = 'unknown_account' | 'job_active' | 'no_index' | 'source_problem' | 'no_kind';

export interface FillAccount {
	account_id: number;
	email: string | null;
	ready: boolean;
	blocked: { code: FillBlockCode | (string & {}); message: string; job_id?: number }[];
	notes?: { code: string; message: string }[];
	job_id?: number;
}

/** The answer of POST /runs with mode "fill": a job per mailbox that may have one, the others blocked. */
export interface FillRun {
	accounts: FillAccount[];
	jobs: Job[];
}

export type FillItemStatus = 'missing' | 'written' | 'error' | 'pending' | 'inflight' | 'skipped' | 'present_by_headers' | 'present_by_content' | 'not_selected';

export interface FillItem {
	/** The row, for the selection and the preview. */
	id: number;
	kind: FillKind;
	folder: string;
	target: string | null;
	item_key: string;
	date: number | null;
	sender: string | null;
	recipients?: string | null;
	subject: string | null;
	size?: number | null;
	/** null: unknown. */
	attachments?: number | null;
	status: FillItemStatus | (string & {});
	error: string | null;
	/** A weak match ticked to be added anyway. */
	forced?: 0 | 1;
	selected?: 0 | 1;
}

/** What is ticked on a dry run: the apply writes these rows. */
export interface FillSelection {
	selected: number;
	selected_bytes: number;
	selected_forced: number;
}

/** GET /api/jobs/{id}/missing */
export interface FillItems extends Partial<FillSelection> {
	total: number;
	items: FillItem[];
	incomplete?: FillIncomplete[];
}

export type FillSort = 'date' | 'sender' | 'recipients' | 'subject' | 'folder' | 'size' | 'attachments' | 'kind' | 'status';

/** PUT /api/jobs/{id}/missing/selection: the rows `ids`, or every row matching the filters. */
export interface FillSelectionInput {
	selected: boolean;
	ids?: number[];
	kind?: FillKind;
	status?: string;
	weak?: boolean;
	folder?: string;
	q?: string;
}

/** GET /api/jobs/{id}/missing/summary: what an apply would write, and where. */
export interface FillSummary {
	items: number;
	bytes: number;
	forced: number;
	kinds: Partial<Record<FillKind, number>>;
	destination: { account_id: number; mailbox: string; tenant: string | null; server: string | null };
	options: FillOptions;
	pst: { id: number; filename: string } | null;
	note: string | null;
}

/** GET /api/jobs/{id}/missing/{row}/preview */
export interface FillPreview {
	id: number;
	kind: FillKind;
	folder: string;
	size: number | null;
	headers: { from?: string; to?: string; cc?: string; date?: string; subject?: string };
	text: string;
	truncated: boolean;
	attachments: { name: string; type: string; size: number | null }[];
}

/** POST /api/jobs/{id}/fill-apply */
export interface FillApplyInput {
	into?: FillInto;
	recovered_folder?: string;
}
