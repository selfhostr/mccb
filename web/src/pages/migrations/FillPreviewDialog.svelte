<script lang="ts">
	/**
	 * One missing item, read from the source on demand: its headers, the start of its text, the names of its
	 * attachments. Reading can take a few seconds (a PST is opened by a job process), so the dialog says it is reading.
	 */
	import Paperclip from '@lucide/svelte/icons/paperclip';
	import { m } from '#lib/paraglide/messages.js';
	import { errorText, get } from '../../lib/api/client.ts';
	import type { FillItem, FillPreview } from '../../lib/api/types.ts';
	import { fmtBytes } from '../../lib/format.ts';
	import { prefs } from '../../lib/prefs.svelte.ts';
	import Button from '../../lib/ui/Button.svelte';
	import Dialog from '../../lib/ui/Dialog.svelte';
	import ErrorNotice from '../../lib/ui/ErrorNotice.svelte';
	import Skeleton from '../../lib/ui/Skeleton.svelte';

	let { jobId, item, onclose }: { jobId: number; item: FillItem; onclose: () => void } = $props();

	let preview = $state.raw<FillPreview | null>(null);
	let error = $state<string | null>(null);

	async function load() {
		error = null;
		preview = null;
		try {
			preview = await get<FillPreview>(`/jobs/${jobId}/missing/${item.id}/preview`);
		} catch (e) {
			error = errorText(e);
		}
	}
	void load();

	const HEADERS = $derived([
		{ key: 'from', label: m.jobs_fill_col_from() },
		{ key: 'to', label: m.jobs_fill_col_to() },
		{ key: 'cc', label: m.jobs_fill_preview_cc() },
		{ key: 'date', label: m.jobs_fill_col_date() },
		{ key: 'subject', label: m.jobs_fill_col_subject() }
	] as const);
</script>

<Dialog title={m.jobs_fill_preview_title()} {onclose} wide>
	<div class="flex flex-col gap-3" data-testid="fill-preview">
		<p class="m-0 text-ink-2">{m.jobs_fill_preview_intro({ folder: prefs.text(item.folder) })}</p>
		{#if error}
			<ErrorNotice title={m.jobs_fill_preview_failed()} message={error} onretry={load} />
		{:else if !preview}
			<div class="flex flex-col gap-2" data-testid="fill-preview-loading" aria-busy="true">
				<p class="m-0 text-xs text-ink-2" role="status">{m.jobs_fill_preview_loading()}</p>
				<Skeleton class="h-4 w-2/3" />
				<Skeleton class="h-4 w-1/2" />
				<Skeleton class="h-24 w-full" />
			</div>
		{:else}
			<dl class="m-0 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-xs" data-testid="fill-preview-headers">
				{#each HEADERS as h (h.key)}
					{#if preview.headers[h.key]}
						<dt class="font-medium text-ink-2">{h.label}</dt>
						<dd class="m-0 font-mono break-words">{h.key === 'from' || h.key === 'to' || h.key === 'cc' ? prefs.email(preview.headers[h.key]) : prefs.text(preview.headers[h.key])}</dd>
					{/if}
				{/each}
			</dl>
			<pre class="m-0 max-h-80 overflow-auto rounded-btn border border-line bg-surface-2 p-3 font-sans text-xs whitespace-pre-wrap break-words" data-testid="fill-preview-text">{prefs.text(preview.text) || m.jobs_fill_preview_no_text()}</pre>
			{#if preview.truncated}<p class="m-0 text-xs text-ink-3">{m.jobs_fill_preview_truncated()}</p>{/if}
			{#if preview.attachments.length}
				<div class="flex flex-col gap-1" data-testid="fill-preview-attachments">
					<p class="m-0 text-xs font-medium text-ink-2">{m.jobs_fill_preview_attachments({ count: preview.attachments.length })}</p>
					<ul class="m-0 flex list-none flex-col gap-1 p-0 text-xs">
						{#each preview.attachments as a, i (i)}
							<li class="flex items-center gap-2"><Paperclip size={14} aria-hidden="true" /><span class="min-w-0 truncate font-mono">{prefs.file(a.name)}</span>{#if a.size != null}<span class="font-mono text-ink-3">{fmtBytes(a.size)}</span>{/if}</li>
						{/each}
					</ul>
				</div>
			{/if}
		{/if}
	</div>
	{#snippet actions()}
		<Button variant="primary" onclick={onclose}>{m.common_close()}</Button>
	{/snippet}
</Dialog>
