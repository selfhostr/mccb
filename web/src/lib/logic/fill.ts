/**
 * Fill missing (docs/fill-missing.md): the request of the dialog, and the reading of what a fill job found. Pure
 * functions, no API call: the dialog and the job panel use them, the unit tests check them.
 */
import type { FillCounters, FillInto, FillKind, FillOptionsInput, FillReason, FillScope, FillState, Job, JobPhase, RunInput } from '../api/types.ts';

export const FILL_KINDS: readonly FillKind[] = ['mail', 'calendar', 'contacts'];
export const FILL_REASONS: readonly FillReason[] = ['migrated', 'import_id', 'message_id', 'headers', 'uid', 'content'];
/** The steps of a fill job, in order. A dry run stops after the comparison. */
export const FILL_PHASES_DRY: readonly JobPhase[] = ['precheck', 'index', 'compare'];
export const FILL_PHASES_APPLY: readonly JobPhase[] = ['precheck', 'index', 'compare', 'mail', 'calendar', 'contacts', 'verify'];
export const RECOVERED_PREFIX = 'Recovered items';
export const RECOVERED_MAX = 120;
export const MISSING_PAGE = 50;

export interface FillForm {
	scope: FillScope;
	into: FillInto;
	recoveredFolder: string;
	before: string;
	after: string;
}

/** The name the server gives the separate folder by default: the day of the request, in UTC. */
export function defaultRecoveredName(now: Date = new Date()): string {
	return `${RECOVERED_PREFIX} ${now.toISOString().slice(0, 10)}`;
}

export function emptyForm(now: Date = new Date()): FillForm {
	return { scope: 'mailbox', into: 'original', recoveredFolder: defaultRecoveredName(now), before: '', after: '' };
}

/** A real calendar day written YYYY-MM-DD (what an <input type="date"> gives), or empty. */
export function validDay(value: string): boolean {
	if (!value) return true;
	if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
	const d = new Date(`${value}T00:00:00Z`);
	return !Number.isNaN(d.getTime()) && d.toISOString().slice(0, 10) === value;
}

export type FormProblem = 'bad_before' | 'bad_after' | 'order' | 'folder_empty' | null;

/** What stops the form from being sent, the first problem only. */
export function formProblem(form: FillForm): FormProblem {
	if (!validDay(form.before)) return 'bad_before';
	if (!validDay(form.after)) return 'bad_after';
	if (form.before && form.after && form.after >= form.before) return 'order';
	if (form.into === 'recovered' && !cleanFolder(form.recoveredFolder)) return 'folder_empty';
	return null;
}

/** As the server keeps it: no slash (it would make a subfolder), spaces folded, cut to its limit. */
export function cleanFolder(name: string): string {
	return name.replace(/\//g, ' ').split(/\s+/).filter(Boolean).join(' ').slice(0, RECOVERED_MAX);
}

export function fillOptions(form: FillForm): FillOptionsInput {
	const out: FillOptionsInput = { scope: form.scope, into: form.into };
	if (form.into === 'recovered') out.recovered_folder = cleanFolder(form.recoveredFolder);
	if (form.before) out.before = form.before;
	if (form.after) out.after = form.after;
	return out;
}

/** POST /api/runs: a fill job per mailbox. A dry run (the default) writes nothing. */
export function fillBody(ids: readonly number[], form: FillForm, dryRun = true): RunInput {
	return { account_ids: [...ids], mode: 'fill', dry_run: dryRun, fill: fillOptions(form) };
}

export const isFill = (job: Pick<Job, 'mode'> | null | undefined): boolean => job?.mode === 'fill';

export function fillPhases(job: Pick<Job, 'fill'>): readonly JobPhase[] {
	return job.fill?.dry_run === false ? FILL_PHASES_APPLY : FILL_PHASES_DRY;
}

export interface FillRow extends FillCounters {
	kind: FillKind;
}

const zero = (): FillCounters => ({ source: 0, present: 0, missing: 0, filtered: 0, unreadable: 0, written: 0, errors: 0, by: {} });

/** One row per kind the job compared, in a stable order. */
export function fillRows(state: FillState | null | undefined): FillRow[] {
	const kinds = state?.kinds ?? {};
	return FILL_KINDS.filter((k) => kinds[k]).map((k) => ({ ...zero(), ...kinds[k], kind: k }));
}

export function fillTotals(state: FillState | null | undefined): FillCounters {
	const t = zero();
	for (const row of fillRows(state)) {
		for (const key of ['source', 'present', 'missing', 'filtered', 'unreadable', 'written', 'errors'] as const) t[key] += row[key] ?? 0;
		for (const [reason, n] of Object.entries(row.by ?? {})) t.by[reason] = (t.by[reason] ?? 0) + (n ?? 0);
	}
	return t;
}

/** Why the items are present, the known reasons first, without the zeros. */
export function presentBy(counters: Pick<FillCounters, 'by'>): { reason: string; count: number }[] {
	const by = counters.by ?? {};
	const known = FILL_REASONS.filter((r) => by[r]).map((r) => ({ reason: r as string, count: by[r] ?? 0 }));
	const other = Object.keys(by)
		.filter((r) => !(FILL_REASONS as readonly string[]).includes(r) && by[r])
		.sort()
		.map((r) => ({ reason: r, count: by[r] ?? 0 }));
	return [...known, ...other];
}

/** The folders with something to say, the ones with missing items first. */
export function fillFolders(state: FillState | null | undefined) {
	return [...(state?.folders ?? [])].sort((a, b) => Number(b.missing > 0) - Number(a.missing > 0) || FILL_KINDS.indexOf(a.kind) - FILL_KINDS.indexOf(b.kind) || a.folder.localeCompare(b.folder));
}

/** A finished dry run that found something: its missing items can be added. */
export function canApplyFill(job: Pick<Job, 'mode' | 'status' | 'fill'> | null | undefined): boolean {
	if (!job || job.mode !== 'fill' || !job.fill?.dry_run) return false;
	if (job.status !== 'done' && job.status !== 'done_with_errors') return false;
	return fillTotals(job.fill).missing > 0;
}

/** Where an apply writes the mail: null for the folders they map to. */
export function recoveredFolderOf(state: FillState | null | undefined): string | null {
	return state?.options?.into === 'recovered' ? state.options.recovered_folder || null : null;
}

export const csvHref = (jobId: number) => `/api/jobs/${jobId}/missing.csv`;

export function missingQuery(offset: number, kind?: FillKind | '', limit = MISSING_PAGE): string {
	const q = new URLSearchParams({ offset: String(Math.max(0, offset)), limit: String(limit) });
	if (kind) q.set('kind', kind);
	return q.toString();
}
