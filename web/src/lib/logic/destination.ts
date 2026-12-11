/**
 * Where a mailbox is written: a server, or a Microsoft 365 tenant (its target linked to the tenant). Pure functions:
 * the dialogs use them, the unit tests check them.
 */
import { ApiError } from '../api/client.ts';
import type { Account, AccountOptions, Pst, Server } from '../api/types.ts';
import { isFileKind } from './connector.ts';

/** A destination of the forms: a server, or a tenant. */
export type Destination = { server: number } | { tenant: number };

/** The tenant a mailbox is written to, null for a server. */
export const tenantOf = (a: Pick<Account, 'target'>): number | null => (a.target?.kind && a.target.connection ? a.target.connection.id : null);

/** The address a mailbox is known by at its destination: the mailbox in the tenant, or the address on the server. */
export function addressAt(a: Pick<Account, 'email' | 'target'>): string {
	const mailbox = tenantOf(a) != null ? a.target?.config?.mailbox : null;
	return (typeof mailbox === 'string' && mailbox.trim() ? mailbox : a.email).trim().toLowerCase();
}

export function onDestination(a: Pick<Account, 'server_id' | 'target'>, to: Destination): boolean {
	return 'tenant' in to ? tenantOf(a) === to.tenant : a.server_id === to.server;
}

/** The mailbox that already has this address at this destination (case does not matter), null when there is none. */
export function findMailbox<A extends Pick<Account, 'id' | 'server_id' | 'email' | 'target'>>(accounts: Iterable<A>, to: Destination, email: string): A | null {
	const want = email.trim().toLowerCase();
	if (!want) return null;
	for (const a of accounts) if (onDestination(a, to) && (addressAt(a) === want || a.email.trim().toLowerCase() === want)) return a;
	return null;
}

/** Its source is a file (or none yet): a file can be linked to it, its previous one is kept in the history. */
export const takesFile = (a: Pick<Account, 'source'>): boolean => !a.source?.kind || isFileKind(a.source.kind);

/** 409 of POST /accounts (and of a rename): the address already has a mailbox at this destination. */
export interface MailboxExists {
	account_id: number;
	pst_id: number | null;
}

function detailObject(error: unknown): Record<string, unknown> | null {
	if (!(error instanceof ApiError) || error.status !== 409) return null;
	const detail = (error.body as { detail?: unknown } | null)?.detail;
	return detail && typeof detail === 'object' && !Array.isArray(detail) ? (detail as Record<string, unknown>) : null;
}

export function mailboxExists(error: unknown): MailboxExists | null {
	const d = detailObject(error);
	if (d?.code !== 'mailbox_exists' || typeof d.account_id !== 'number') return null;
	return { account_id: d.account_id, pst_id: typeof d.pst_id === 'number' ? d.pst_id : null };
}

/** 409 of PUT /accounts/{id}/target: the root folder in the tenant changes, the server asks what to do with the history. */
export const rootFolderChanged = (error: unknown): boolean => detailObject(error)?.code === 'root_folder_changed';

/** The filter of the Migrations page: the servers, then the tenants mailboxes are written to (their own hidden server). */
export function destinationOptions(servers: readonly Pick<Server, 'id' | 'name'>[], accounts: Iterable<Pick<Account, 'server_id' | 'target'>>): { id: number; name: string; tenant: boolean }[] {
	const out = servers.map((s) => ({ id: s.id, name: s.name, tenant: false }));
	const seen = new Set(out.map((o) => o.id));
	const tenants: { id: number; name: string; tenant: boolean }[] = [];
	for (const a of accounts) {
		const c = tenantOf(a) != null ? a.target?.connection : null;
		if (!c || seen.has(a.server_id)) continue;
		seen.add(a.server_id);
		tenants.push({ id: a.server_id, name: c.name, tenant: true });
	}
	return [...out, ...tenants.sort((x, y) => x.name.localeCompare(y.name))];
}

/** What the bulk edit sends for one mailbox. A mailbox in a tenant has no server, login nor password of its own. */
export interface BulkInput {
	serverId?: number | null;
	/** The new domain, without "@"; empty keeps it. */
	domain?: string;
	password?: string;
	options?: Partial<AccountOptions>;
}

const swapDomain = (value: string, domain: string) => (value.includes('@') ? `${value.slice(0, value.lastIndexOf('@'))}@${domain}` : value);

/** The PUT /accounts/{id} body, null when nothing applies to this mailbox. */
export function bulkBody(a: Pick<Account, 'email' | 'login' | 'target'>, input: BulkInput): Record<string, unknown> | null {
	const tenant = tenantOf(a) != null;
	const body: Record<string, unknown> = {};
	if (input.serverId && !tenant) body.server_id = input.serverId;
	if (input.domain) {
		body.email = swapDomain(a.email, input.domain);
		if (!tenant && a.login && a.login.includes('@')) body.login = swapDomain(a.login, input.domain);
	}
	if (input.password && !tenant) body.password = input.password;
	if (input.options && Object.keys(input.options).length) body.options = input.options;
	return Object.keys(body).length ? body : null;
}

/** The valid files another file can be compared with, by name: not the mailbox's own. */
export function otherFiles(psts: Iterable<Pick<Pst, 'id' | 'filename' | 'status'>>, own: number | null | undefined): Pick<Pst, 'id' | 'filename' | 'status'>[] {
	return [...psts].filter((p) => p.status === 'valid' && p.id !== own).sort((a, b) => a.filename.localeCompare(b.filename));
}

/** How a probe reads: not run, passed, passed with a reservation, failed. */
export type ProbeLook = 'none' | 'ok' | 'warning' | 'failed';
export function probeLook(probe: { ok: boolean; warning?: boolean | string | null } | null | undefined): ProbeLook {
	if (!probe) return 'none';
	if (!probe.ok) return 'failed';
	return probe.warning ? 'warning' : 'ok';
}
