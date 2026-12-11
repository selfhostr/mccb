import { describe, expect, it } from 'vitest';
import { ApiError } from '../../src/lib/api/client.ts';
import type { Account } from '../../src/lib/api/types.ts';
import { addressAt, bulkBody, destinationOptions, findMailbox, mailboxExists, onDestination, otherFiles, probeLook, rootFolderChanged, takesFile, tenantOf } from '../../src/lib/logic/destination.ts';
import { emptyForm, fillBody, fillFile } from '../../src/lib/logic/fill.ts';

type A = Pick<Account, 'id' | 'server_id' | 'email' | 'login' | 'target' | 'source' | 'pst_id'>;
const onServer = (id: number, email: string, server = 1, over: Partial<A> = {}): A => ({ id, server_id: server, email, login: email, target: { kind: null, config: {}, has_secret: false }, pst_id: null, ...over });
const inTenant = (id: number, email: string, tenant = 7, mailbox = email, over: Partial<A> = {}): A => ({
	id,
	server_id: 1000 + tenant,
	email,
	login: email,
	target: { kind: 'm365_graph', config: { mailbox }, has_secret: true, connection: { id: tenant, name: 'Contoso', kind: 'm365_graph' } },
	pst_id: null,
	...over
});

describe('destination', () => {
	it('knows a mailbox in a tenant and the address it has there', () => {
		expect(tenantOf(inTenant(1, 'ann@contoso.example'))).toBe(7);
		expect(tenantOf(onServer(1, 'ann@example.com'))).toBeNull();
		expect(addressAt(inTenant(1, 'ann@old.example', 7, 'Ann@Contoso.example'))).toBe('ann@contoso.example');
		expect(addressAt(onServer(1, 'Bob@Example.com'))).toBe('bob@example.com');
		expect(onDestination(inTenant(1, 'a@x'), { tenant: 7 })).toBe(true);
		expect(onDestination(inTenant(1, 'a@x'), { tenant: 8 })).toBe(false);
		expect(onDestination(onServer(1, 'a@x', 2), { server: 2 })).toBe(true);
	});

	it('finds the mailbox an address already has at a destination, case aside', () => {
		const list = [onServer(1, 'alice@example.com'), onServer(2, 'alice@example.com', 2), inTenant(3, 'ann@old.example', 7, 'ann@contoso.example')];
		expect(findMailbox(list, { server: 1 }, ' ALICE@example.com ')?.id).toBe(1);
		expect(findMailbox(list, { server: 2 }, 'alice@example.com')?.id).toBe(2);
		expect(findMailbox(list, { server: 3 }, 'alice@example.com')).toBeNull();
		// In a tenant: the mailbox counts, the address of the row too.
		expect(findMailbox(list, { tenant: 7 }, 'Ann@Contoso.example')?.id).toBe(3);
		expect(findMailbox(list, { tenant: 7 }, 'ann@old.example')?.id).toBe(3);
		expect(findMailbox(list, { tenant: 8 }, 'ann@contoso.example')).toBeNull();
		expect(findMailbox(list, { server: 1 }, '  ')).toBeNull();
	});

	it('takes a file when its source is a file or nothing', () => {
		expect(takesFile({ source: undefined })).toBe(true);
		expect(takesFile({ source: { kind: 'pst', config: {}, has_secret: false } })).toBe(true);
		expect(takesFile({ source: { kind: 'imap', config: {}, has_secret: true } })).toBe(false);
	});

	it('reads the 409 of an address that already has a mailbox, and the root folder question', () => {
		const taken = new ApiError(409, 'exists', { detail: { msg: 'exists', code: 'mailbox_exists', account_id: 4, pst_id: 2 } });
		expect(mailboxExists(taken)).toEqual({ account_id: 4, pst_id: 2 });
		expect(mailboxExists(new ApiError(409, 'x', { detail: { code: 'mailbox_exists', account_id: 4 } }))).toEqual({ account_id: 4, pst_id: null });
		expect(mailboxExists(new ApiError(409, 'a job is active', { detail: 'a job is active' }))).toBeNull();
		expect(mailboxExists(new ApiError(422, 'x', { detail: { code: 'mailbox_exists', account_id: 4 } }))).toBeNull();
		expect(mailboxExists(new Error('x'))).toBeNull();
		expect(rootFolderChanged(new ApiError(409, 'x', { detail: { code: 'root_folder_changed', msg: 'x' } }))).toBe(true);
		expect(rootFolderChanged(taken)).toBe(false);
	});

	it('lists the tenants written to after the servers in the filter, once each', () => {
		const servers = [{ id: 1, name: 'Production' }];
		const accounts = [onServer(1, 'a@x'), inTenant(2, 'b@x', 9), inTenant(3, 'c@x', 9), inTenant(4, 'd@x', 4)];
		accounts[3].target = { ...accounts[3].target!, connection: { id: 4, name: 'Adatum', kind: 'm365_graph' } };
		expect(destinationOptions(servers, accounts)).toEqual([
			{ id: 1, name: 'Production', tenant: false },
			{ id: 1004, name: 'Adatum', tenant: true },
			{ id: 1009, name: 'Contoso', tenant: true }
		]);
	});

	it('bulk edit: no server, login nor password for a mailbox in a tenant', () => {
		const input = { serverId: 2, domain: 'new.example', password: 'pw', options: { mail: false } };
		expect(bulkBody(onServer(1, 'a@old.example', 1, { login: 'a@old.example' }), input)).toEqual({ server_id: 2, email: 'a@new.example', login: 'a@new.example', password: 'pw', options: { mail: false } });
		expect(bulkBody(inTenant(2, 'b@old.example'), input)).toEqual({ email: 'b@new.example', options: { mail: false } });
		// Only what does not apply: nothing to send.
		expect(bulkBody(inTenant(2, 'b@old.example'), { serverId: 2, password: 'pw' })).toBeNull();
		expect(bulkBody(onServer(1, 'a@x'), {})).toBeNull();
	});

	it('offers the other valid files, by name', () => {
		const psts = [
			{ id: 1, filename: 'b.pst', status: 'valid' as const },
			{ id: 2, filename: 'a.ost', status: 'valid' as const },
			{ id: 3, filename: 'c.pst', status: 'invalid' as const }
		];
		expect(otherFiles(psts, 1).map((p) => p.id)).toEqual([2]);
		expect(otherFiles(psts, null).map((p) => p.id)).toEqual([2, 1]);
	});

	it('reads a probe that passed with a warning apart', () => {
		expect(probeLook(undefined)).toBe('none');
		expect(probeLook({ ok: false })).toBe('failed');
		expect(probeLook({ ok: false, warning: true })).toBe('failed');
		expect(probeLook({ ok: true })).toBe('ok');
		expect(probeLook({ ok: true, warning: 'missing Mail.ReadWrite' })).toBe('warning');
		expect(probeLook({ ok: true, warning: true })).toBe('warning');
	});

	it('fill: compares with another file when asked, and says which', () => {
		const form = { ...emptyForm(new Date('2026-01-02T00:00:00Z')), into: 'original' as const };
		expect(fillBody([3], form, true, 5)).toEqual({ account_ids: [3], mode: 'fill', dry_run: true, fill: { scope: 'mailbox', into: 'original' }, pst_id: 5 });
		expect(fillBody([3], form)).not.toHaveProperty('pst_id');
		expect(fillFile(null)).toBeNull();
		expect(fillFile({ options: form as never, dry_run: true, pst_id: 5, pst: { id: 5, filename: 'ann.ost' } })).toEqual({ id: 5, filename: 'ann.ost' });
		expect(fillFile({ options: form as never, dry_run: true, pst_id: 5 })).toEqual({ id: 5, filename: '' });
	});
});
