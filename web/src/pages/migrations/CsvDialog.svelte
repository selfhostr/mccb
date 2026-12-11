<script lang="ts">
	import Download from '@lucide/svelte/icons/download';
	import Upload from '@lucide/svelte/icons/upload';
	import { untrack } from 'svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { errorText, post } from '../../lib/api/client.ts';
	import type { CsvResult } from '../../lib/api/types.ts';
	import { data } from '../../lib/stores/data.svelte.ts';
	import { sources } from '../../lib/stores/sources.svelte.ts';
	import Button from '../../lib/ui/Button.svelte';
	import Dialog from '../../lib/ui/Dialog.svelte';
	import ErrorNotice from '../../lib/ui/ErrorNotice.svelte';
	import Field from '../../lib/ui/Field.svelte';
	import Notice from '../../lib/ui/Notice.svelte';

	let { defaultServer = null, onclose }: { defaultServer?: number | null; onclose: () => void } = $props();

	void sources.load();

	const initialServer = untrack(() => defaultServer ?? data.servers[0]?.id ?? 0);
	/** `server-<id>` or `tenant-<id>`: the mailboxes of a tenant need their address only. */
	let to = $state(`server-${initialServer}`);
	const serverId = $derived(to.startsWith('server-') ? Number(to.slice(7)) : 0);
	const tenantId = $derived(to.startsWith('tenant-') ? Number(to.slice(7)) : null);
	let input = $state<HTMLInputElement>();
	let busy = $state(false);
	let error = $state<string | null>(null);
	let result = $state<CsvResult | null>(null);

	async function submit(e: SubmitEvent) {
		e.preventDefault();
		const file = input?.files?.[0];
		if (!file) return;
		busy = true;
		error = null;
		const body = new FormData();
		body.append('file', file);
		if (tenantId != null) body.append('connection_id', String(tenantId));
		else body.append('server_id', String(serverId));
		try {
			result = await post<CsvResult>('/accounts/import-csv', body);
			await data.load();
			// Every new or changed password is checked at once: the list shows which mailboxes answer.
			const fresh = [...data.accounts.values()].filter((a) => (tenantId != null ? a.target?.connection?.id === tenantId : a.server_id === serverId && a.has_password) && a.status === 'new').map((a) => a.id);
			if (fresh.length) data.test(fresh);
		} catch (err) {
			error = errorText(err);
		} finally {
			busy = false;
		}
	}
</script>

<Dialog title={m.migrations_csv_menu()} {onclose}>
	<form id="csv-form" class="flex flex-col gap-4" onsubmit={submit}>
		<ol class="m-0 flex list-decimal flex-col gap-3 pl-5 marker:text-ink-3">
			<li><div class="flex flex-col items-start gap-1">
				<span>{m.migrations_csv_step_template()}</span>
				<Button variant="ghost" icon={Download} href="/api/accounts/csv-template" download="mailboxes.csv">{m.migrations_csv_template()}</Button>
			</div></li>
			<li><div class="flex flex-col gap-2">
				<span>{m.migrations_csv_step_lines()}</span>
				<code class="rounded-plate bg-surface-2 p-2 font-mono text-xs">email;password;login</code>
				<span class="text-xs text-ink-3">{m.migrations_csv_tenant_hint()}</span>
				<span class="text-xs text-ink-3" data-testid="csv-tenant-columns">{m.migrations_csv_tenant_columns()}</span>
			</div></li>
			<li><div class="flex flex-col gap-3">
				<span>{m.migrations_csv_step_import()}</span>
				<Field label={m.migrations_account_server()}>
					<select class="input" bind:value={to} data-testid="csv-destination">
						{#each data.servers as server (server.id)}
							<option value={`server-${server.id}`}>{server.name}</option>
						{/each}
						{#if sources.targets.length}
							<optgroup label={m.targets_group()}>
								{#each sources.targets as c (c.id)}<option value={`tenant-${c.id}`}>{m.targets_option({ name: c.name })}</option>{/each}
							</optgroup>
						{/if}
					</select>
				</Field>
				<Field label={m.migrations_csv_file()}>
					<input bind:this={input} class="input py-2" type="file" accept=".csv,.txt" required />
				</Field>
			</div></li>
		</ol>
		<p class="m-0 text-xs text-ink-3">{m.migrations_csv_after()}</p>
		{#if error}<ErrorNotice title={m.migrations_csv_failed()} message={error} />{/if}
		{#if result}
			<p class="m-0" data-testid="csv-result">{m.migrations_csv_result({ created: result.created, updated: result.updated, errors: result.errors.length })}</p>
			{#if result.errors.length}
				<Notice>
					<ul class="m-0 list-none p-0 font-mono text-xs">
						{#each result.errors.slice(0, 50) as line (line.line)}
							<li>{m.migrations_csv_line({ line: line.line, message: line.msg })}</li>
						{/each}
					</ul>
				</Notice>
			{/if}
			{#if result.warnings?.length}
				<Notice>
					<p class="m-0 font-medium">{m.migrations_csv_warnings()}</p>
					<ul class="m-0 list-none p-0 font-mono text-xs" data-testid="csv-warnings">
						{#each result.warnings.slice(0, 50) as line, i (i)}
							<li>{m.migrations_csv_line({ line: line.line, message: line.msg })}</li>
						{/each}
					</ul>
				</Notice>
			{/if}
		{/if}
	</form>
	{#snippet actions()}
		<span class="mr-auto"><Button variant="ghost" icon={Download} href="/api/accounts/export-csv" download="mailboxes-export.csv" data-testid="csv-export">{m.migrations_csv_export()}</Button></span>
		<Button variant="ghost" onclick={onclose}>{m.common_close()}</Button>
		<Button variant="primary" icon={Upload} type="submit" form="csv-form" loading={busy}>{m.migrations_csv_import()}</Button>
	{/snippet}
</Dialog>
