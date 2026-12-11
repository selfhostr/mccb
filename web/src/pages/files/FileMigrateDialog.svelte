<script lang="ts">
	/**
	 * A file (PST, mbox, EML) to one or more mailboxes: the destination server, then one row per
	 * mailbox. Each row creates the mailbox and links the file to it; a row that was added is never
	 * sent again, and a row whose mailbox exists but whose link failed retries only the link.
	 * Mailboxes already on the server without a source can take the file as they are. The destination can also be a
	 * Microsoft 365 tenant saved on the Servers page: a row then only gives the address of the mailbox in the tenant.
	 * An address that already has a mailbox there (typed, or refused by the server) can take the file instead: its
	 * previous file stays in its history (a PST and an OST of the same mailbox, one after the other). Mailboxes that
	 * already have a file are offered apart, for the same reason.
	 */
	import Check from '@lucide/svelte/icons/check';
	import CircleCheck from '@lucide/svelte/icons/circle-check';
	import CircleX from '@lucide/svelte/icons/circle-x';
	import Hourglass from '@lucide/svelte/icons/hourglass';
	import Plus from '@lucide/svelte/icons/plus';
	import ServerIcon from '@lucide/svelte/icons/server';
	import Trash2 from '@lucide/svelte/icons/trash-2';
	import { untrack } from 'svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { errorText, post, put } from '../../lib/api/client.ts';
	import type { Account, Pst } from '../../lib/api/types.ts';
	import { type Destination, findMailbox, mailboxExists, onDestination, takesFile } from '../../lib/logic/destination.ts';
	import { kindIcon, kindMark, providerOf } from '../../lib/logic/providers.ts';
	import { prefs } from '../../lib/prefs.svelte.ts';
	import { router } from '../../lib/router.svelte.ts';
	import { data } from '../../lib/stores/data.svelte.ts';
	import { sources } from '../../lib/stores/sources.svelte.ts';
	import Button from '../../lib/ui/Button.svelte';
	import Dialog from '../../lib/ui/Dialog.svelte';
	import Disclosure from '../../lib/ui/Disclosure.svelte';
	import EmptyState from '../../lib/ui/EmptyState.svelte';
	import IconButton from '../../lib/ui/IconButton.svelte';
	import KindIcon from '../../lib/ui/KindIcon.svelte';
	import Notice from '../../lib/ui/Notice.svelte';
	import Plate from '../../lib/ui/Plate.svelte';
	import { toast } from '../../lib/ui/toast.svelte.ts';
	import Toggle from '../../lib/ui/Toggle.svelte';
	import { roving, tabStop, tileClass } from '../../lib/ui/tiles.ts';

	interface Props {
		pst: Pst;
		onclose: () => void;
	}

	let { pst, onclose }: Props = $props();

	interface Row {
		key: number;
		email: string;
		password: string;
		login: string;
		/** Set once the mailbox exists: a retry then only links the file. */
		accountId: number | null;
		/** A mailbox that was already in the app: only the file is linked. */
		existing: boolean;
		hasPassword: boolean;
		status: 'idle' | 'busy' | 'added' | 'failed';
		error: string | null;
		linkFailed: boolean;
		/** The server refused the address: a mailbox of the destination has it already. */
		taken: number | null;
	}

	let nextKey = 1;
	const newRow = (): Row => ({ key: nextKey++, email: '', password: '', login: '', accountId: null, existing: false, hasPassword: false, status: 'idle', error: null, linkFailed: false, taken: null });

	void sources.load();

	let serverId = $state(untrack(() => data.servers[0]?.id ?? 0));
	/** A tenant chosen as the destination (instead of a server). */
	let toTenant = $state<number | null>(null);
	const tenant = $derived(toTenant == null ? null : (sources.targets.find((c) => c.id === toTenant) ?? null));
	const toTiles = $derived([
		...data.servers.map((s) => ({ value: `server-${s.id}`, name: s.name, sub: prefs.host(s.imap_host), mono: true, icon: providerOf(s.imap_host).icon, mark: providerOf(s.imap_host).mark })),
		...sources.targets.map((c) => ({ value: `tenant-${c.id}`, name: c.name, sub: m.migrations_new_to_tenant_sub(), mono: false, icon: kindIcon(c.kind), mark: kindMark(c.kind) }))
	]);
	const toValue = $derived(tenant ? `tenant-${tenant.id}` : `server-${serverId}`);
	const hasDestination = $derived(!!tenant || !!serverId);
	const emailLabel = $derived(tenant ? m.migrations_new_dest_mailbox() : m.migrations_new_dest_email());

	function pickTo(value: string) {
		const [type, id] = value.split('-');
		if (type === 'tenant') toTenant = Number(id);
		else {
			toTenant = null;
			serverId = Number(id);
		}
	}
	let rows = $state<Row[]>([newRow()]);
	let destLogin = $state(false);
	let busy = $state(false);

	const name = $derived(prefs.file(pst.filename));
	const live = $derived(data.psts.get(pst.id));
	const valid = $derived(live?.status === 'valid');
	const targetName = $derived(tenant ? tenant.name : (data.servers.find((s) => s.id === serverId)?.name ?? ''));
	const blank = (r: Row) => !r.email.trim() && !r.password && !r.login.trim();
	/** The destination cannot change once a mailbox of it exists or is listed. */
	const lockedTo = $derived(rows.some((r) => r.accountId != null));
	const dest = $derived<Destination>(tenant ? { tenant: tenant.id } : { server: serverId });
	const listed = (a: Account) => rows.some((r) => r.accountId === a.id);
	/** Mailboxes already on the server that have no source yet, not listed below. */
	const candidates = $derived(
		[...data.accounts.values()]
			.filter((a) => onDestination(a, dest) && a.pst_id == null && (!a.source || a.source.kind === 'pst') && !listed(a))
			.sort((a, b) => a.email.localeCompare(b.email))
	);
	/** Mailboxes of the destination that already have another file: this one can be added to them. */
	const withFile = $derived(
		[...data.accounts.values()]
			.filter((a) => onDestination(a, dest) && a.pst_id != null && a.pst_id !== pst.id && takesFile(a) && !listed(a))
			.sort((a, b) => a.email.localeCompare(b.email))
	);
	/** The mailbox a new row would collide with: typed before sending, or named by the server's refusal. */
	function clash(row: Row): Account | null {
		if (row.accountId != null || row.status === 'added') return null;
		const found = row.taken != null ? data.accounts.get(row.taken) : findMailbox(data.accounts.values(), dest, row.email);
		return found && !listed(found) ? found : null;
	}
	const fileName = (id: number | null) => (id == null ? '' : prefs.file(data.psts.get(id)?.filename ?? ''));

	/** The row goes to that mailbox: only the file is linked, its previous one stays in its history. */
	function useExisting(row: Row, a: Account) {
		row.accountId = a.id;
		row.existing = true;
		row.hasPassword = a.has_password;
		row.email = a.email;
		row.login = a.login ?? '';
		row.status = 'idle';
		row.error = null;
		row.taken = null;
	}
	const pending = $derived(rows.filter((r) => r.status !== 'added' && !blank(r)).length);
	const addedCount = $derived(rows.filter((r) => r.status === 'added').length);
	const failedCount = $derived(rows.filter((r) => r.status === 'failed').length);

	function addExisting(list: Account[]) {
		const made = list.map((a) => {
			const row = newRow();
			row.accountId = a.id;
			row.existing = true;
			row.hasPassword = a.has_password;
			row.email = a.email;
			row.login = a.login ?? '';
			return row;
		});
		rows = [...rows.filter((r) => r.accountId != null || !blank(r)), ...made];
	}

	function removeRow(row: Row) {
		rows = rows.filter((r) => r.key !== row.key);
		if (!rows.length) rows = [newRow()];
	}

	async function submit(e: SubmitEvent) {
		e.preventDefault();
		if (busy || !valid || !hasDestination) return;
		const todo = rows.filter((r) => r.status !== 'added' && !blank(r));
		if (!todo.length) return;
		busy = true;
		const added: number[] = [];
		for (const row of todo) {
			row.status = 'busy';
			row.error = null;
			row.linkFailed = false;
			row.taken = null;
			try {
				let id = row.accountId;
				if (row.existing && row.password) data.upsertAccount(await put<Account>(`/accounts/${id}`, { password: row.password }));
				if (id == null) {
					const login = row.login.trim();
					const saved = tenant
						? await post<Account>('/accounts', { target_connection_id: tenant.id, email: row.email.trim() })
						: await post<Account>('/accounts', { server_id: serverId, email: row.email.trim(), password: row.password, ...(destLogin && login ? { login } : {}) });
					data.upsertAccount(saved);
					id = saved.id;
					row.accountId = id;
				}
				try {
					data.upsertAccount(await put<Account>(`/accounts/${id}/pst`, { pst_id: pst.id }));
				} catch (err) {
					row.linkFailed = true;
					throw err;
				}
				row.status = 'added';
				added.push(id);
			} catch (err) {
				row.status = 'failed';
				row.error = errorText(err);
				row.taken = mailboxExists(err)?.account_id ?? null;
			}
		}
		busy = false;
		// The destination passwords are checked at once: the list shows which mailboxes answer.
		const fresh = added.filter((id) => !rows.find((r) => r.accountId === id)?.existing);
		if (fresh.length) data.test(fresh);
		if (rows.some((r) => r.status === 'failed')) return;
		const done = rows.filter((r) => r.status === 'added').map((r) => r.accountId as number);
		// Read before closing: the parent drops the file with the dialog, and `name` follows it.
		const fileName = name;
		onclose();
		if (done.length === 1) {
			toast(m.files_migrate_done_one({ name: fileName }), 'signal');
			// One mailbox goes on in its panel, on the Migrations page: that is where it starts.
			router.go(`/?account=${done[0]}`);
		} else {
			// Several come back selected: the selection bar offers to test and start them.
			data.selected.clear();
			for (const id of done) data.selected.add(id);
			toast(m.files_migrate_done({ count: done.length, name: fileName }), 'signal');
			router.go('/');
		}
	}
</script>

<Dialog title={m.files_migrate_title({ name })} {onclose} wide>
	{#if !data.servers.length && !sources.targets.length}
		<EmptyState icon={ServerIcon} title={m.migrations_new_no_server()}>
			{#snippet action()}
				<Button variant="primary" icon={Plus} href="/servers" onclick={onclose} data-testid="migrate-add-server">{m.settings_servers_add()}</Button>
			{/snippet}
		</EmptyState>
	{:else}
		<form id="file-migrate-form" class="flex flex-col gap-6" onsubmit={submit} data-testid="file-migrate">
			{#if !valid}<Notice>{m.files_migrate_invalid()}</Notice>{/if}

			<fieldset class="m-0 flex min-w-0 flex-col gap-2 border-0 p-0">
				<legend class="mb-2 p-0 text-sm font-semibold">{m.files_migrate_dest()}</legend>
				<div class="grid grid-cols-2 gap-2 sm:grid-cols-3" role="radiogroup" tabindex="-1" aria-label={m.files_migrate_dest()} onkeydown={roving} data-testid="migrate-servers">
					{#each toTiles as tile, i (tile.value)}
						{@const on = toValue === tile.value}
						<button type="button" role="radio" aria-checked={on} tabindex={tabStop(on, i, toTiles.some((t) => t.value === toValue))} class={tileClass(on)} disabled={lockedTo || busy} onclick={() => pickTo(tile.value)} data-kind={tile.value}>
							{#if on}<Check size={14} class="absolute top-1 end-1 text-ink" aria-hidden="true" />{/if}
							<KindIcon icon={tile.icon} mark={tile.mark} size={28} />
							<span class="flex min-w-0 flex-col">
								<span class="truncate text-xs font-medium leading-tight">{tile.name}</span>
								<span class={`truncate text-xs text-ink-3 ${tile.mono ? 'font-mono' : ''}`}>{tile.sub}</span>
							</span>
						</button>
					{/each}
				</div>
				{#if tenant}
					<p class="m-0 text-xs text-ink-2" data-testid="to-tenant-hint">{m.migrations_new_to_tenant_hint({ name: tenant.name })}</p>
					{#if tenant.last_test_result?.write === false}
						<Notice><p class="m-0" data-testid="to-tenant-read-only">{m.migrations_new_to_tenant_read_only({ name: tenant.name })} <a href="/servers" onclick={onclose}>{m.migrations_new_to_tenant_grant()}</a></p></Notice>
					{/if}
				{/if}
				<a class="inline-flex min-h-10 items-center gap-2 self-start text-ink-2 no-underline hover:text-ink" href="/servers" onclick={onclose}><Plus size={14} />{m.migrations_new_add_server()}</a>
			</fieldset>

			<fieldset class="m-0 flex min-w-0 flex-col gap-3 border-0 p-0">
				<legend class="mb-2 p-0 text-sm font-semibold">{m.migrations_new_mailboxes()}</legend>
				{#if !tenant}<Toggle checked={destLogin} label={m.migrations_new_login_toggle()} onchange={(on) => (destLogin = on)} />{/if}

				<div class="flex flex-col" data-testid="migrate-rows">
					<div class={`hidden gap-2 pb-1 text-xs font-medium text-ink-2 sm:grid ${tenant ? 'grid-cols-[minmax(0,1fr)_2.5rem]' : destLogin ? 'grid-cols-[repeat(3,minmax(0,1fr))_2.5rem]' : 'grid-cols-[repeat(2,minmax(0,1fr))_2.5rem]'}`} aria-hidden="true">
						<span class="truncate">{emailLabel}</span>
						{#if !tenant}
							<span class="truncate">{m.migrations_new_dest_password()}</span>
							{#if destLogin}<span class="truncate">{m.migrations_new_dest_login()}</span>{/if}
						{/if}
						<span></span>
					</div>
					{#each rows as row, i (row.key)}
						{@const done = row.status === 'added'}
						{@const filled = !blank(row)}
						{@const locked = done || busy || row.accountId != null}
						{@const other = clash(row)}
						<div class={`flex flex-col gap-1 py-2 ${i ? 'border-t border-line' : ''}`} data-testid="migrate-row" data-status={row.status}>
							<div class={`grid gap-2 ${tenant ? 'grid-cols-[minmax(0,1fr)_2.5rem]' : destLogin ? 'grid-cols-[minmax(0,1fr)_2.5rem] sm:grid-cols-[repeat(3,minmax(0,1fr))_2.5rem]' : 'grid-cols-[minmax(0,1fr)_2.5rem] sm:grid-cols-[repeat(2,minmax(0,1fr))_2.5rem]'}`}>
								<input class="input font-mono sm:placeholder:text-transparent" type="email" aria-label={emailLabel} placeholder={emailLabel} autocomplete="off" required={filled} disabled={locked} bind:value={row.email} data-testid="migrate-dest-email" />
								{#if !tenant}
									<input class="input max-sm:col-start-1 sm:placeholder:text-transparent" type="password" aria-label={m.migrations_new_dest_password()} placeholder={row.existing && row.hasPassword ? m.migrations_new_dest_saved() : m.migrations_new_dest_password()} autocomplete="new-password" required={filled && !row.existing} disabled={done || busy || (row.accountId != null && !row.existing) || (row.existing && row.hasPassword)} bind:value={row.password} />
									{#if destLogin}
										<input class="input max-sm:col-start-1 font-mono sm:placeholder:text-transparent" aria-label={m.migrations_new_dest_login()} placeholder={m.migrations_new_dest_login()} autocomplete="off" disabled={locked} bind:value={row.login} />
									{/if}
								{/if}
								<div class="flex w-10 max-sm:col-start-2 max-sm:row-start-1">
									{#if !done && (row.accountId == null || row.existing)}
										<IconButton icon={Trash2} label={m.migrations_new_remove_row()} disabled={busy} onclick={() => removeRow(row)} />
									{/if}
								</div>
							</div>
							{#if other && !busy}
								<div class="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs text-ink-2" data-testid="migrate-row-exists">
									<span class="min-w-0">{m.migrations_new_row_exists({ destination: targetName })}</span>
									{#if takesFile(other)}
										<Button variant="ghost" icon={Check} onclick={() => useExisting(row, other)} data-testid="migrate-use-existing">
											{other.pst_id != null && other.pst_id !== pst.id ? m.files_migrate_use_existing_kept({ file: fileName(other.pst_id) }) : m.files_migrate_use_existing()}
										</Button>
									{/if}
								</div>
							{/if}
							{#if row.status !== 'idle' && !(row.status === 'failed' && other && takesFile(other))}
								<div class="flex min-w-0 flex-wrap items-baseline gap-x-2">
									{#if row.status === 'busy'}
										<Plate icon={Hourglass} label={m.migrations_new_row_adding()} />
									{:else if done}
										<Plate tone="signal" icon={CircleCheck} label={m.migrations_new_row_added()} />
									{:else}
										<Plate tone="warning" icon={CircleX} label={m.migrations_new_row_failed()} />
										<span class="min-w-0 text-xs break-words text-ink-2">{row.linkFailed ? `${m.files_migrate_link_failed()} ${row.error ?? ''}` : row.error}</span>
									{/if}
								</div>
							{/if}
						</div>
					{/each}
				</div>

				<div>
					<Button icon={Plus} onclick={() => (rows = [...rows, newRow()])} disabled={busy} data-testid="migrate-row-add">{m.migrations_add_account()}</Button>
				</div>

				{#if candidates.length}
					<Disclosure title={m.migrations_new_existing({ count: candidates.length })} data-testid="migrate-existing">
						<div class="flex flex-col gap-1">
							<p class="m-0 text-xs text-ink-2">{m.files_migrate_existing_hint({ server: targetName })}</p>
							<ul class="m-0 flex list-none flex-col p-0">
								{#each candidates as a (a.id)}
									<li class="flex min-h-10 items-center gap-2">
										<span class="min-w-0 flex-1 truncate font-mono text-xs">{prefs.email(a.email)}</span>
										<Button variant="ghost" icon={Plus} onclick={() => addExisting([a])} disabled={busy}>{m.migrations_new_existing_use()}</Button>
									</li>
								{/each}
							</ul>
							{#if candidates.length > 1}<div><Button onclick={() => addExisting(candidates)} disabled={busy}>{m.migrations_new_existing_all()}</Button></div>{/if}
						</div>
					</Disclosure>
				{/if}

				{#if withFile.length}
					<Disclosure title={m.files_migrate_with_file({ count: withFile.length })} data-testid="migrate-with-file">
						<div class="flex flex-col gap-1">
							<p class="m-0 text-xs text-ink-2">{m.files_migrate_with_file_hint()}</p>
							<ul class="m-0 flex list-none flex-col p-0">
								{#each withFile as a (a.id)}
									<li class="flex min-h-10 items-center gap-2">
										<span class="flex min-w-0 flex-1 flex-col">
											<span class="truncate font-mono text-xs">{prefs.email(a.email)}</span>
											<span class="truncate text-xs text-ink-3">{m.files_migrate_with_file_current({ file: fileName(a.pst_id) })}</span>
										</span>
										<Button variant="ghost" icon={Plus} onclick={() => addExisting([a])} disabled={busy}>{m.migrations_new_existing_use()}</Button>
									</li>
								{/each}
							</ul>
						</div>
					</Disclosure>
				{/if}

				{#if !busy && addedCount && failedCount}
					<Notice>{m.migrations_new_partial({ added: addedCount, failed: failedCount })}</Notice>
				{/if}
			</fieldset>
		</form>
	{/if}
	{#snippet actions()}
		<Button variant="ghost" onclick={onclose}>{m.common_cancel()}</Button>
		{#if data.servers.length || sources.targets.length}
			<Button variant="primary" type="submit" form="file-migrate-form" loading={busy} disabled={!valid || !pending || !hasDestination} data-testid="migrate-submit">
				{pending > 1 ? m.migrations_new_submit_many({ count: pending }) : m.migrations_new_submit_one()}
			</Button>
		{/if}
	{/snippet}
</Dialog>
