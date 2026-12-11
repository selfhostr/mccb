<script lang="ts">
	/**
	 * What a fill job found: counters per kind (live, from the job), why the present items were recognised, the
	 * folders, the list of the missing items (paged from the server, with its CSV), and for a finished dry run the
	 * button that adds them, after a confirmation that says where they go.
	 * A finished dry run is reviewed before writing: the list is searched, sorted, filtered by folder, each row can be
	 * previewed, and ticked or not (the missing rows start ticked, the weak matches not: ticking one adds it anyway).
	 * Only the ticked rows are written. An apply lists the same rows with what became of them.
	 */
	import ArrowDown from '@lucide/svelte/icons/arrow-down';
	import ArrowUp from '@lucide/svelte/icons/arrow-up';
	import Download from '@lucide/svelte/icons/download';
	import Eye from '@lucide/svelte/icons/eye';
	import ListPlus from '@lucide/svelte/icons/list-plus';
	import ShieldCheck from '@lucide/svelte/icons/shield-check';
	import { m } from '#lib/paraglide/messages.js';
	import { errorText, get, put } from '../../lib/api/client.ts';
	import type { FillItem, FillItemStatus, FillItems, FillKind, FillSelection, FillSort, Job } from '../../lib/api/types.ts';
	import { fmtAbsolute, fmtBytes, fmtNum, toDate } from '../../lib/format.ts';
	import { isActive } from '../../lib/logic/accounts.ts';
	import { canApplySelected, canReview, csvHref, fillFile, fillFolders, fillRows, fillTotals, type FillView, incompleteFolders, MISSING_PAGE, nextSort, presentBy, recoveredFolderOf, REPORT_STATUSES, reviewQuery, type ReviewParams, selectionBody } from '../../lib/logic/fill.ts';
	import { rowHref } from '../../lib/logic/routes.ts';
	import { prefs } from '../../lib/prefs.svelte.ts';
	import { router } from '../../lib/router.svelte.ts';
	import { data } from '../../lib/stores/data.svelte.ts';
	import Button from '../../lib/ui/Button.svelte';
	import IconButton from '../../lib/ui/IconButton.svelte';
	import Disclosure from '../../lib/ui/Disclosure.svelte';
	import ErrorNotice from '../../lib/ui/ErrorNotice.svelte';
	import Notice from '../../lib/ui/Notice.svelte';
	import { toast } from '../../lib/ui/toast.svelte.ts';
	import FillApplyDialog from './FillApplyDialog.svelte';
	import FillPreviewDialog from './FillPreviewDialog.svelte';

	let { job }: { job: Job } = $props();

	const fill = $derived(job.fill ?? null);
	const rows = $derived(fillRows(fill));
	const totals = $derived(fillTotals(fill));
	const reasons = $derived(presentBy(totals));
	const folders = $derived(fillFolders(fill));
	const dry = $derived(fill?.dry_run !== false);
	const recovered = $derived(recoveredFolderOf(fill));
	// Another file than the mailbox's own source: its name, from the job or from the list of files.
	const file = $derived.by(() => {
		const f = fillFile(fill);
		return f ? prefs.file(f.filename || data.psts.get(f.id)?.filename || `#${f.id}`) : null;
	});
	const active = $derived(isActive(job));
	const incomplete = $derived(incompleteFolders(fill));
	const weakCount = $derived((totals.by?.headers ?? 0) + (totals.by?.content ?? 0));

	let kind = $state<FillKind | ''>('');
	let view = $state<FillView>('missing');
	let offset = $state(0);
	let page = $state.raw<FillItems | null>(null);
	let loadError = $state<string | null>(null);
	let confirming = $state(false);
	let q = $state('');
	let search = $state('');
	let folder = $state('');
	let status = $state('');
	let sort = $state<FillSort | ''>('');
	let order = $state<'asc' | 'desc'>('asc');
	let selection = $state.raw<FillSelection | null>(null);
	let selectError = $state<string | null>(null);
	let previewing = $state.raw<FillItem | null>(null);

	// A finished dry run is reviewed (rows ticked or not); an apply shows its rows and what became of them.
	const review = $derived(canReview(job));
	const report = $derived(!dry);
	const params = $derived<ReviewParams>({ offset, view: report ? 'report' : view, kind, status: report ? status : '', folder, q, sort, order });
	const selected = $derived(selection?.selected ?? page?.selected ?? 0);
	const folderNames = $derived([...new Set((fill?.folders ?? []).filter((f) => f.missing > 0 || view === 'weak' || report).map((f) => f.folder))].sort((a, b) => a.localeCompare(b)));

	const KIND = $derived<Record<FillKind, string>>({ mail: m.migrations_row_content_mail(), calendar: m.migrations_row_content_calendar(), contacts: m.migrations_row_content_contacts() });
	const REASON = $derived<Record<string, string>>({
		migrated: m.jobs_fill_by_migrated(),
		import_id: m.jobs_fill_by_import_id(),
		message_id: m.jobs_fill_by_message_id(),
		headers: m.jobs_fill_by_headers(),
		uid: m.jobs_fill_by_uid(),
		resource: m.jobs_fill_by_resource(),
		content: m.jobs_fill_by_content()
	});
	const STATUS = $derived<Record<FillItemStatus, string>>({
		missing: m.jobs_fill_status_missing(),
		written: m.jobs_fill_status_written(),
		error: m.jobs_fill_status_error(),
		pending: m.jobs_fill_status_pending(),
		inflight: m.jobs_fill_status_inflight(),
		skipped: m.jobs_fill_status_skipped(),
		present_by_headers: m.jobs_fill_status_present_by_headers(),
		present_by_content: m.jobs_fill_status_present_by_content(),
		not_selected: m.jobs_fill_status_not_selected()
	});
	const statusText = (s: string) => STATUS[s as FillItemStatus] ?? s;
	const TONE: Record<string, string> = { written: 'text-signal-ink', error: 'text-warning-ink', missing: 'text-advisory-ink' };
	const count = (n: number | null | undefined) => fmtNum(n ?? 0);
	const when = (ts: number | null) => (ts != null ? fmtAbsolute(toDate(ts)) : '-');

	async function load() {
		loadError = null;
		try {
			page = await get<FillItems>(`/jobs/${job.id}/missing?${reviewQuery(params)}`);
			if (page.selected != null) selection = { selected: page.selected, selected_bytes: page.selected_bytes ?? 0, selected_forced: page.selected_forced ?? 0 };
		} catch (e) {
			loadError = errorText(e);
		}
	}

	/** Search on Enter or on leaving the field: one request, not one per key. */
	function runSearch(e?: SubmitEvent) {
		e?.preventDefault();
		if (search.trim() === q) return;
		q = search.trim();
		offset = 0;
	}

	function sortBy(key: FillSort) {
		const next = nextSort({ sort, order }, key);
		sort = next.sort;
		order = next.order;
		offset = 0;
	}

	/** Ticks or unticks rows: some by id, or every row of the current filter. */
	async function choose(value: boolean, ids?: number[]) {
		selectError = null;
		try {
			selection = await put<FillSelection>(`/jobs/${job.id}/missing/selection`, ids ? { selected: value, ids } : selectionBody(value, params));
			await load();
		} catch (e) {
			selectError = errorText(e);
		}
	}

	// Again when the job moves on (a dry run records its list as it compares), or a filter, the order or the page changes.
	$effect(() => {
		void job.status;
		void totals.missing;
		void totals.written;
		void params;
		void load();
	});

	function applied(created: Job) {
		confirming = false;
		data.upsertJob(created);
		toast(m.jobs_fill_apply_done(), 'signal');
		router.go(rowHref(router.search, created.account_id, created.id));
	}

	const last = $derived(page ? Math.min(page.total, offset + page.items.length) : 0);
</script>

{#if fill}
	<section class="flex flex-col gap-3" data-testid="fill-result" aria-labelledby={`fill-title-${job.id}`}>
		<h3 id={`fill-title-${job.id}`} class="m-0 text-sm font-semibold">{m.jobs_fill_title()}</h3>
		<p class="m-0 flex items-center gap-2 text-xs text-ink-2" data-testid="fill-safety">
			<span class="text-signal-ink"><ShieldCheck size={14} aria-hidden="true" /></span>
			{dry ? m.jobs_fill_dry_note() : m.jobs_fill_apply_note()}
		</p>
		<ul class="m-0 flex list-none flex-wrap gap-x-3 gap-y-1 p-0 text-xs text-ink-2" data-testid="fill-options">
			{#if file}<li class="font-medium text-ink" data-testid="fill-file">{m.jobs_fill_opt_file({ file })}</li>{/if}
			<li>{fill.options.scope === 'folder' ? m.jobs_fill_opt_scope_folder() : m.jobs_fill_opt_scope_mailbox()}</li>
			{#if fill.options.after}<li class="font-mono">{m.jobs_fill_opt_after({ date: fill.options.after })}</li>{/if}
			{#if fill.options.before}<li class="font-mono">{m.jobs_fill_opt_before({ date: fill.options.before })}</li>{/if}
			{#if recovered}<li>{m.jobs_fill_opt_into_recovered({ folder: recovered })}</li>{/if}
		</ul>

		{#if rows.length}
			<div class="overflow-x-auto">
				<table class="w-full text-xs" data-testid="fill-counts">
					<thead>
						<tr class="text-left text-ink-2">
							<th class="py-1 pr-2 font-medium">{m.jobs_report_type()}</th>
							<th class="py-1 pr-2 text-right font-medium">{m.jobs_fill_col_source()}</th>
							<th class="py-1 pr-2 text-right font-medium">{m.jobs_fill_col_present()}</th>
							<th class="py-1 pr-2 text-right font-medium">{m.jobs_fill_col_missing()}</th>
							<th class="py-1 pr-2 text-right font-medium">{m.jobs_fill_col_filtered()}</th>
							<th class="py-1 pr-2 text-right font-medium" title={m.jobs_fill_col_skipped_hint()}>{m.jobs_fill_col_skipped()}</th>
							<th class="py-1 pr-2 text-right font-medium">{m.jobs_fill_col_unreadable()}</th>
							{#if !dry}
								<th class="py-1 pr-2 text-right font-medium">{m.jobs_fill_col_written()}</th>
								<th class="py-1 pr-2 text-right font-medium" title={m.jobs_fill_col_present_at_write_hint()}>{m.jobs_fill_col_present_at_write()}</th>
								<th class="py-1 text-right font-medium">{m.jobs_report_errors()}</th>
								{#if fill.selection}<th class="py-1 pl-2 text-right font-medium">{m.jobs_fill_col_not_selected()}</th>{/if}
							{/if}
						</tr>
					</thead>
					<tbody class="font-mono">
						{#each rows as row (row.kind)}
							<tr class="border-t border-line" data-testid={`fill-row-${row.kind}`}>
								<td class="py-1 pr-2 font-sans">{KIND[row.kind]}</td>
								<td class="py-1 pr-2 text-right">{count(row.source)}</td>
								<td class="py-1 pr-2 text-right">{count(row.present)}</td>
								<td class={`py-1 pr-2 text-right ${row.missing ? 'font-semibold text-advisory-ink' : ''}`}>{count(row.missing)}</td>
								<td class="py-1 pr-2 text-right">{count(row.filtered)}</td>
								<td class="py-1 pr-2 text-right">{count(row.skipped)}</td>
								<td class={`py-1 pr-2 text-right ${row.unreadable ? 'text-warning-ink' : ''}`}>{count(row.unreadable)}</td>
								{#if !dry}
									<td class="py-1 pr-2 text-right">{count(row.written)}</td>
									<td class="py-1 pr-2 text-right">{count(row.present_at_write)}</td>
									<td class={`py-1 text-right ${row.errors ? 'text-warning-ink' : ''}`}>{count(row.errors)}</td>
									{#if fill.selection}<td class="py-1 pl-2 text-right">{count(row.not_selected)}</td>{/if}
								{/if}
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{:else if active}
			<p class="m-0 text-xs text-ink-2">{m.jobs_fill_waiting()}</p>
		{/if}

		{#each Object.entries(fill.target_folders ?? {}) as [k, t] (k)}
			{#if t}<p class="m-0 text-xs text-ink-3" data-testid="fill-target-listed">{KIND[k as FillKind] ?? k}: {m.jobs_fill_target_listed({ items: count(t.items), folders: count(t.folders) })}</p>{/if}
		{/each}

		{#if reasons.length}
			<div class="flex flex-col gap-1 text-xs" data-testid="fill-reasons">
				<p class="m-0 text-ink-2">{m.jobs_fill_by_title()}</p>
				<ul class="m-0 flex list-none flex-wrap gap-x-3 gap-y-1 p-0">
					{#each reasons as r (r.reason)}
						<li>{m.jobs_fill_by_line({ reason: REASON[r.reason] ?? r.reason, count: count(r.count) })}</li>
					{/each}
				</ul>
			</div>
		{/if}

		{#if incomplete.length}
			<div data-testid="fill-incomplete">
				<Notice>
					<p class="m-0 text-xs font-semibold">{m.jobs_fill_incomplete_title()}</p>
					<p class="m-0 text-xs">{m.jobs_fill_incomplete_text({ folders: incomplete.map((f) => prefs.text(f)).join(', ') })}</p>
				</Notice>
			</div>
		{/if}

		{#each fill.notes ?? [] as note, i (i)}
			<Notice><p class="m-0 text-xs">{prefs.text(note)}</p></Notice>
		{/each}

		{#if fill.selection}
			<p class="m-0 text-xs text-ink-2" data-testid="fill-selection-note">{m.jobs_fill_selection_note({ count: count(fill.selection.items), forced: count(fill.selection.forced) })}</p>
		{/if}
		{#if canApplySelected(job, selected)}
			<div>
				<Button variant="primary" icon={ListPlus} onclick={() => (confirming = true)} data-testid="fill-apply">{m.jobs_fill_apply_selected({ count: count(selected) })}</Button>
			</div>
		{/if}

		{#if folders.length}
			<Disclosure title={m.jobs_fill_folders()} data-testid="fill-folders">
				<div class="overflow-x-auto">
					<table class="w-full text-xs">
						<thead>
							<tr class="text-left text-ink-2">
								<th class="py-1 pr-2 font-medium">{m.jobs_fill_col_folder()}</th>
								<th class="py-1 pr-2 font-medium">{m.jobs_fill_col_target()}</th>
								<th class="py-1 pr-2 text-right font-medium">{m.jobs_fill_col_source()}</th>
								<th class="py-1 pr-2 text-right font-medium">{m.jobs_fill_col_present()}</th>
								<th class="py-1 text-right font-medium">{m.jobs_fill_col_missing()}</th>
							</tr>
						</thead>
						<tbody>
							{#each folders as f, i (i)}
								<tr class="border-t border-line" data-testid="fill-folder">
									<td class="py-1 pr-2 font-mono break-all">{prefs.text(f.folder)}</td>
									<td class="py-1 pr-2 font-mono break-all text-ink-2">{prefs.text(f.target) || '-'}</td>
									<td class="py-1 pr-2 text-right font-mono">{count(f.source)}</td>
									<td class="py-1 pr-2 text-right font-mono">{count(f.present)}</td>
									<td class={`py-1 text-right font-mono ${f.missing ? 'font-semibold text-advisory-ink' : ''}`}>{count(f.missing)}</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			</Disclosure>
		{/if}

		<div class="flex flex-col gap-2" data-testid="fill-missing">
			<div class="flex flex-wrap items-center justify-between gap-2">
				<h4 class="m-0 text-sm font-semibold">
					{report ? m.jobs_fill_report_title({ count: count(page?.total ?? 0) }) : view === 'weak' ? m.jobs_fill_weak_title({ count: count(page?.total ?? weakCount) }) : m.jobs_fill_missing_title({ count: count(page?.total ?? totals.missing) })}
				</h4>
				<Button icon={Download} href={csvHref(job.id)} download={`missing-items-job-${job.id}.csv`} data-testid="fill-csv">{m.jobs_fill_csv()}</Button>
			</div>
			{#if !report}<p class="m-0 text-xs text-ink-2">{view === 'weak' ? m.jobs_fill_weak_hint() : review ? m.jobs_fill_review_hint() : m.jobs_fill_missing_hint()}</p>{/if}
			<div class="flex flex-wrap items-center gap-2">
				<form class="flex min-w-0 flex-1 basis-48" role="search" onsubmit={runSearch}>
					<input class="input w-full" type="search" aria-label={m.jobs_fill_search()} placeholder={m.jobs_fill_search()} bind:value={search} onblur={() => runSearch()} data-testid="fill-search" />
				</form>
				{#if report}
					<select class="input w-auto" aria-label={m.jobs_fill_col_status()} bind:value={status} onchange={() => (offset = 0)} data-testid="fill-status">
						<option value="">{m.jobs_fill_status_all()}</option>
						{#each REPORT_STATUSES as st (st)}<option value={st}>{statusText(st)}</option>{/each}
					</select>
				{:else}
					<select class="input w-auto" aria-label={m.jobs_fill_view_label()} bind:value={view} onchange={() => (offset = 0)} data-testid="fill-view">
						<option value="missing">{m.jobs_fill_view_missing()}</option>
						<option value="weak">{m.jobs_fill_view_weak()}</option>
					</select>
				{/if}
				<select class="input w-auto" aria-label={m.jobs_fill_kind_label()} bind:value={kind} onchange={() => (offset = 0)} data-testid="fill-kind">
					<option value="">{m.jobs_fill_kind_all()}</option>
					{#each rows as row (row.kind)}<option value={row.kind}>{KIND[row.kind]}</option>{/each}
				</select>
				{#if folderNames.length}
					<select class="input w-auto max-w-56" aria-label={m.jobs_fill_folder_label()} bind:value={folder} onchange={() => (offset = 0)} data-testid="fill-folder-filter">
						<option value="">{m.jobs_fill_folder_all()}</option>
						{#each folderNames as f (f)}<option value={f}>{prefs.text(f)}</option>{/each}
					</select>
				{/if}
			</div>
			{#if review}
				<div class="flex flex-wrap items-center gap-2" data-testid="fill-selection">
					<span class="font-mono text-xs font-medium" data-testid="fill-selected">{m.jobs_fill_selected({ count: count(selected), size: fmtBytes(selection?.selected_bytes ?? 0) })}</span>
					{#if selection?.selected_forced}<span class="text-xs text-ink-2" data-testid="fill-forced">{m.jobs_fill_forced({ count: count(selection.selected_forced) })}</span>{/if}
					<span class="flex-1"></span>
					<Button variant="ghost" disabled={!page?.total} onclick={() => choose(true)} data-testid="fill-select-all">{folder ? m.jobs_fill_select_folder() : m.jobs_fill_select_all()}</Button>
					<Button variant="ghost" disabled={!page?.total} onclick={() => choose(false)} data-testid="fill-select-none">{folder ? m.jobs_fill_unselect_folder() : m.jobs_fill_select_none()}</Button>
				</div>
				{#if selectError}<ErrorNotice title={m.jobs_fill_select_failed()} message={selectError} />{/if}
			{/if}
			{#snippet head(key: FillSort, label: string, cls = '')}
				<th class={`py-1 pr-2 font-medium ${cls}`} aria-sort={sort === key ? (order === 'asc' ? 'ascending' : 'descending') : undefined}>
					<button type="button" class="inline-flex min-h-10 items-center gap-1 text-left hover:text-ink" onclick={() => sortBy(key)} data-testid={`fill-sort-${key}`}>
						{label}
						{#if sort === key}{#if order === 'asc'}<ArrowUp size={12} aria-hidden="true" />{:else}<ArrowDown size={12} aria-hidden="true" />{/if}{/if}
					</button>
				</th>
			{/snippet}
			{#if loadError}
				<ErrorNotice title={m.jobs_fill_load_failed()} message={loadError} onretry={load} />
			{:else if page && !page.total && !active}
				<p class="m-0 text-xs text-ink-2" data-testid="fill-none">{q || folder || status ? m.jobs_fill_no_match() : view === 'weak' && !report ? m.jobs_fill_weak_none() : m.jobs_fill_missing_none()}</p>
			{:else if page && page.items.length}
				<div class="overflow-x-auto">
					<table class="w-full text-xs" data-testid="fill-items">
						<thead>
							<tr class="text-left text-ink-2">
								{#if review}<th class="w-8 py-1 pr-2 font-medium"><span class="sr-only">{view === 'weak' ? m.jobs_fill_col_force() : m.jobs_fill_col_add()}</span></th>{/if}
								{@render head('date', m.jobs_fill_col_date())}
								{@render head('sender', m.jobs_fill_col_from())}
								{@render head('recipients', m.jobs_fill_col_to())}
								{@render head('subject', m.jobs_fill_col_subject())}
								{@render head('folder', m.jobs_fill_col_folder())}
								{@render head('size', m.jobs_fill_col_size(), 'text-right')}
								{@render head('attachments', m.jobs_fill_col_attachments(), 'text-right')}
								<th class="py-1 pr-2 font-medium">{m.jobs_fill_col_status()}</th>
								<th class="py-1 font-medium"><span class="sr-only">{m.jobs_fill_preview()}</span></th>
							</tr>
						</thead>
						<tbody>
							{#each page.items as item (item.id ?? item.item_key)}
								<tr class="border-t border-line align-top" data-testid="fill-item" data-selected={item.selected ? 'true' : 'false'}>
									{#if review}
										<td class="py-1 pr-2">
											<span class="check"><input type="checkbox" checked={!!item.selected} aria-label={view === 'weak' ? m.jobs_fill_force_row({ subject: prefs.text(item.subject) || '-' }) : m.jobs_fill_add_row({ subject: prefs.text(item.subject) || '-' })} onchange={(e) => choose(e.currentTarget.checked, [item.id])} data-testid="fill-tick" /></span>
										</td>
									{/if}
									<td class="py-1 pr-2 font-mono whitespace-nowrap text-ink-2">{when(item.date)}</td>
									<td class="max-w-40 truncate py-1 pr-2" title={prefs.email(item.sender)}>{prefs.email(item.sender) || '-'}</td>
									<td class="max-w-40 truncate py-1 pr-2" title={prefs.email(item.recipients ?? '')}>{prefs.email(item.recipients ?? '') || '-'}</td>
									<td class="py-1 pr-2 break-words">{prefs.text(item.subject) || '-'}</td>
									<td class="py-1 pr-2 font-mono break-all text-ink-2">{prefs.text(item.folder)}</td>
									<td class="py-1 pr-2 text-right font-mono whitespace-nowrap">{item.size != null ? fmtBytes(item.size) : '-'}</td>
									<td class="py-1 pr-2 text-right font-mono">{item.attachments ?? '-'}</td>
									<td class={`py-1 pr-2 whitespace-nowrap ${TONE[item.status] ?? 'text-ink-2'}`} title={item.error ? prefs.text(item.error) : undefined}>
										{statusText(item.status)}{#if item.forced}<span class="block text-ink-3">{m.jobs_fill_forced_row()}</span>{/if}
									</td>
									<td class="py-1">
										{#if item.id != null}<IconButton icon={Eye} label={m.jobs_fill_preview_row({ subject: prefs.text(item.subject) || '-' })} onclick={() => (previewing = item)} data-testid="fill-preview-open" />{/if}
									</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
				{#if page.total > MISSING_PAGE}
					<div class="flex flex-wrap items-center justify-between gap-2 text-xs">
						<span class="font-mono text-ink-2" data-testid="fill-page">{m.jobs_fill_page({ from: count(offset + 1), to: count(last), total: count(page.total) })}</span>
						<div class="flex gap-2">
							<Button variant="ghost" disabled={offset === 0} onclick={() => (offset = Math.max(0, offset - MISSING_PAGE))} data-testid="fill-prev">{m.jobs_fill_prev()}</Button>
							<Button variant="ghost" disabled={last >= page.total} onclick={() => (offset += MISSING_PAGE)} data-testid="fill-next">{m.jobs_fill_next()}</Button>
						</div>
					</div>
				{/if}
			{/if}
		</div>
	</section>
{/if}

{#if confirming}
	<FillApplyDialog {job} onapplied={applied} onclose={() => (confirming = false)} />
{/if}
{#if previewing}
	<FillPreviewDialog jobId={job.id} item={previewing} onclose={() => (previewing = null)} />
{/if}
