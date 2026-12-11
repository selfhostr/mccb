<script lang="ts">
	/**
	 * Fill missing: the options, then a dry run per mailbox. The dry run is a job (the source may be a PST, read only
	 * in a job's process): the dialog says which mailboxes started one and why the others did not. The list of the
	 * missing items, and the button that adds them, are in the panel of each job.
	 * For one mailbox, the comparison can read another valid file instead of its own source (a PST and an OST of the
	 * same mailbox): the mailbox keeps its own file, the job says which one it compared.
	 */
	import CircleAlert from '@lucide/svelte/icons/circle-alert';
	import CircleCheck from '@lucide/svelte/icons/circle-check';
	import ScanSearch from '@lucide/svelte/icons/scan-search';
	import ShieldCheck from '@lucide/svelte/icons/shield-check';
	import TriangleAlert from '@lucide/svelte/icons/triangle-alert';
	import { untrack } from 'svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { errorText, post } from '../../lib/api/client.ts';
	import type { FillAccount, FillBlockCode, FillRun } from '../../lib/api/types.ts';
	import { fmtNum } from '../../lib/format.ts';
	import { otherFiles } from '../../lib/logic/destination.ts';
	import { emptyForm, type FillForm, fillBody, formProblem, RECOVERED_MAX } from '../../lib/logic/fill.ts';
	import { startedJobs } from '../../lib/logic/mirror.ts';
	import { rowHref } from '../../lib/logic/routes.ts';
	import { prefs } from '../../lib/prefs.svelte.ts';
	import { router } from '../../lib/router.svelte.ts';
	import { data } from '../../lib/stores/data.svelte.ts';
	import Button from '../../lib/ui/Button.svelte';
	import Dialog from '../../lib/ui/Dialog.svelte';
	import ErrorNotice from '../../lib/ui/ErrorNotice.svelte';
	import Field from '../../lib/ui/Field.svelte';
	import Notice from '../../lib/ui/Notice.svelte';
	import Plate from '../../lib/ui/Plate.svelte';
	import { toast } from '../../lib/ui/toast.svelte.ts';

	interface Props {
		ids: number[];
		/** Opened to compare with another file: the first one is picked. */
		withFile?: boolean;
		onclose: () => void;
	}

	let { ids, withFile = false, onclose }: Props = $props();

	/** One mailbox: the valid files it can be compared with, besides its own source. */
	const files = $derived(ids.length === 1 ? otherFiles(data.psts.values(), data.accounts.get(ids[0])?.pst_id) : []);
	let fileChoice = $state(untrack(() => (withFile && files[0] ? String(files[0].id) : '')));
	const pstId = $derived(fileChoice && files.some((f) => String(f.id) === fileChoice) ? Number(fileChoice) : null);

	let form = $state<FillForm>(emptyForm());
	let busy = $state(false);
	let error = $state<string | null>(null);
	let answered = $state.raw<FillAccount[] | null>(null);

	const problem = $derived(formProblem(form));
	const PROBLEM = $derived({ bad_before: m.migrations_fill_error_before(), bad_after: m.migrations_fill_error_after(), order: m.migrations_fill_error_order(), folder_empty: m.migrations_fill_error_folder() });
	const BLOCK = $derived<Record<FillBlockCode, string>>({
		unknown_account: m.migrations_fill_block_unknown_account(),
		job_active: m.migrations_fill_block_job_active(),
		no_index: m.migrations_fill_block_no_index(),
		source_problem: m.migrations_fill_block_source_problem(),
		no_kind: m.migrations_fill_block_no_kind()
	});
	const blockText = (code: string) => (code in BLOCK ? BLOCK[code as FillBlockCode] : null);
	const email = (a: FillAccount) => prefs.email(a.email || data.accounts.get(a.account_id)?.email || `#${a.account_id}`);

	async function compare() {
		if (problem) return;
		busy = true;
		error = null;
		try {
			const answer = await post<FillRun>('/runs', fillBody(ids, form, true, pstId));
			const jobs = startedJobs(answer.jobs ?? []);
			for (const job of jobs) data.upsertJob(job);
			answered = answer.accounts ?? [];
			if (jobs.length) toast(m.migrations_fill_started({ count: fmtNum(jobs.length) }), 'signal');
		} catch (e) {
			error = errorText(e);
		} finally {
			busy = false;
		}
	}

	function openJob(a: FillAccount) {
		if (a.job_id == null) return;
		onclose();
		router.go(rowHref(router.search, a.account_id, a.job_id));
	}
</script>

<Dialog title={m.migrations_fill_title()} {onclose} wide>
	<div class="flex flex-col gap-4" data-testid="fill-dialog">
		<p class="m-0 text-ink-2">{m.migrations_fill_intro()}</p>
		<p class="m-0 flex items-center gap-2 text-ink-2">
			<span class="text-signal-ink"><ShieldCheck size={16} aria-hidden="true" /></span>
			{m.migrations_fill_dry_note()}
		</p>
		{#if ids.length > 1}<p class="m-0 font-medium">{m.migrations_fill_selected({ count: fmtNum(ids.length) })}</p>{/if}

		{#if !answered}
			{#if files.length}
				<Field label={m.migrations_fill_with_label()} hint={pstId != null ? m.migrations_fill_with_hint() : undefined}>
					<select class="input" bind:value={fileChoice} data-testid="fill-with">
						<option value="">{m.migrations_fill_with_own()}</option>
						{#each files as f (f.id)}<option value={String(f.id)}>{prefs.file(f.filename)}</option>{/each}
					</select>
				</Field>
			{/if}
			<fieldset class="m-0 flex flex-col gap-2 border-0 p-0">
				<legend class="mb-1 p-0 font-medium text-ink-2">{m.migrations_fill_scope_label()}</legend>
				<label class="flex min-h-10 items-start gap-2">
					<span class="check mt-0.5"><input type="radio" name="fill-scope" value="mailbox" bind:group={form.scope} data-testid="fill-scope-mailbox" /></span>
					<span><span class="block">{m.migrations_fill_scope_mailbox()}</span><small class="text-xs text-ink-3">{m.migrations_fill_scope_mailbox_hint()}</small></span>
				</label>
				<label class="flex min-h-10 items-start gap-2">
					<span class="check mt-0.5"><input type="radio" name="fill-scope" value="folder" bind:group={form.scope} data-testid="fill-scope-folder" /></span>
					<span><span class="block">{m.migrations_fill_scope_folder()}</span><small class="text-xs text-ink-3">{m.migrations_fill_scope_folder_hint()}</small></span>
				</label>
			</fieldset>

			<fieldset class="m-0 flex flex-col gap-2 border-0 p-0">
				<legend class="mb-1 p-0 font-medium text-ink-2">{m.migrations_fill_dates_label()}</legend>
				<div class="flex flex-wrap gap-3">
					<Field label={m.migrations_fill_after()} class="w-44">
						<input class="input font-mono" type="date" bind:value={form.after} data-testid="fill-after" />
					</Field>
					<Field label={m.migrations_fill_before()} class="w-44">
						<input class="input font-mono" type="date" bind:value={form.before} data-testid="fill-before" />
					</Field>
				</div>
				<small class="text-xs text-ink-3">{m.migrations_fill_dates_hint()}</small>
			</fieldset>

			<fieldset class="m-0 flex flex-col gap-2 border-0 p-0">
				<legend class="mb-1 p-0 font-medium text-ink-2">{m.migrations_fill_into_label()}</legend>
				<label class="flex min-h-10 items-center gap-2">
					<span class="check"><input type="radio" name="fill-into" value="original" bind:group={form.into} data-testid="fill-into-original" /></span>
					{m.migrations_fill_into_original()}
				</label>
				<label class="flex min-h-10 items-center gap-2">
					<span class="check"><input type="radio" name="fill-into" value="recovered" bind:group={form.into} data-testid="fill-into-recovered" /></span>
					<span><span class="block">{m.migrations_fill_into_recovered()}</span><small class="text-xs text-ink-3">{m.migrations_fill_into_recovered_undo()}</small></span>
				</label>
				{#if form.into === 'recovered'}
					<div class="ml-2 flex flex-col gap-1 border-l-2 border-line pl-5">
						<Field label={m.migrations_fill_folder_label()} hint={m.migrations_fill_into_recovered_hint()}>
							<input class="input font-mono" type="text" maxlength={RECOVERED_MAX} bind:value={form.recoveredFolder} data-testid="fill-folder" />
						</Field>
					</div>
				{/if}
			</fieldset>

			{#if problem}<p class="m-0 text-xs text-warning-ink" role="alert" data-testid="fill-problem">{PROBLEM[problem]}</p>{/if}
			{#if error}<ErrorNotice title={m.migrations_fill_compare_failed()} message={error} />{/if}
		{:else}
			<ul class="m-0 flex list-none flex-col p-0" data-testid="fill-accounts">
				{#each answered as a (a.account_id)}
					<li class="flex flex-col gap-2 border-b border-line py-2" data-testid={a.job_id != null ? 'fill-account-started' : 'fill-account-blocked'}>
						<div class="flex min-h-10 flex-wrap items-center gap-2">
							<span class="min-w-0 truncate font-mono text-xs font-medium">{email(a)}</span>
							<Plate tone={a.job_id != null ? 'signal' : 'warning'} icon={a.job_id != null ? CircleCheck : TriangleAlert} label={a.job_id != null ? m.migrations_fill_ready() : m.migrations_fill_blocked()} />
							{#if a.job_id != null}
								<Button variant="ghost" onclick={() => openJob(a)} data-testid="fill-open-job">{m.migrations_fill_open_job()}</Button>
							{/if}
						</div>
						{#each a.blocked ?? [] as block, b (b)}
							<div class="flex items-start gap-2 rounded-btn border border-warning/30 bg-warning-soft p-3 text-xs text-warning-ink" data-testid={`fill-block-${block.code}`}>
								<span class="mt-0.5"><CircleAlert size={14} aria-hidden="true" /></span>
								<div class="min-w-0">
									<p class="m-0 font-semibold">{blockText(block.code) ?? prefs.text(block.message)}</p>
									{#if blockText(block.code) && block.message}<p class="m-0 mt-1 font-mono break-words text-ink-2">{prefs.text(block.message)}</p>{/if}
								</div>
							</div>
						{/each}
						{#each a.notes ?? [] as note, n (n)}
							<Notice><p class="m-0 text-xs">{prefs.text(note.message)}</p></Notice>
						{/each}
					</li>
				{/each}
			</ul>
		{/if}
	</div>
	{#snippet actions()}
		{#if !answered}
			<Button variant="ghost" onclick={onclose}>{m.common_cancel()}</Button>
			<Button variant="primary" icon={ScanSearch} loading={busy} disabled={!!problem || !ids.length} reason={problem ? PROBLEM[problem] : undefined} onclick={compare} data-testid="fill-compare">{m.migrations_fill_compare()}</Button>
		{:else}
			<Button variant="primary" onclick={onclose} data-testid="fill-close">{m.common_close()}</Button>
		{/if}
	{/snippet}
</Dialog>
