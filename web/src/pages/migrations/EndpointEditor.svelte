<script lang="ts">
	/**
	 * One side of an account's route: the source or its own target. A kind select, the generic form of that kind
	 * and a test button. The parent asks `body()` when saving. A target can also be a tenant saved on the Servers page
	 * (a connection that can be a destination): only the fields of the mailbox are asked, the tenant holds the rest.
	 */
	import CircleCheck from '@lucide/svelte/icons/circle-check';
	import FlaskConical from '@lucide/svelte/icons/flask-conical';
	import TriangleAlert from '@lucide/svelte/icons/triangle-alert';
	import { untrack } from 'svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { errorText, post } from '../../lib/api/client.ts';
	import type { Account, ConnectorProbe, EndpointInput } from '../../lib/api/types.ts';
	import {
		endpointBody,
		findKind,
		initialSecrets,
		initialValues,
		kindLabel,
		kindsFor,
		missingRequired,
		isFileKind,
		PST_KIND,
		buildConfig,
		buildSecrets,
		type Role,
		type SecretDrafts,
		type Values
	} from '../../lib/logic/connector.ts';
	import { fmtBytes } from '../../lib/format.ts';
	import { prefs } from '../../lib/prefs.svelte.ts';
	import { connectors } from '../../lib/stores/connectors.svelte.ts';
	import { data } from '../../lib/stores/data.svelte.ts';
	import { sources } from '../../lib/stores/sources.svelte.ts';
	import Button from '../../lib/ui/Button.svelte';
	import Confirm from '../../lib/ui/Confirm.svelte';
	import Plate from '../../lib/ui/Plate.svelte';
	import ConnectorForm from './ConnectorForm.svelte';

	interface Props {
		role: Role;
		account: Account;
		/** Called on every edit, so the parent can show what saving will do. */
		onedit?: () => void;
		/** A kind picked elsewhere (the new migration's tiles): the select is not shown. */
		fixedKind?: string;
	}

	let { role, account, onedit, fixedKind }: Props = $props();

	// What is stored when the dialog opens. The editor is mounted per role and per opening, so props do not change under it.
	const stored = untrack(() => account[role]);
	const storedKind = untrack(() => (stored?.kind && !(role === 'source' && isFileKind(stored.kind)) ? stored.kind : ''));

	let kind = $state(storedKind);
	let values = $state<Values>({});
	let drafts = $state<SecretDrafts>({});
	let dirty = $state(false);
	let probe = $state<ConnectorProbe | null>(null);
	let probeError = $state<string | null>(null);
	let testing = $state(false);
	let problem = $state<string | null>(null);
	// A source read through a tenant: shown read-only. Detaching (after a Confirm) turns it into per-mailbox settings.
	let detached = $state(false);
	let confirmDetach = $state(false);
	const connection = $derived(role === 'source' && !detached ? (stored?.connection ?? null) : null);
	if (untrack(() => !!stored?.connection || role === 'target')) void sources.load();

	// The target written to a tenant: its id (null: a kind of its own, or the server).
	const storedTenant = untrack(() => (role === 'target' && stored?.kind ? (stored.connection?.id ?? null) : null));
	let tenantId = $state<number | null>(storedTenant);
	/** A mailbox created for a tenant (its server is the tenant's own, not on the Servers page): it stays there. */
	const tenantOnly = untrack(() => storedTenant != null && !data.servers.some((s) => s.id === account.server_id));
	const tenant = $derived(tenantId == null ? null : (sources.byId(tenantId) ?? (stored?.connection?.id === tenantId ? stored.connection : null)));
	const TENANT_PREFIX = 'connection-';

	const options = $derived(kindsFor(connectors.list, role));
	const full = $derived(findKind(connectors.list, kind)?.[role] ?? null);
	// Through a tenant: the fields of the mailbox only.
	const def = $derived(full && tenantId != null ? { ...full, fields: full.fields.filter((f) => f.scope !== 'connection') } : full);
	const sameAsStored = $derived(kind === storedKind && tenantId === storedTenant);
	const hasSecret = $derived(sameAsStored && !!stored?.has_secret && !stored?.connection);

	function applyKind(next: string) {
		probe = null;
		probeError = null;
		problem = null;
		if (next.startsWith(TENANT_PREFIX)) {
			const id = Number(next.slice(TENANT_PREFIX.length));
			const c = sources.byId(id);
			tenantId = id;
			kind = c?.kind ?? stored?.kind ?? '';
			const d = findKind(connectors.list, kind)?.[role] ?? null;
			values = initialValues(d, id === storedTenant ? stored?.config : { mailbox: account.email });
			drafts = {};
			return;
		}
		tenantId = null;
		kind = next;
		const d = findKind(connectors.list, next)?.[role] ?? null;
		values = initialValues(d, next === storedKind && storedTenant == null ? stored?.config : undefined);
		drafts = initialSecrets(d);
	}
	applyKind(untrack(() => fixedKind) ?? (storedTenant != null ? `${TENANT_PREFIX}${storedTenant}` : storedKind));
	const selected = $derived(tenantId != null ? `${TENANT_PREFIX}${tenantId}` : kind);

	function edited() {
		dirty = true;
		problem = null;
		onedit?.();
	}

	function missingNames(): string[] {
		const names = missingRequired(def, values, drafts, hasSecret);
		return names.map((n) => def?.fields.find((f) => f.name === n)?.label ?? n);
	}

	/** What to send: nothing when untouched, or the body; a message when a required field is empty. */
	export function body(): { skip: true } | { input: EndpointInput } | { problem: string } {
		if (connection) return { skip: true };
		if (tenantId != null) {
			if (!dirty && sameAsStored) return { skip: true };
			const missing = missingNames();
			if (missing.length) {
				problem = m.migrations_route_missing({ fields: missing.join(', ') });
				return { problem };
			}
			return { input: { kind, connection_id: tenantId, config: buildConfig(def, values) } };
		}
		if (!kind) return storedKind ? { input: { kind: role === 'source' ? PST_KIND : null } } : { skip: true };
		if (!dirty && sameAsStored) return { skip: true };
		const missing = missingNames();
		if (missing.length) {
			problem = m.migrations_route_missing({ fields: missing.join(', ') });
			return { problem };
		}
		return { input: endpointBody(kind, def, values, drafts) };
	}

	export const changed = () => (connection ? false : kind ? dirty || !sameAsStored : !!storedKind);
	/** Written to a tenant (picked or stored): the route dialog says so in its summary. */
	export const tenantName = () => tenant?.name ?? null;
	/** Still written to the tenant it was in: its settings change, its history stays (the server asks about the root folder). */
	export const sameTenant = () => tenantId != null && tenantId === storedTenant;

	async function test() {
		const missing = missingNames();
		if (missing.length) {
			problem = m.migrations_route_missing({ fields: missing.join(', ') });
			return;
		}
		testing = true;
		probe = null;
		probeError = null;
		try {
			const secrets = buildSecrets(drafts);
			probe = await post<ConnectorProbe>(`/connectors/${encodeURIComponent(kind)}/test`, {
				role,
				config: buildConfig(def, values),
				...(tenantId != null ? { connection_id: tenantId } : {}),
				...(secrets && tenantId == null ? { secrets } : {}),
				...(account.id > 0 && tenantId == null ? { account_id: account.id } : {})
			});
		} catch (error) {
			probeError = errorText(error);
		} finally {
			testing = false;
		}
	}

	const KIND_WORDS = $derived<Record<string, string>>({
		auth: m.migrations_route_err_auth(),
		config: m.migrations_route_err_config(),
		unreachable: m.migrations_route_err_unreachable(),
		transient: m.migrations_route_err_transient(),
		rejected: m.migrations_route_err_rejected(),
		quota: m.migrations_route_err_quota(),
		folder_missing: m.migrations_route_err_folder_missing()
	});
</script>

<!-- Edits bubble up from the inputs: one place marks the side as touched. -->
<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<div class="flex flex-col gap-3" data-testid={`route-${role}`} oninput={edited} onchange={edited} role="group" aria-label={role === 'source' ? m.migrations_route_source() : m.migrations_route_target()}>
	{#if connection}
		<div class="flex flex-col gap-2 rounded-card border border-line p-3" data-testid="route-source-linked">
			<p class="m-0 font-medium">{m.sources_linked({ name: prefs.text(connection.name), mailbox: prefs.email(String(stored?.config?.mailbox ?? '')) })}</p>
			<p class="m-0 text-xs text-ink-3">{m.sources_linked_hint()}</p>
			<div><Button onclick={() => (confirmDetach = true)} data-testid="route-source-detach">{m.sources_detach()}</Button></div>
		</div>
	{:else}
	{#if tenantOnly}
		<p class="m-0 font-medium" data-testid="route-target-tenant">{m.targets_linked({ name: prefs.text(tenant?.name ?? ''), mailbox: prefs.email(String(values.mailbox ?? account.email)) })}</p>
		<p class="m-0 text-xs text-ink-3">{m.targets_linked_hint()}</p>
	{:else if !fixedKind}
	<label class="flex min-w-0 flex-col gap-1">
		<span class="font-medium text-ink-2">{role === 'source' ? m.migrations_route_source() : m.migrations_route_target()}</span>
		<select
			class="input"
			value={selected}
			onchange={(e) => applyKind(e.currentTarget.value)}
			data-testid={`route-${role}-kind`}
		>
			<option value="">{role === 'source' ? m.migrations_route_source_pst() : m.migrations_route_target_server()}</option>
			{#each options as option (option.kind)}
				<option value={option.kind}>{option.label || option.kind}</option>
			{/each}
			{#if kind && tenantId == null && !options.some((o) => o.kind === kind)}<option value={kind}>{kindLabel(connectors.list, kind)}</option>{/if}
			{#if role === 'target' && (sources.targets.length || tenant)}
				<optgroup label={m.targets_group()}>
					{#each sources.targets as c (c.id)}<option value={`${TENANT_PREFIX}${c.id}`}>{m.targets_option({ name: c.name })}</option>{/each}
					{#if tenant && !sources.targets.some((c) => c.id === tenant.id)}<option value={`${TENANT_PREFIX}${tenant.id}`}>{m.targets_option({ name: tenant.name })}</option>{/if}
				</optgroup>
			{/if}
		</select>
		<small class="text-xs text-ink-3">{tenant ? m.targets_linked_hint() : kind ? (findKind(connectors.list, kind)?.description ?? '') : role === 'source' ? m.migrations_route_source_pst_hint() : m.migrations_route_target_server_hint()}</small>
	</label>
	{/if}

	{#if kind && def}
		<ConnectorForm role={def} bind:values bind:drafts {hasSecret} />
		<div class="flex flex-wrap items-center gap-2">
			<Button icon={FlaskConical} loading={testing} onclick={test} data-testid={`route-${role}-test`}>{m.migrations_route_test()}</Button>
			{#if probe}
				<span class="inline-flex min-w-0 items-center gap-2" data-testid={`route-${role}-result`}>
					{#if probe.ok && probe.warning}
						<Plate tone="advisory" icon={TriangleAlert} label={m.migrations_route_test_warning()} />
					{:else if probe.ok}
						<Plate tone="signal" icon={CircleCheck} label={m.migrations_route_test_ok()} />
					{:else}
						<Plate tone="warning" icon={TriangleAlert} label={(probe.error_kind && KIND_WORDS[probe.error_kind]) || probe.error_kind || m.migrations_route_test_failed()} />
					{/if}
				</span>
			{/if}
		</div>
		{#if probe}<p class="m-0 font-mono text-xs break-words text-ink-2">{prefs.text(probe.msg)}</p>{/if}
		{#if probe?.ok && typeof probe.warning === 'string' && probe.warning}<p class="m-0 text-xs text-advisory-ink" data-testid={`route-${role}-warning`}>{prefs.text(probe.warning)}</p>{/if}
		{#if probe?.ok && role === 'source' && 'size' in probe}
			<p class="m-0 text-xs text-ink-2" data-testid="route-source-size">{probe.size ? m.migrations_size_probe({ size: `${probe.size.approx ? '≈ ' : ''}${fmtBytes(probe.size.bytes)}` }) : m.migrations_size_probe_later()}</p>
		{/if}
		{#if probeError}<p class="m-0 text-xs text-warning-ink" role="alert">{probeError}</p>{/if}
	{:else if kind}
		<!-- A kind the catalogue no longer has for this role: shown, not editable. -->
		<p class="m-0 text-xs text-warning-ink">{m.migrations_route_unknown({ kind })}</p>
	{/if}
	{/if}
	{#if problem}<p class="m-0 text-xs text-warning-ink" role="alert" data-testid={`route-${role}-problem`}>{problem}</p>{/if}
</div>
{#if confirmDetach}
	<Confirm
		title={m.sources_detach_title()}
		text={m.sources_detach_text()}
		confirm={m.sources_detach_confirm()}
		danger
		onconfirm={() => {
			// The tenant's own settings (never its secret) prefill the form: only the client secret is left to type.
			const shared = stored?.connection ? sources.byId(stored.connection.id)?.config : undefined;
			if (shared) values = initialValues(def, { ...(stored?.config ?? {}), ...shared });
			detached = true;
			dirty = true;
			onedit?.();
		}}
		onclose={() => (confirmDetach = false)}
	/>
{/if}
