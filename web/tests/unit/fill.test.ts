import { describe, expect, it } from 'vitest';
import type { FillCounters, FillState, Job } from '../../src/lib/api/types.ts';
import {
	canApplyFill,
	cleanFolder,
	csvHref,
	defaultRecoveredName,
	emptyForm,
	fillBody,
	fillFolders,
	fillPhases,
	fillRows,
	fillTotals,
	formProblem,
	incompleteFolders,
	isFill,
	missingQuery,
	presentBy,
	recoveredFolderOf,
	validDay
} from '../../src/lib/logic/fill.ts';

const NOW = new Date('2026-12-11T09:30:00Z');

const counters = (over: Partial<FillCounters> = {}): FillCounters => ({
	source: 10,
	present: 8,
	missing: 2,
	filtered: 0,
	unreadable: 0,
	written: 0,
	errors: 0,
	by: { message_id: 7, headers: 1 },
	...over
});

const state = (over: Partial<FillState> = {}): FillState => ({
	options: { scope: 'mailbox', into: 'original', recovered_folder: null, before: null, after: null, tolerance: 5 },
	dry_run: true,
	kinds: { contacts: counters({ source: 3, present: 3, missing: 0, by: { uid: 3 } }), mail: counters() },
	folders: [
		{ kind: 'mail', folder: 'Sent', target: 'Sent Items', source: 4, present: 4, missing: 0, filtered: 0, unreadable: 0 },
		{ kind: 'mail', folder: 'Inbox', target: 'INBOX', source: 6, present: 4, missing: 2, filtered: 0, unreadable: 0 }
	],
	...over
});

const job = (over: Partial<Job> = {}) => ({ mode: 'fill', status: 'done', fill: state(), ...over }) as Job;

describe('fill missing: the form', () => {
	it('defaults to a dry run over the whole mailbox into the mapped folders', () => {
		const form = emptyForm(NOW);
		expect(form).toEqual({ scope: 'mailbox', into: 'original', recoveredFolder: 'Recovered items 2026-12-11', before: '', after: '' });
		expect(fillBody([3, 4], form)).toEqual({ account_ids: [3, 4], mode: 'fill', dry_run: true, fill: { scope: 'mailbox', into: 'original' } });
	});

	it('sends the dates and the separate folder only when asked', () => {
		const form = { ...emptyForm(NOW), into: 'recovered' as const, recoveredFolder: '  Old / mail  ', before: '2026-11-02', after: '2020-01-01', scope: 'folder' as const };
		expect(fillBody([1], form, false)).toEqual({
			account_ids: [1],
			mode: 'fill',
			dry_run: false,
			fill: { scope: 'folder', into: 'recovered', recovered_folder: 'Old mail', before: '2026-11-02', after: '2020-01-01' }
		});
	});

	it('names the separate folder after the day, in UTC', () => {
		expect(defaultRecoveredName(new Date('2026-01-31T23:59:00Z'))).toBe('Recovered items 2026-01-31');
	});

	it('checks the dates and the folder name', () => {
		expect(validDay('')).toBe(true);
		expect(validDay('2026-02-28')).toBe(true);
		expect(validDay('2026-02-30')).toBe(false);
		expect(validDay('26-02-01')).toBe(false);
		const base = emptyForm(NOW);
		expect(formProblem(base)).toBeNull();
		expect(formProblem({ ...base, before: '2026-13-01' })).toBe('bad_before');
		expect(formProblem({ ...base, after: 'yesterday' })).toBe('bad_after');
		expect(formProblem({ ...base, after: '2026-05-01', before: '2026-05-01' })).toBe('order');
		expect(formProblem({ ...base, into: 'recovered', recoveredFolder: ' / ' })).toBe('folder_empty');
		expect(cleanFolder('a'.repeat(200))).toHaveLength(120);
	});
});

describe('fill missing: the result', () => {
	it('lists the kinds in a stable order and adds them up', () => {
		expect(fillRows(state()).map((r) => r.kind)).toEqual(['mail', 'contacts']);
		const t = fillTotals(state());
		expect(t.source).toBe(13);
		expect(t.missing).toBe(2);
		expect(t.by).toEqual({ message_id: 7, headers: 1, uid: 3 });
		expect(fillRows(null)).toEqual([]);
	});

	it('gives the reasons the known ones first, without zeros', () => {
		expect(presentBy({ by: { zz_other: 1, headers: 2, migrated: 4, uid: 0 } })).toEqual([
			{ reason: 'migrated', count: 4 },
			{ reason: 'headers', count: 2 },
			{ reason: 'zz_other', count: 1 }
		]);
	});

	it('shows the folders with missing items first', () => {
		expect(fillFolders(state()).map((f) => f.folder)).toEqual(['Inbox', 'Sent']);
	});

	it('offers the apply only for a finished dry run that found something', () => {
		expect(canApplyFill(job())).toBe(true);
		expect(canApplyFill(job({ status: 'running' }))).toBe(false);
		expect(canApplyFill(job({ fill: state({ dry_run: false }) }))).toBe(false);
		expect(canApplyFill(job({ mode: 'full' }))).toBe(false);
		expect(canApplyFill(job({ fill: state({ kinds: { mail: counters({ missing: 0 }) } }) }))).toBe(false);
	});

	it('knows the steps, the mode, the folder and the links', () => {
		expect(isFill(job())).toBe(true);
		expect(isFill({ mode: 'delta' })).toBe(false);
		expect(fillPhases(job())).toEqual(['precheck', 'index', 'compare']);
		expect(fillPhases(job({ fill: state({ dry_run: false }) }))).toContain('verify');
		expect(recoveredFolderOf(state())).toBeNull();
		expect(recoveredFolderOf(state({ options: { ...state().options, into: 'recovered', recovered_folder: 'Recovered items 2026-12-11' } }))).toBe('Recovered items 2026-12-11');
		expect(csvHref(7)).toBe('/api/jobs/7/missing.csv');
		expect(missingQuery(50, 'mail')).toBe('offset=50&limit=50&kind=mail&weak=false');
		expect(missingQuery(-3)).toBe('offset=0&limit=50&weak=false');
		expect(missingQuery(0, '', 50, 'weak')).toBe('offset=0&limit=50&weak=true');
	});

	it('does not offer the apply of an incomplete comparison, and says which folders', () => {
		const incomplete = state({ incomplete: [{ kind: 'mail', folder: 'Archive', error: 'refused' }] });
		expect(canApplyFill(job({ fill: incomplete }))).toBe(false);
		expect(incompleteFolders(incomplete)).toEqual(['Archive']);
		expect(incompleteFolders(state())).toEqual([]);
	});

	it('adds up the items left out and those found when written', () => {
		const t = fillTotals(state({ kinds: { mail: counters({ skipped: 2, present_at_write: 1 }), contacts: counters({ skipped: 1 }) } }));
		expect(t.skipped).toBe(3);
		expect(t.present_at_write).toBe(1);
	});
});
