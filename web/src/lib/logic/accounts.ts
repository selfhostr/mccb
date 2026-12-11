import type { Account, Job, Pst, SourceSize, TestResult } from '../api/types.ts';
import { pct } from '../format.ts';
import { hasCustomSource, hasOwnTarget } from './connector.ts';

export const ACTIVE_JOB = ['queued', 'running', 'paused', 'stopping'];
export const isActive = (job: Job | undefined | null): boolean => !!job && ACTIVE_JOB.includes(job.status);

export type StatusFilter = '' | 'untested' | 'tested_ok' | 'test_failed' | 'no_pst' | 'active' | 'done' | 'problem';
export const STATUS_FILTERS: StatusFilter[] = ['', 'untested', 'tested_ok', 'test_failed', 'no_pst', 'active', 'done', 'problem'];

/** Where the last connection test of a mailbox left it. */
export type Connection = 'ok' | 'failed' | 'untested';
export function connectionOf(account: Pick<Account, 'status'>): Connection {
	return account.status === 'ok' ? 'ok' : account.status === 'new' ? 'untested' : 'failed';
}

export function connectionCounts(accounts: Iterable<Pick<Account, 'status'>>): Record<Connection, number> {
	const c: Record<Connection, number> = { ok: 0, failed: 0, untested: 0 };
	for (const account of accounts) c[connectionOf(account)]++;
	return c;
}

/** A password change sets the status back to `new` and leaves the old result in place: it no longer applies. */
export function currentResult(account: Pick<Account, 'status' | 'last_test_result'>): TestResult | null {
	return account.status === 'new' ? null : (account.last_test_result ?? null);
}

export function testPassed(result: TestResult): boolean {
	return [result.imap, result.caldav, result.carddav, result.target].every((r) => !r || r.ok);
}

/** The probes a test result shows: IMAP, CalDAV, CardDAV; a mailbox written to a tenant: the tenant alone. */
export function testProbes(result: TestResult, tenantName: string): { key: 'imap' | 'caldav' | 'carddav' | 'target'; name: string }[] {
	if (result.target) return [{ key: 'target', name: tenantName }];
	return [
		{ key: 'imap', name: 'IMAP' },
		{ key: 'caldav', name: 'CalDAV' },
		{ key: 'carddav', name: 'CardDAV' }
	];
}

export function needsAttention(account: Account, job: Job | undefined): boolean {
	return (
		account.status === 'auth_failed' ||
		account.status === 'error' ||
		job?.status === 'failed' ||
		job?.status === 'done_with_errors'
	);
}

export function matchesFilter(
	account: Account,
	job: Job | undefined,
	filter: { q: string; server: number | null; status: StatusFilter; batch?: number | null }
): boolean {
	if (filter.server && account.server_id !== filter.server) return false;
	if (filter.batch && job?.batch_id !== filter.batch) return false;
	if (filter.q && !`${account.email} ${account.login ?? ''}`.toLowerCase().includes(filter.q)) return false;
	switch (filter.status) {
		case 'untested':
			return account.status === 'new';
		case 'tested_ok':
			return account.status === 'ok';
		case 'test_failed':
			return account.status === 'auth_failed' || account.status === 'error';
		case 'no_pst':
			return account.pst_id == null && !hasCustomSource(account);
		case 'active':
			return isActive(job);
		case 'done':
			return job?.status === 'done';
		case 'problem':
			return needsAttention(account, job);
		default:
			return true;
	}
}

export interface Summary {
	total: number;
	running: number;
	done: number;
	attention: number;
}

export function summarize(accounts: Iterable<Account>, jobOf: (id: number) => Job | undefined): Summary {
	const s: Summary = { total: 0, running: 0, done: 0, attention: 0 };
	for (const account of accounts) {
		const job = jobOf(account.id);
		s.total++;
		if (isActive(job)) s.running++;
		if (job?.status === 'done') s.done++;
		if (needsAttention(account, job)) s.attention++;
	}
	return s;
}

/** Order of the list: what needs a person first, then what runs, then the rest, finished last. */
export function rowRank(account: Account, job: Job | undefined): number {
	if (needsAttention(account, job)) return 0;
	if (isActive(job)) return 1;
	return job?.status === 'done' ? 3 : 2;
}

export function jobPercent(job: Pick<Job, 'progress'> | undefined | null): number {
	if (!job?.progress) return 0;
	const { mail, calendar, contacts } = job.progress;
	return pct((mail?.done ?? 0) + (calendar?.done ?? 0) + (contacts?.done ?? 0), (mail?.total ?? 0) + (calendar?.total ?? 0) + (contacts?.total ?? 0));
}

export interface Overall {
	/** Mean of the mailboxes: moves while they run, reaches 100 only when all are through. */
	percent: number;
	/** Seconds at the present rate of the running jobs. Null when nothing is moving. */
	left: number | null;
}

export function overallProgress(accounts: Iterable<Account>, jobOf: (id: number) => Job | undefined): Overall {
	let count = 0;
	let sum = 0;
	let remaining = 0;
	let rate = 0;
	for (const account of accounts) {
		const job = jobOf(account.id);
		count++;
		sum += job?.status === 'done' ? 100 : jobPercent(job);
		if (!job || !isActive(job)) continue;
		for (const stream of [job.progress?.mail, job.progress?.calendar, job.progress?.contacts]) remaining += Math.max(0, (stream?.total ?? 0) - (stream?.done ?? 0));
		if (job.status === 'running') rate += job.rate ?? 0;
	}
	return { percent: count ? Math.round(sum / count) : 0, left: rate > 0 && remaining > 0 ? remaining / rate : null };
}

export interface ImportPlan {
	ready: Account[];
	noPst: Account[];
	noPassword: Account[];
	/** The last connection test was refused: left out unless asked for, the job would most likely fail. */
	refused: Account[];
	active: Account[];
	/**
	 * Informational, not exclusive: mailboxes with calendar or contacts switched on whose destination server has DAV
	 * off. They still start, but only their mail is copied.
	 */
	noDav: Account[];
}

/** What pressing Start would do, said before it happens. */
export function importPlan(
	accounts: Account[],
	jobOf: (id: number) => Job | undefined,
	pstOf: (id: number) => Pst | undefined,
	/** Whether the DAV of a server is on; undefined when the server is not known. */
	davOf?: (serverId: number) => boolean | undefined
): ImportPlan {
	const plan: ImportPlan = { ready: [], noPst: [], noPassword: [], refused: [], active: [], noDav: [] };
	for (const account of accounts) {
		// An own target replaces the server, which then says nothing about where calendars and contacts go.
		if (!isActive(jobOf(account.id)) && !hasOwnTarget(account) && (account.options.calendar || account.options.contacts) && davOf?.(account.server_id) === false) plan.noDav.push(account);
		const pst = account.pst_id != null ? pstOf(account.pst_id) : undefined;
		if (isActive(jobOf(account.id))) plan.active.push(account);
		// A connector source needs no PST; an own target brings its own credentials.
		else if (!hasCustomSource(account) && (!pst || pst.status !== 'valid')) plan.noPst.push(account);
		else if (!account.has_password && !(hasOwnTarget(account) && account.target?.has_secret)) plan.noPassword.push(account);
		else if (account.status === 'auth_failed' || account.status === 'error') plan.refused.push(account);
		else plan.ready.push(account);
	}
	return plan;
}

/** Bytes of mail imported from the source: the job's live count first, else what the account last said. */
export function importedBytes(size: SourceSize | undefined | null, job: Pick<Job, 'bytes_ok'> | undefined | null): number | null {
	return job?.bytes_ok ?? size?.imported ?? null;
}

export interface SizeTotals {
	/** Imported and total over the mailboxes whose source size is known. */
	imported: number;
	total: number;
	/** Mailboxes whose source size is known, out of `count`. */
	known: number;
	count: number;
	/** Some of the sizes are estimates. */
	approx: boolean;
}

/** Bytes across mailboxes. A mailbox whose size is unknown is left out of both sums (`known` < `count` says so). */
export function sizeTotals(accounts: Iterable<Account>, jobOf: (id: number) => Pick<Job, 'bytes_ok'> | undefined): SizeTotals {
	const out: SizeTotals = { imported: 0, total: 0, known: 0, count: 0, approx: false };
	for (const account of accounts) {
		out.count++;
		const size = account.source_size;
		if (size?.bytes == null) continue;
		out.known++;
		out.total += size.bytes;
		out.approx ||= size.approx;
		out.imported += importedBytes(size, jobOf(account.id)) ?? 0;
	}
	return out;
}
