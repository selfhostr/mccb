<script lang="ts">
	/**
	 * The step before writing: what the ticked rows of a dry run amount to (items, size), the mailbox they go to, and
	 * where in it. A separate folder is the default: undoing the apply is then deleting that one folder.
	 */
	import ListPlus from '@lucide/svelte/icons/list-plus';
	import ShieldCheck from '@lucide/svelte/icons/shield-check';
	import { untrack } from 'svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { errorText, get, post } from '../../lib/api/client.ts';
	import type { FillInto, FillSummary, Job } from '../../lib/api/types.ts';
	import { fmtBytes, fmtNum } from '../../lib/format.ts';
	import { applyBody, cleanFolder, defaultRecoveredName, RECOVERED_MAX } from '../../lib/logic/fill.ts';
	import { prefs } from '../../lib/prefs.svelte.ts';
	import Button from '../../lib/ui/Button.svelte';
	import Dialog from '../../lib/ui/Dialog.svelte';
	import ErrorNotice from '../../lib/ui/ErrorNotice.svelte';
	import Field from '../../lib/ui/Field.svelte';
	import Skeleton from '../../lib/ui/Skeleton.svelte';

	let { job, onapplied, onclose }: { job: Job; onapplied: (created: Job) => void; onclose: () => void } = $props();

	let summary = $state.raw<FillSummary | null>(null);
	let loadError = $state<string | null>(null);
	let error = $state<string | null>(null);
	let busy = $state(false);
	// What the dry run was asked, a separate folder when it said nothing else.
	let into = $state<FillInto>(untrack(() => job.fill?.options?.into ?? 'recovered'));
	let folder = $state(untrack(() => job.fill?.options?.recovered_folder || defaultRecoveredName()));

	async function load() {
		loadError = null;
		try {
			summary = await get<FillSummary>(`/jobs/${job.id}/missing/summary`);
		} catch (e) {
			loadError = errorText(e);
		}
	}
	void load();

	const destination = $derived.by(() => {
		const d = summary?.destination;
		if (!d) return '';
		const mailbox = prefs.email(d.mailbox);
		if (d.tenant) return m.jobs_fill_confirm_to_tenant({ name: prefs.text(d.tenant), mailbox });
		if (d.server) return m.jobs_fill_confirm_to_server({ name: prefs.text(d.server), mailbox });
		return m.jobs_fill_confirm_to_mailbox({ mailbox });
	});
	const folderOk = $derived(into === 'original' || !!cleanFolder(folder));

	async function apply() {
		if (!folderOk) return;
		busy = true;
		error = null;
		try {
			const created = await post<Job>(`/jobs/${job.id}/fill-apply`, applyBody(into, folder));
			onapplied(created);
		} catch (e) {
			error = errorText(e);
		} finally {
			busy = false;
		}
	}
</script>

<Dialog title={m.jobs_fill_apply_title()} {onclose} wide>
	<div class="flex flex-col gap-4" data-testid="fill-confirm">
		{#if loadError}
			<ErrorNotice title={m.jobs_fill_confirm_failed()} message={loadError} onretry={load} />
		{:else if !summary}
			<div class="flex flex-col gap-2" aria-busy="true"><Skeleton class="h-4 w-1/2" /><Skeleton class="h-4 w-2/3" /></div>
		{:else}
			<p class="m-0 font-medium" data-testid="fill-confirm-count">{m.jobs_fill_confirm_count({ count: fmtNum(summary.items), size: fmtBytes(summary.bytes) })}</p>
			{#if summary.forced}<p class="m-0 text-xs text-ink-2" data-testid="fill-confirm-forced">{m.jobs_fill_confirm_forced({ count: fmtNum(summary.forced) })}</p>{/if}
			<p class="m-0" data-testid="fill-confirm-destination">{destination}</p>
			{#if summary.pst}<p class="m-0 text-xs text-ink-2">{m.jobs_fill_opt_file({ file: prefs.file(summary.pst.filename) })}</p>{/if}
		{/if}

		<fieldset class="m-0 flex flex-col gap-2 border-0 p-0">
			<legend class="mb-1 p-0 font-medium text-ink-2">{m.migrations_fill_into_label()}</legend>
			<label class="flex min-h-10 items-start gap-2">
				<span class="check mt-0.5"><input type="radio" name="confirm-into" value="recovered" bind:group={into} data-testid="fill-confirm-recovered" /></span>
				<span><span class="block">{m.migrations_fill_into_recovered()}</span><small class="text-xs text-ink-3">{m.migrations_fill_into_recovered_undo()}</small></span>
			</label>
			{#if into === 'recovered'}
				<div class="ml-2 flex flex-col gap-1 border-l-2 border-line pl-5">
					<Field label={m.migrations_fill_folder_label()} error={folderOk ? null : m.migrations_fill_error_folder()}>
						<input class="input font-mono" type="text" maxlength={RECOVERED_MAX} bind:value={folder} data-testid="fill-confirm-folder" />
					</Field>
				</div>
			{/if}
			<label class="flex min-h-10 items-center gap-2">
				<span class="check"><input type="radio" name="confirm-into" value="original" bind:group={into} data-testid="fill-confirm-original" /></span>
				{m.migrations_fill_into_original()}
			</label>
		</fieldset>

		<p class="m-0 text-xs text-ink-2" data-testid="fill-confirm-where">{into === 'recovered' ? m.jobs_fill_confirm_where_recovered({ folder: cleanFolder(folder) }) : m.jobs_fill_confirm_where_original()}</p>
		<p class="m-0 flex items-center gap-2 font-medium" data-testid="fill-confirm-safety">
			<span class="text-signal-ink"><ShieldCheck size={16} aria-hidden="true" /></span>
			{m.jobs_fill_confirm_safety()}
		</p>
		{#if error}<ErrorNotice title={m.jobs_fill_confirm_apply_failed()} message={error} />{/if}
	</div>
	{#snippet actions()}
		<Button variant="ghost" onclick={onclose}>{m.common_cancel()}</Button>
		<Button variant="primary" icon={ListPlus} loading={busy} disabled={!summary || !summary.items || !folderOk} onclick={apply} data-testid="fill-confirm-apply">{m.jobs_fill_apply_confirm()}</Button>
	{/snippet}
</Dialog>
