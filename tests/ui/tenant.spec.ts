import { expect, mock, noOverflow, ready, row, test } from './helpers';
import type { Page } from './helpers';

test.use({ viewport: { width: 1280, height: 900 } });

const state = (page: Page) => mock(page.request, 'state');
const pair = (page: Page, mailbox: string) => page.locator(`[data-testid="tenant-row"][data-mailbox="${mailbox}"]`);
const chip = (page: Page, name: string) => page.getByTestId(`tenant-chip-${name}`);
/** The one add button, then the Microsoft 365 tile of the picker. */
const addTenant = async (page: Page) => {
	await page.getByTestId('server-add').click();
	await page.getByRole('dialog').locator('[data-kind="m365"]').click();
};
const MATCH = '/tenants/1/migrate?server=3';

test.describe('Microsoft 365 tenants', () => {
	test.beforeEach(async ({ signedIn, page }) => {
		void signedIn;
		await mock(page.request, 'reset', { tenant: true });
	});

	test('Servers: the tenant is listed, its test names the missing optional permission', async ({ page }) => {
		await ready(page, '/servers');
		const item = page.locator('[data-source="Contoso"]');
		await expect(item).toBeVisible();
		await expect(item.getByTestId('source-verdict')).toContainText('Verified');
		await item.getByRole('button', { name: 'Test Contoso' }).click();
		const tasks = item.locator('[data-check="tasks"]');
		await expect(tasks).toBeVisible();
		await expect(tasks).toContainText('Optional');
		await expect(tasks).toContainText('Tasks.Read.All');
		expect((await state(page)).sourceTests).toHaveLength(1);
	});

	test('Servers: add a tenant, test it before saving, a wrong secret is said in plain text', async ({ page }) => {
		await ready(page, '/servers');
		await addTenant(page);
		const dialog = page.getByRole('dialog');
		await dialog.getByTestId('source-name').fill('Fabrikam');
		await dialog.getByText('Enter the app details by hand').click();
		await dialog.locator('[data-field="tenant_id"]').fill('11111111-2222-3333-4444-555555555555');
		await dialog.locator('[data-field="client_id"]').fill('66666666-7777-8888-9999-000000000000');
		await dialog.getByLabel('Client secret').fill('wrong-secret');
		await dialog.getByTestId('source-test').click();
		await expect(dialog.locator('[data-check="token"]')).toContainText('Wrong or expired client secret');
		await dialog.getByLabel('Client secret').fill('full-secret');
		await dialog.getByTestId('source-test').click();
		await expect(dialog.locator('[data-check="tasks"]')).toContainText('OK');
		await dialog.getByTestId('source-save').click();
		await expect(page.getByRole('dialog')).toHaveCount(0);
		await expect(page.locator('[data-source="Fabrikam"]')).toBeVisible();
		// The secret never comes back.
		const list = await (await page.request.get('/api/source-connections')).text();
		expect(list).not.toContain('full-secret');
		expect(list).not.toContain('wrong-secret');
	});

	test('Connect with Microsoft: code, live steps, check list, then the matching screen', async ({ page }) => {
		await ready(page, '/servers');
		await addTenant(page);
		const dialog = page.getByRole('dialog');
		await expect(dialog.getByTestId('provision-connect')).toBeVisible();
		// The manual fields are folded away.
		await expect(dialog.locator('[data-field="tenant_id"]')).toBeHidden();
		await dialog.getByTestId('source-name').fill('Fabrikam');
		await dialog.getByTestId('provision-connect').click();
		await expect(dialog.getByTestId('provision-code')).toHaveText('ABCD-EFGH');
		await expect(dialog.getByTestId('provision-notice')).toContainText('Microsoft Graph Command Line Tools');
		await expect(dialog.getByTestId('provision-steps').locator('[data-step="signin"]')).toHaveAttribute('data-state', 'current');
		await page.context().route('https://microsoft.com/**', (route) => route.fulfill({ status: 200, contentType: 'text/html', body: '<title>sign-in</title>' }));
		const popup = page.waitForEvent('popup');
		await dialog.getByTestId('provision-open').click();
		const tab = await popup;
		await tab.waitForLoadState();
		expect(tab.url()).toContain('microsoft.com/devicelogin');
		await expect(dialog.locator('[data-step="propagation"][data-state="current"]')).toBeVisible({ timeout: 20_000 });
		await expect(dialog.locator('[data-step="signin"]')).toHaveAttribute('data-state', 'done');
		await expect(dialog.getByTestId('provision-done')).toBeVisible({ timeout: 20_000 });
		await expect(dialog.locator('[data-check="tasks"]')).toContainText('OK');
		expect((await state(page)).provisionCalls).toEqual([{ cloud: 'global', name: 'Fabrikam', access: 'read' }]);
		await dialog.getByTestId('provision-migrate').click();
		await expect(page).toHaveURL(/\/tenants\/2\/migrate/);
	});

	test('Connect with Microsoft: an error is said, Retry restarts, Enter by hand opens the fields', async ({ page }) => {
		await mock(page.request, 'provision', { fail: 'admin' });
		await ready(page, '/servers');
		await addTenant(page);
		const dialog = page.getByRole('dialog');
		await dialog.getByTestId('provision-connect').click();
		// a translated sentence from error_code, the server's text below as the details
		await expect(dialog.getByTestId('error-summary')).toContainText('not an administrator', { timeout: 20_000 });
		await expect(dialog.getByTestId('provision-panel')).toHaveAttribute('data-error-code', 'not_admin');
		await expect(dialog.getByTestId('error-details')).toContainText('Graph 403 Authorization_RequestDenied');
		await mock(page.request, 'provision', { fail: null });
		await dialog.getByTestId('provision-retry').click();
		await expect(dialog.getByTestId('provision-code')).toBeVisible();
		await dialog.getByTestId('provision-cancel').click();
		await expect(dialog.getByTestId('provision-connect')).toBeVisible();
		await mock(page.request, 'provision', { fail: 'expired' });
		await dialog.getByTestId('provision-connect').click();
		await expect(dialog.getByTestId('error-summary')).toHaveText('The code expired. Start again.', { timeout: 20_000 });
		await dialog.getByTestId('provision-manual').click();
		await expect(dialog.locator('[data-field="tenant_id"]')).toBeVisible();
		await expect(dialog.getByTestId('provision-panel')).toHaveCount(0);
	});

	test('Connect with Microsoft: a flow lost to a restart (404) or no answer at all says mccb no longer responds', async ({ page }) => {
		await mock(page.request, 'provision', { fail: 'lost' });
		await ready(page, '/servers');
		await addTenant(page);
		const dialog = page.getByRole('dialog');
		await dialog.getByTestId('provision-connect').click();
		await expect(dialog.getByTestId('error-summary')).toHaveText('mccb no longer responds (restarted?). Start again.', { timeout: 20_000 });
		await expect(dialog.getByTestId('error-details')).toHaveCount(0);
		await mock(page.request, 'provision', { fail: null });
		await page.route('**/api/source-connections/provision/*', (route) => (route.request().method() === 'GET' ? route.abort('connectionrefused') : route.fallback()));
		await dialog.getByTestId('provision-retry').click();
		await expect(dialog.getByTestId('provision-code')).toBeVisible();
		await expect(dialog.getByTestId('error-summary')).toHaveText('mccb no longer responds (restarted?). Start again.', { timeout: 20_000 });
		await expect(dialog.getByRole('alert')).not.toContainText('Failed to fetch');
	});

	test('Connect with Microsoft: permissions still propagating is a warning with Test again, not Retry', async ({ page }) => {
		await mock(page.request, 'provision', { fail: 'propagation' });
		await ready(page, '/servers');
		await addTenant(page);
		const dialog = page.getByRole('dialog');
		await dialog.getByTestId('provision-connect').click();
		await expect(dialog.getByTestId('provision-pending')).toContainText('still activating', { timeout: 20_000 });
		await expect(dialog.getByTestId('provision-pending-details')).toContainText('run Test again later');
		await expect(dialog.getByTestId('provision-retry')).toHaveCount(0);
		await expect(dialog.locator('[data-check="token"]')).toBeVisible();
		await dialog.getByTestId('provision-test-again').click();
		await expect(dialog.locator('[data-check="tasks"]')).toContainText('OK');
	});

	test('Connect with Microsoft is hidden when the server has no bootstrap app', async ({ page }) => {
		await mock(page.request, 'reset', { tenant: true, provision: false });
		await ready(page, '/servers');
		await addTenant(page);
		const dialog = page.getByRole('dialog');
		await expect(dialog.getByTestId('provision-connect')).toHaveCount(0);
		await expect(dialog.locator('[data-field="tenant_id"]')).toBeVisible();
	});

	test('the tenant dialog says its field labels in the language of the UI', async ({ page }) => {
		await ready(page, '/servers');
		// Edit is a button of the row, not an entry of its menu.
		await page.locator('[data-source="Contoso"]').getByRole('button', { name: 'Edit Contoso' }).click();
		await expect(page.getByRole('dialog')).toContainText('Directory (tenant) ID of the Entra application.');
	});

	test('a tenant made by Connect with Microsoft offers to remove the app from the tenant', async ({ page }) => {
		await ready(page, '/servers');
		await page.getByRole('button', { name: 'Actions for Contoso' }).click();
		await expect(page.getByRole('menuitem', { name: 'Remove the app from the tenant' })).toHaveCount(0);
		await page.keyboard.press('Escape');
		await addTenant(page);
		let dialog = page.getByRole('dialog');
		await dialog.getByTestId('provision-connect').click();
		await expect(dialog.getByTestId('provision-done')).toBeVisible({ timeout: 20_000 });
		await dialog.getByTestId('provision-close').click();
		await expect(page.getByRole('dialog')).toHaveCount(0);
		await page.getByRole('button', { name: 'Actions for Fabrikam' }).click();
		await page.getByRole('menuitem', { name: 'Remove the app from the tenant' }).click();
		dialog = page.getByRole('dialog');
		await expect(dialog.getByTestId('provision-code')).toBeVisible();
		await expect(dialog.locator('[data-step="remove"]')).toBeVisible();
		await expect(dialog.getByTestId('provision-done')).toContainText('removed', { timeout: 20_000 });
		await dialog.getByTestId('provision-close').click();
		await page.getByRole('button', { name: 'Actions for Fabrikam' }).click();
		await expect(page.getByRole('menuitem', { name: 'Remove the app from the tenant' })).toHaveCount(0);
	});

	test('Servers: a tenant with linked mailboxes cannot be deleted', async ({ page }) => {
		await ready(page, '/servers');
		await page.getByRole('button', { name: 'Actions for Contoso' }).click();
		await page.getByRole('menuitem', { name: 'Delete' }).click();
		// No question to answer: the dialog says what to detach first, and its Delete button is off.
		const dialog = page.getByRole('dialog');
		await expect(dialog).toContainText('Detach the');
		await expect(dialog).toContainText('mailboxes linked to this tenant first');
		await expect(dialog.getByTestId('source-delete-blocked')).toBeDisabled();
		await dialog.getByRole('button', { name: 'Cancel' }).click();
		await expect(page.getByRole('dialog')).toHaveCount(0);
		await expect(page.locator('[data-source="Contoso"]')).toBeVisible();
	});

	test('the row menu goes to the matching screen', async ({ page }) => {
		await ready(page, '/servers');
		await page.getByRole('button', { name: 'Actions for Contoso' }).click();
		await page.getByRole('menuitem', { name: 'Migrate mailboxes' }).click();
		await expect(page).toHaveURL(/\/tenants\/1\/migrate/);
		await expect(page.getByTestId('tenant-page')).toBeVisible();
	});

	test('the New migration dialog offers the tenant and leads to the matching screen', async ({ page }) => {
		await ready(page);
		await page.getByRole('button', { name: 'New migration', exact: true }).click();
		const dialog = page.getByRole('dialog');
		const tile = dialog.locator('[data-kind="connection-1"]');
		await expect(tile).toContainText('Contoso');
		await tile.click();
		await dialog.getByTestId('tenant-go').click();
		await expect(page).toHaveURL(/\/tenants\/1\/migrate/);
	});

	test('matching screen: every state, counters, filters', async ({ page }) => {
		await ready(page, MATCH);
		await expect(page.getByTestId('tenant-list')).toBeVisible();
		await expect(chip(page, 'ready')).toHaveText(/12/);
		await expect(chip(page, 'linked')).toHaveText(/2/);
		await expect(chip(page, 'no_target')).toHaveText(/1/);
		await expect(chip(page, 'no_source')).toHaveText(/2/);
		await expect(chip(page, 'other_source')).toHaveText(/1/);
		await expect(chip(page, 'conflict')).toHaveText(/1/);

		await expect(pair(page, 'camille.dupont@contoso.example')).toHaveAttribute('data-state', 'ready');
		await expect(pair(page, 'hugo.martin@contoso.example')).toHaveAttribute('data-state', 'linked');
		await expect(pair(page, 'hugo.martin@contoso.example').getByTestId('tenant-job')).toBeVisible();
		await expect(pair(page, 'nathan.petit@contoso.example')).toHaveAttribute('data-state', 'other_source');
		await expect(pair(page, 'jules.moreau@contoso.example')).toHaveAttribute('data-state', 'no_target');
		await expect(pair(page, 'theo.blanc@contoso.example')).toHaveAttribute('data-state', 'conflict');
		await expect(pair(page, 'theo.blanc@contoso.example')).toContainText('alice.martin@contoso.example');
		await expect(page.locator('[data-testid="tenant-row"][data-state="no_source"]')).toHaveCount(2);
		await expect(pair(page, 'a.laurent@contoso.example')).toContainText('via alias');
		await expect(pair(page, 'marc.fabre@contoso.example')).toContainText('Sign-in disabled');
		await expect(pair(page, 'support@contoso.example')).toContainText('Shared');

		// Only a ready or linked pair has a checkbox.
		await expect(pair(page, 'camille.dupont@contoso.example').getByTestId('tenant-tick')).toBeChecked();
		await expect(pair(page, 'nathan.petit@contoso.example').getByTestId('tenant-tick')).toHaveCount(0);
		await expect(pair(page, 'theo.blanc@contoso.example').getByTestId('tenant-tick')).toHaveCount(0);

		// Coverage: the tenant did not grant tasks, the server has DAV.
		const cov = pair(page, 'camille.dupont@contoso.example').getByTestId('tenant-coverage');
		await expect(cov.locator('[data-kind="calendar"]')).toHaveAttribute('data-cov', 'on');
		await expect(cov.locator('[data-kind="tasks"]')).toHaveAttribute('data-cov', 'no_permission');
		await expect(page.getByTestId('tenant-tasks-info')).toBeVisible();
		await expect(pair(page, 'chloe.robert@contoso.example').getByTestId('tenant-coverage').locator('[data-kind="calendar"]')).toHaveAttribute('data-cov', 'off');
		await expect(page.getByTestId('tenant-no-dav')).toHaveCount(0);
		await expect(page.getByTestId('tenant-hidden')).toContainText('1 guests');

		// A chip filters, a second click clears it.
		await chip(page, 'conflict').click();
		await expect(page.getByTestId('tenant-row')).toHaveCount(1);
		await chip(page, 'conflict').click();
		await expect(page.getByTestId('tenant-row')).not.toHaveCount(1);

		// Search.
		await page.getByTestId('tenant-q').fill('support');
		await expect(page.getByTestId('tenant-row')).toHaveCount(1);
		await page.getByTestId('tenant-q').fill('');
	});

	test('rooms and equipment stay behind their toggle', async ({ page }) => {
		await ready(page, MATCH);
		await expect(pair(page, 'room.paris@contoso.example')).toHaveCount(0);
		await page.getByRole('checkbox', { name: /Rooms and equipment/ }).check();
		await expect(pair(page, 'room.paris@contoso.example')).toHaveAttribute('data-state', 'no_target');
		await expect(pair(page, 'room.paris@contoso.example')).toContainText('Room');
		await expect(pair(page, 'projector@contoso.example')).toContainText('Equipment');
	});

	test('a server without DAV gets the loud banner', async ({ page }) => {
		await ready(page, '/tenants/1/migrate?server=2');
		const banner = page.getByTestId('tenant-no-dav');
		await expect(banner).toBeVisible();
		await expect(banner).toContainText('will NOT be migrated');
		await expect(pair(page, 'camille.dupont@contoso.example').getByTestId('tenant-coverage').locator('[data-kind="calendar"]')).toHaveAttribute('data-cov', 'no_dav');
		// The confirm dialog repeats it.
		await page.getByTestId('tenant-start').click();
		await expect(page.getByTestId('tenant-start-dialog').getByRole('alert')).toContainText('will NOT be migrated');
	});

	test('tick, start, confirm: link and start in a named batch, the list opens on it', async ({ page }) => {
		await ready(page, MATCH);
		await expect(page.getByTestId('tenant-bar-summary')).toContainText('12 selected');
		await expect(page.getByTestId('tenant-resync')).toBeDisabled();
		// The reason is written next to the disabled button, not only in a tooltip.
		await expect(page.getByTestId('tenant-resync-reason')).toContainText('tick only linked rows');
		await page.getByTestId('tenant-start').click();
		const dialog = page.getByTestId('tenant-start-dialog');
		await expect(dialog.getByTestId('tenant-batch-name')).toHaveValue(/Contoso to Yeti \(Contoso\)/);
		await dialog.getByTestId('tenant-batch-name').fill('Contoso wave 1');
		await page.getByTestId('tenant-start-confirm').click();
		await expect(page).toHaveURL(/\/\?batch=\d+/);
		const { linkCalls } = await state(page);
		expect(linkCalls).toHaveLength(1);
		expect(linkCalls[0]).toMatchObject({ server_id: 3, start: true, batch_name: 'Contoso wave 1', mode: 'full' });
		expect(linkCalls[0].links).toHaveLength(12);
		expect(JSON.stringify(linkCalls)).not.toContain('secret');
	});

	test('tick all ready button, then untick one row', async ({ page }) => {
		await ready(page, MATCH);
		await pair(page, 'camille.dupont@contoso.example').getByTestId('tenant-tick').uncheck();
		await expect(page.getByTestId('tenant-bar-summary')).toContainText('11 selected');
		await page.getByTestId('tenant-tick-ready').click();
		await expect(page.getByTestId('tenant-bar-summary')).toContainText('12 selected');
	});

	test('final resync is only offered when every ticked row is linked', async ({ page }) => {
		await ready(page, MATCH);
		await expect(page.getByTestId('tenant-resync')).toBeDisabled();
		await chip(page, 'linked').click();
		// Only linked rows are shown: "Tick all ready" has nothing to tick, and stays in place, disabled.
		await expect(page.getByTestId('tenant-tick-ready')).toBeDisabled();
		await page.getByTestId('tenant-tick-all').check();
		await expect(page.getByTestId('tenant-bar-summary')).toContainText('2 selected');
		await expect(page.getByTestId('tenant-resync')).toBeEnabled();
		await expect(page.getByTestId('tenant-resync-reason')).toHaveCount(0);
		await page.getByTestId('tenant-resync').click();
		await page.getByTestId('tenant-start-confirm').click();
		await expect(page).toHaveURL(/\/\?batch=\d+/);
		const { linkCalls } = await state(page);
		expect(linkCalls[0]).toMatchObject({ mode: 'delta', start: true });
		expect(linkCalls[0].links).toHaveLength(2);
	});

	test('a tenant that refuses the listing: its message in an error panel', async ({ page }) => {
		await mock(page.request, 'reset', { tenant: true, tenantFail: 'Missing application permission User.Read.All' });
		await ready(page, MATCH);
		await expect(page.getByRole('alert').filter({ hasText: 'Missing application permission User.Read.All' })).toBeVisible();
		await expect(page.getByTestId('tenant-list')).toHaveCount(0);
	});

	test('nothing linked: the dialog stays open with the reason, the row shows its own', async ({ page }) => {
		await ready(page, MATCH);
		const row = pair(page, 'camille.dupont@contoso.example');
		const id = Number(await row.getAttribute('data-account-id'));
		await page.route('**/api/source-connections/1/link', (route) =>
			route.fulfill({ status: 409, contentType: 'application/json', body: JSON.stringify({ detail: { msg: 'no mailbox linked', errors: [{ account_id: id, msg: 'a job is active for this mailbox' }] } }) })
		);
		await page.getByTestId('tenant-start').click();
		await page.getByTestId('tenant-start-confirm').click();
		const dialog = page.getByTestId('tenant-start-dialog');
		await expect(dialog).toBeVisible();
		await expect(page.getByRole('dialog').getByRole('alert').filter({ hasText: 'a job is active for this mailbox' })).toBeVisible();
		await expect(row.getByTestId('tenant-row-problem')).toContainText('a job is active');
		await expect(page).toHaveURL(/\/tenants\/1\/migrate/);
	});

	test('Servers: DAV answers while switched off -> offered, one click enables it', async ({ page }) => {
		const made = await page.request.post('/api/servers', { data: { name: 'Acme', imap_host: 'dav.acme.test', dav_enabled: false } });
		expect(made.ok()).toBeTruthy();
		await ready(page, '/servers');
		const row = page.locator('[data-server="Acme"]');
		const found = row.getByTestId('server-dav-found');
		await expect(found).toBeVisible();
		await row.getByTestId('server-enable-dav').click();
		await expect(found).toHaveCount(0);
		await expect(row.getByTestId('server-dav')).toBeVisible();
		const servers = await (await page.request.get('/api/servers')).json();
		expect(servers.find((x: { name: string }) => x.name === 'Acme').dav_enabled).toBe(true);
	});

	test('choose a destination by hand: it lasts after a reload, then goes back to automatic', async ({ page }) => {
		await ready(page, MATCH);
		const jules = pair(page, 'jules.moreau@contoso.example');
		await expect(jules).toHaveAttribute('data-state', 'no_target');
		await jules.getByTestId('tenant-pick').click();
		const dialog = page.getByTestId('tenant-pick-dialog');
		const option = (email: string) => dialog.locator(`[data-testid="tenant-pick-option"][data-email="${email}"]`);
		// Boxes another mailbox receives are shown, not offered.
		await expect(option('camille.dupont@contoso.example')).toHaveAttribute('data-blocked', 'taken');
		await expect(option('camille.dupont@contoso.example').getByRole('radio')).toBeDisabled();
		await dialog.getByTestId('tenant-pick-q').fill('stagiaire');
		await expect(dialog.getByTestId('tenant-pick-option')).toHaveCount(1);
		await option('stagiaire@contoso.example').click();
		await page.getByTestId('tenant-pick-confirm').click();
		await expect(dialog).toHaveCount(0);

		await expect(jules).toHaveAttribute('data-account', 'stagiaire@contoso.example');
		await expect(jules).toHaveAttribute('data-state', 'ready');
		await expect(jules.getByTestId('tenant-manual')).toBeVisible();
		await expect(jules.getByTestId('tenant-tick')).toBeChecked();
		await expect(chip(page, 'no_target')).toHaveText(/0/);
		await expect(chip(page, 'no_source')).toHaveText(/1/);
		const { linkCalls } = await state(page);
		expect(linkCalls.at(-1)).toMatchObject({ server_id: 3, links: [{ manual: true }] });
		expect(linkCalls.at(-1).start).toBeFalsy();

		await page.reload();
		await expect(jules).toHaveAttribute('data-account', 'stagiaire@contoso.example');
		await expect(jules.getByTestId('tenant-manual')).toBeVisible();

		await jules.getByTestId('tenant-pick-reset').click();
		await expect(jules).toHaveAttribute('data-state', 'no_target');
		await expect(page.locator('[data-testid="tenant-row"][data-account="stagiaire@contoso.example"]')).toHaveAttribute('data-state', 'no_source');
	});

	test('phone: a new box typed in the picker becomes the destination', async ({ page }) => {
		await page.setViewportSize({ width: 390, height: 800 });
		await ready(page, MATCH);
		const camille = pair(page, 'camille.dupont@contoso.example');
		await camille.getByTestId('tenant-pick').click();
		const dialog = page.getByTestId('tenant-pick-dialog');
		await dialog.getByTestId('tenant-pick-q').fill('test@example.com');
		await dialog.getByTestId('tenant-pick-new').click();
		await expect(dialog.getByTestId('tenant-pick-email')).toHaveValue('test@example.com');
		await dialog.getByTestId('tenant-pick-password').fill('pw-test');
		await noOverflow(page);
		await page.getByTestId('tenant-pick-confirm').click();
		await expect(dialog).toHaveCount(0);
		await expect(camille).toHaveAttribute('data-account', 'test@example.com');
		await expect(camille.getByTestId('tenant-manual')).toBeVisible();
		await expect(page.locator('[data-testid="tenant-row"][data-account="camille.dupont@contoso.example"]')).toHaveAttribute('data-state', 'no_source');
		const accounts = await (await page.request.get('/api/accounts?server_id=3')).json();
		expect(accounts.some((a: { email: string }) => a.email === 'test@example.com')).toBe(true);
		await noOverflow(page);
	});

	test('one box, one mailbox: the destination of another mailbox is refused', async ({ page }) => {
		await ready(page, MATCH);
		await pair(page, 'jules.moreau@contoso.example').getByTestId('tenant-pick').click();
		const dialog = page.getByTestId('tenant-pick-dialog');
		const hugo = dialog.locator('[data-testid="tenant-pick-option"][data-email="hugo.martin@contoso.example"]');
		await expect(hugo).toContainText('Already the destination of hugo.martin@contoso.example');
		await expect(hugo.getByRole('radio')).toBeDisabled();
		// Typed by hand, the same box is refused too, in words.
		await dialog.getByTestId('tenant-pick-new').click();
		await dialog.getByTestId('tenant-pick-email').fill('Hugo.Martin@contoso.example');
		await dialog.getByTestId('tenant-pick-password').fill('pw');
		await page.getByTestId('tenant-pick-confirm').click();
		await expect(dialog.getByRole('alert')).toContainText('already in the list');
		await expect(dialog).toBeVisible();
		// The API refuses it as well: a linked box keeps its mailbox.
		const accounts = await (await page.request.get('/api/accounts?server_id=3')).json();
		const id = accounts.find((a: { email: string }) => a.email === 'hugo.martin@contoso.example').id;
		const match = await (await page.request.get('/api/source-connections/1/match?server_id=3')).json();
		const jules = match.rows.find((r: { mailbox: { mail: string } | null }) => r.mailbox?.mail === 'jules.moreau@contoso.example').mailbox.id;
		const res = await page.request.post('/api/source-connections/1/link', { data: { server_id: 3, links: [{ account_id: id, mailbox_id: jules, manual: true }] } });
		expect(res.status()).toBe(409);
		expect(JSON.stringify(await res.json())).toContain('already the destination of hugo.martin@contoso.example');
	});

	test('a tenant as destination: New migration offers it next to the servers and asks the mailbox address only', async ({ page }) => {
		await ready(page);
		await page.getByRole('button', { name: 'New migration', exact: true }).click();
		const dialog = page.getByRole('dialog');
		const to = dialog.getByRole('radiogroup', { name: 'To', exact: true });
		await to.locator('[data-kind="tenant-1"]').click();
		await expect(dialog.getByTestId('to-tenant-hint')).toContainText('Contoso');
		// No destination password nor login: the tenant holds the credentials.
		await expect(dialog.getByLabel('Destination password')).toHaveCount(0);
		await dialog.getByRole('textbox', { name: 'Source login' }).fill('ann@legacy.example');
		await dialog.getByLabel('Source password').fill('old-pw');
		await dialog.getByRole('textbox', { name: 'Mailbox address in the tenant' }).fill('ann@contoso.example');
		await dialog.getByTestId('new-submit').click();
		await expect(dialog).toHaveCount(0);
		const panel = page.getByTestId('job-panel');
		await expect(panel.getByTestId('step-to')).toContainText('Destination: tenant Contoso, mailbox ann@contoso.example');
		const ann = (await state(page)).accounts.find((a: { email: string }) => a.email === 'ann@contoso.example');
		expect(ann.target).toMatchObject({ kind: 'm365_graph', connection: { id: 1, name: 'Contoso' }, config: { mailbox: 'ann@contoso.example' } });
		expect(ann.has_password).toBe(false);
		// The route dialog says where it goes, and keeps it there.
		await panel.getByTestId('account-route').click();
		const route = page.getByRole('dialog');
		await expect(route.getByTestId('route-target-disclosure')).toContainText('Destination: tenant Contoso, mailbox ann@contoso.example');
	});

	test('Grant write access: a tenant connected read only gains the write permissions on the same app', async ({ page }) => {
		await ready(page, '/servers');
		await addTenant(page);
		const dialog = page.getByRole('dialog');
		await dialog.getByTestId('source-name').fill('Fabrikam');
		await expect(dialog.getByTestId('provision-access')).toHaveValue('read');
		await dialog.getByTestId('provision-connect').click();
		await expect(dialog.getByTestId('provision-done')).toBeVisible({ timeout: 20_000 });
		await dialog.getByTestId('provision-close').click();
		const item = page.locator('[data-source="Fabrikam"]');
		await expect(item.getByTestId('source-access')).toHaveText('Read only');
		await item.getByRole('button', { name: 'Actions for Fabrikam' }).click();
		await page.getByRole('menuitem', { name: 'Grant write access' }).click();
		const grant = page.getByRole('dialog');
		await expect(grant).toContainText('No new app, no new secret');
		await expect(grant.getByTestId('provision-code')).toHaveText('ABCD-EFGH');
		await expect(grant.getByTestId('provision-done')).toHaveText('Write access granted', { timeout: 20_000 });
		await grant.getByTestId('provision-close').click();
		await expect(item.getByTestId('source-access')).toHaveText('Read and write');
		expect((await state(page)).provisionCalls.at(-1)).toMatchObject({ grant: true, connectionId: 2 });
	});

	test('Grant write access refused: the application in use is no longer the one created, said in words', async ({ page }) => {
		await ready(page, '/servers');
		await addTenant(page);
		const dialog = page.getByRole('dialog');
		await dialog.getByTestId('source-name').fill('Fabrikam');
		await dialog.getByTestId('provision-connect').click();
		await expect(dialog.getByTestId('provision-done')).toBeVisible({ timeout: 20_000 });
		await dialog.getByTestId('provision-close').click();
		await mock(page.request, 'provision', { fail: 'app_changed' });
		const item = page.locator('[data-source="Fabrikam"]');
		await item.getByRole('button', { name: 'Actions for Fabrikam' }).click();
		await page.getByRole('menuitem', { name: 'Grant write access' }).click();
		const grant = page.getByRole('dialog');
		await expect(grant.getByTestId('provision-panel')).toHaveAttribute('data-error-code', 'app_changed', { timeout: 20_000 });
		await expect(grant.getByTestId('error-summary')).toContainText('is no longer the one this connection uses');
		await expect(grant.getByTestId('error-details')).toContainText('its client ID changed');
		await mock(page.request, 'provision', { fail: null });
		await expect(item.getByTestId('source-access')).toHaveText('Read only');
	});

	test('a PST and an OST of one mailbox: the second file goes to the existing tenant mailbox, the first one stays in its history', async ({ page }) => {
		const ann = await (await page.request.post('/api/accounts', { data: { target_connection_id: 1, email: 'ann@contoso.example' } })).json();
		expect((await page.request.put(`/api/accounts/${ann.id}/pst`, { data: { pst_id: 1 } })).ok()).toBe(true);
		// The API says which mailbox has the address, whatever its case.
		const dup = await page.request.post('/api/accounts', { data: { target_connection_id: 1, email: 'ANN@contoso.example' } });
		expect(dup.status()).toBe(409);
		expect((await dup.json()).detail).toMatchObject({ code: 'mailbox_exists', account_id: ann.id, pst_id: 1 });
		const before = (await state(page)).accounts.length;

		await ready(page, '/files');
		await page.locator('li[data-pst="bob.pst"]').getByTestId('pst-migrate').click();
		const dialog = page.getByRole('dialog');
		await dialog.getByTestId('migrate-servers').locator('[data-kind="tenant-1"]').click();
		// The mailboxes of the tenant that already have a file are offered apart.
		await expect(dialog.getByTestId('migrate-with-file')).toContainText('Add to an existing mailbox (1)');
		await dialog.getByTestId('migrate-dest-email').fill('Ann@Contoso.example');
		await expect(dialog.getByTestId('migrate-row-exists')).toContainText('A mailbox with this address already exists in Contoso.');
		const use = dialog.getByTestId('migrate-use-existing');
		await expect(use).toHaveText('Use this file for the existing mailbox (the history of alice.pst is kept)');
		await use.click();
		await expect(dialog.getByTestId('migrate-row-exists')).toHaveCount(0);
		await dialog.getByTestId('migrate-submit').click();
		await expect(page).toHaveURL(new RegExp(`account=${ann.id}`));
		const after = (await state(page)).accounts;
		expect(after).toHaveLength(before);
		expect(after.find((a: { id: number }) => a.id === ann.id).pst_id).toBe(2);
	});

	test('a mailbox already in the tenant, typed in New migration: the existing mailbox is used', async ({ page }) => {
		const ann = await (await page.request.post('/api/accounts', { data: { target_connection_id: 1, email: 'ann@contoso.example' } })).json();
		const before = (await state(page)).accounts.length;
		await ready(page);
		await page.getByRole('button', { name: 'New migration', exact: true }).click();
		const dialog = page.getByRole('dialog');
		await dialog.getByRole('radiogroup', { name: 'To', exact: true }).locator('[data-kind="tenant-1"]').click();
		await dialog.getByRole('textbox', { name: 'Source login' }).fill('ann@legacy.example');
		await dialog.getByLabel('Source password').fill('old-pw');
		await dialog.getByRole('textbox', { name: 'Mailbox address in the tenant' }).fill('ann@CONTOSO.example');
		await dialog.getByTestId('new-use-existing').click();
		await dialog.getByTestId('new-submit').click();
		await expect(dialog).toHaveCount(0);
		const after = (await state(page)).accounts;
		expect(after).toHaveLength(before);
		expect(after.find((a: { id: number }) => a.id === ann.id).source).toMatchObject({ kind: 'imap', config: { login: 'ann@legacy.example' } });
	});

	test('bulk edit: a mailbox in the tenant gets the new domain, never the server nor the password', async ({ page }) => {
		const ann = await (await page.request.post('/api/accounts', { data: { target_connection_id: 1, email: 'ann@contoso.example' } })).json();
		await ready(page);
		await row(page, 'alice@example.com').getByRole('checkbox').check();
		await row(page, 'ann@contoso.example').getByRole('checkbox').check();
		await page.getByTestId('bulk-edit').click();
		const dialog = page.getByRole('dialog');
		await expect(dialog.getByTestId('bulk-tenant')).toContainText('1 selected mailboxes are in a Microsoft 365 tenant');
		await dialog.getByLabel('Destination server').selectOption({ label: 'Staging' });
		await dialog.getByLabel('New domain of the addresses').fill('fabrikam.example');
		await dialog.getByLabel('Same password for all').fill('new-pw');
		await dialog.getByRole('button', { name: 'Apply to 2' }).click();
		await expect(dialog).toHaveCount(0);
		const { accountPuts, accounts } = await state(page);
		expect(accountPuts.find((p: { id: number }) => p.id === ann.id).body).toEqual({ email: 'ann@fabrikam.example' });
		expect(accountPuts.find((p: { id: number }) => p.id === 1).body).toMatchObject({ server_id: 2, email: 'alice@fabrikam.example', password: 'new-pw' });
		// The tenant mailbox was its address: it follows.
		expect(accounts.find((a: { id: number }) => a.id === ann.id).target.config.mailbox).toBe('ann@fabrikam.example');
	});

	test('a new root folder in the tenant asks whether everything is sent again', async ({ page }) => {
		const ann = await (await page.request.post('/api/accounts', { data: { target_connection_id: 1, email: 'ann@contoso.example' } })).json();
		await ready(page, `/?account=${ann.id}`);
		const panel = page.getByTestId('job-panel');
		await panel.getByTestId('account-route').click();
		const dialog = page.getByRole('dialog');
		await dialog.locator('[data-field="root_folder"]').fill('Archive');
		// The settings of the same tenant keep the history: no "everything is sent again" notice.
		await expect(dialog.getByTestId('route-resend')).toHaveCount(0);
		await dialog.getByTestId('route-save').click();
		const ask = dialog.getByTestId('route-root-ask');
		await expect(ask).toContainText('Send everything again under the new root folder?');
		await expect(ask.getByTestId('route-root-resend')).toHaveText('Send everything again');
		await ask.getByTestId('route-root-keep').click();
		await expect(dialog).toHaveCount(0);
		const calls = (await state(page)).routeCalls.filter((c: { id: number; role: string }) => c.id === ann.id && c.role === 'target');
		expect(calls.map((c: { body: { resend?: boolean } }) => c.body.resend)).toEqual([undefined, false]);
		expect(calls.at(-1).body.config.root_folder).toBe('Archive');
	});

	test('a tenant read only: the test works with a warning, said in words', async ({ page }) => {
		const ann = await (await page.request.post('/api/accounts', { data: { target_connection_id: 1, email: 'ann@contoso.example' } })).json();
		const result = await (await page.request.post(`/api/accounts/${ann.id}/test`)).json();
		expect(result.target).toMatchObject({ ok: true, warning: true });
		await ready(page, `/?account=${ann.id}`);
		const panel = page.getByTestId('job-panel');
		const cell = panel.getByTestId('test-result');
		await expect(cell).toContainText('Tenant: warning');
		await cell.click();
		const details = page.getByRole('dialog');
		await expect(details.getByTestId('test-warning')).toHaveText('Works, with a warning');
		await expect(details).toContainText('Mail.ReadWrite');
		await page.keyboard.press('Escape');
		await expect(details).toHaveCount(0);
		// The test of the route says the same.
		await panel.getByTestId('account-route').click();
		const route = page.getByRole('dialog');
		await route.getByTestId('route-target-test').click();
		await expect(route.getByTestId('route-target-result')).toHaveText('Works, with a warning');
		await expect(route.getByTestId('route-target-warning')).toContainText('Mail.ReadWrite');
	});

	test('the server filter lists the tenant mailboxes are written to', async ({ page }) => {
		await page.request.post('/api/accounts', { data: { target_connection_id: 1, email: 'ann@contoso.example' } });
		await ready(page, '/?server=1001');
		await expect(row(page, 'ann@contoso.example')).toBeVisible();
		await expect(row(page, 'alice@example.com')).toHaveCount(0);
	});

	test('phone: no horizontal scroll', async ({ page }) => {
		await page.setViewportSize({ width: 375, height: 800 });
		await ready(page, MATCH);
		await expect(page.getByTestId('tenant-list')).toBeVisible();
		await noOverflow(page);
	});
});
