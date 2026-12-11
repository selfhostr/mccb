/**
 * Fill missing (docs/fill-missing.md): the request of the dialog, and the reading of what a fill job found. Pure
 * functions, no API call: the dialog and the job panel use them, the unit tests check them.
 */
import type { FillApplyInput, FillCounters, FillInto, FillItemStatus, FillKind, FillOptionsInput, FillReason, FillScope, FillSelectionInput, FillSort, FillState, Job, JobPhase, RunInput } from '../api/types.ts';

export const FILL_KINDS: readonly FillKind[] = ['mail', 'calendar', 'contacts'];
export const FILL_REASONS: readonly FillReason[] = ['migrated', 'import_id', 'message_id', 'uid', 'resource', 'headers', 'content'];
/** Found present without an id both sides share: listed apart, for a check by eye. */
export const WEAK_STATUSES: readonly FillItemStatus[] = ['present_by_headers', 'present_by_content'];
export type FillView = 'missing' | 'weak';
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

/** A separate folder by default: undoing an apply is deleting that one folder. */
export function emptyForm(now: Date = new Date()): FillForm {
	return { scope: 'mailbox', into: 'recovered', recoveredFolder: defaultRecoveredName(now), before: '', after: '' };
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

/** POST /api/runs: a fill job per mailbox. A dry run (the default) writes nothing. `pstId`: compare with that file instead of the mailbox's own source. */
export function fillBody(ids: readonly number[], form: FillForm, dryRun = true, pstId: number | null = null): RunInput {
	return { account_ids: [...ids], mode: 'fill', dry_run: dryRun, fill: fillOptions(form), ...(pstId != null ? { pst_id: pstId } : {}) };
}

/** The file a fill job compared with, when it is not the mailbox's own source. */
export function fillFile(state: FillState | null | undefined): { id: number; filename: string } | null {
	if (state?.pst) return state.pst;
	return state?.pst_id != null ? { id: state.pst_id, filename: '' } : null;
}

export const isFill = (job: Pick<Job, 'mode'> | null | undefined): boolean => job?.mode === 'fill';

export function fillPhases(job: Pick<Job, 'fill'>): readonly JobPhase[] {
	return job.fill?.dry_run === false ? FILL_PHASES_APPLY : FILL_PHASES_DRY;
}

export interface FillRow extends FillCounters {
	kind: FillKind;
}

const zero = (): FillCounters => ({ source: 0, present: 0, missing: 0, filtered: 0, skipped: 0, unreadable: 0, written: 0, errors: 0, present_at_write: 0, by: {} });
const SUMMED = ['source', 'present', 'missing', 'filtered', 'skipped', 'unreadable', 'written', 'errors', 'present_at_write'] as const;

/** One row per kind the job compared, in a stable order. */
export function fillRows(state: FillState | null | undefined): FillRow[] {
	const kinds = state?.kinds ?? {};
	return FILL_KINDS.filter((k) => kinds[k]).map((k) => ({ ...zero(), ...kinds[k], kind: k }));
}

export function fillTotals(state: FillState | null | undefined): FillCounters {
	const t = zero();
	for (const row of fillRows(state)) {
		for (const key of SUMMED) t[key] = (t[key] ?? 0) + (row[key] ?? 0);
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
	if (job.fill.incomplete?.length) return false; // an apply refuses while a destination folder cannot be listed
	return fillTotals(job.fill).missing > 0;
}

/** Where an apply writes the mail: null for the folders they map to. */
export function recoveredFolderOf(state: FillState | null | undefined): string | null {
	return state?.options?.into === 'recovered' ? state.options.recovered_folder || null : null;
}

export const csvHref = (jobId: number) => `/api/jobs/${jobId}/missing.csv`;

/** The destination folders a dry run could not list, empty when the comparison is complete. */
export function incompleteFolders(state: FillState | null | undefined): string[] {
	return (state?.incomplete ?? []).map((x) => x.folder);
}

/** `view`: the items to add (and what became of them), or those found present only by a weaker rule. */
export function missingQuery(offset: number, kind?: FillKind | '', limit = MISSING_PAGE, view: FillView = 'missing'): string {
	const q = new URLSearchParams({ offset: String(Math.max(0, offset)), limit: String(limit) });
	if (kind) q.set('kind', kind);
	q.set('weak', view === 'weak' ? 'true' : 'false');
	return q.toString();
}

/** The statuses of the rows of an apply, in the order of its report filter. */
export const REPORT_STATUSES: readonly FillItemStatus[] = ['written', 'skipped', 'error', 'not_selected', 'pending'];

/** What the list of a fill job shows: a dry run's missing items or weak matches, or the rows of an apply (its report). */
export type ReviewView = FillView | 'report';

export interface ReviewParams {
	offset: number;
	limit?: number;
	view: ReviewView;
	kind?: FillKind | '';
	/** The report only: one status. */
	status?: string;
	folder?: string;
	q?: string;
	sort?: FillSort | '';
	order?: 'asc' | 'desc';
}

/** The filters of the list, without paging: what "select all" and "select none" act on. */
function reviewFilters(p: ReviewParams): Record<string, string> {
	const out: Record<string, string> = {};
	if (p.kind) out.kind = p.kind;
	if (p.view === 'report') {
		if (p.status) out.status = p.status;
	} else out.weak = p.view === 'weak' ? 'true' : 'false';
	if (p.folder) out.folder = p.folder;
	const q = (p.q ?? '').trim();
	if (q) out.q = q;
	return out;
}

/** GET /jobs/{id}/missing: the page, its filters and its order. */
export function reviewQuery(p: ReviewParams): string {
	const q = new URLSearchParams({ offset: String(Math.max(0, p.offset)), limit: String(p.limit ?? MISSING_PAGE), ...reviewFilters(p) });
	if (p.sort) {
		q.set('sort', p.sort);
		q.set('order', p.order ?? 'asc');
	}
	return q.toString();
}

/** PUT /jobs/{id}/missing/selection for every row of the current filter. */
export function selectionBody(selected: boolean, p: ReviewParams): FillSelectionInput {
	const f = reviewFilters(p);
	const body: FillSelectionInput = { selected };
	if (f.kind) body.kind = f.kind as FillKind;
	if (f.weak) body.weak = f.weak === 'true';
	if (f.status) body.status = f.status;
	if (f.folder) body.folder = f.folder;
	if (f.q) body.q = f.q;
	return body;
}

/** A click on a column header: the same column turns its order, another one starts on its natural order (newest, largest first). */
export function nextSort(current: { sort: FillSort | ''; order: 'asc' | 'desc' }, key: FillSort): { sort: FillSort; order: 'asc' | 'desc' } {
	if (current.sort === key) return { sort: key, order: current.order === 'asc' ? 'desc' : 'asc' };
	return { sort: key, order: key === 'date' || key === 'size' || key === 'attachments' ? 'desc' : 'asc' };
}

/** A finished dry run: its rows can be ticked and unticked. */
export function canReview(job: Pick<Job, 'mode' | 'status' | 'fill'> | null | undefined): boolean {
	return !!job && job.mode === 'fill' && !!job.fill?.dry_run && (job.status === 'done' || job.status === 'done_with_errors');
}

/** The apply of a reviewed dry run: something ticked, and a complete comparison. */
export function canApplySelected(job: Pick<Job, 'mode' | 'status' | 'fill'> | null | undefined, selected: number): boolean {
	return canReview(job) && !job?.fill?.incomplete?.length && selected > 0;
}

/** POST /jobs/{id}/fill-apply: where the items go, chosen in the confirmation. */
export function applyBody(into: FillInto, folder: string): FillApplyInput {
	return into === 'recovered' ? { into, recovered_folder: cleanFolder(folder) } : { into };
}
