import { expect, mock, type Page, ready, row, test } from './helpers';

test.use({ viewport: { width: 1280, height: 900 } });

const state = (page: Page) => mock(page.request, 'state');
const SHOTS = process.env.SCREENSHOTS_DIR;

const ALICE = 'alice@example.com';
const BOB = 'bob@example.com';

test.describe('fill missing', () => {
	test.beforeEach(async ({ signedIn }) => signedIn);

	test('a dry run lists the missing items, and adding them is confirmed and writes nothing else', async ({ page }) => {
		await mock(page.request, 'fill', { blocks: { 2: 'no_index' } });
		await ready(page);
		await row(page, ALICE).getByRole('checkbox').check();
		await row(page, BOB).getByRole('checkbox').check();
		await page.getByTestId('bulk-fill').click();
		const dialog = page.getByRole('dialog', { name: 'Fill missing items' });
		await expect(dialog).toBeVisible();
		await expect(dialog).toContainText('Nothing on the destination is deleted, moved or changed');

		// Dates in the wrong order: refused before anything is sent.
		await dialog.getByTestId('fill-after').fill('2026-05-01');
		await dialog.getByTestId('fill-before').fill('2026-04-01');
		await expect(dialog.getByTestId('fill-problem')).toHaveText('From must be earlier than Before.');
		await expect(dialog.getByTestId('fill-compare')).toBeDisabled();
		await dialog.getByTestId('fill-after').fill('');
		await dialog.getByTestId('fill-into-recovered').check();
		await expect(dialog.getByTestId('fill-folder')).toHaveValue(/^Recovered items \d{4}-\d{2}-\d{2}$/);
		await dialog.getByTestId('fill-folder').fill('Recovered items');
		if (SHOTS) await page.screenshot({ path: `${SHOTS}/fill-dialog.png` });
		await dialog.getByTestId('fill-compare').click();

		// One mailbox started a dry run, the other one is told why not.
		await expect(dialog.getByTestId('fill-account-started')).toHaveCount(1);
		await expect(dialog.getByTestId('fill-block-no_index')).toContainText('cannot list what it holds');
		const call = (await state(page)).fillCalls.at(-1);
		expect(call).toEqual({ account_ids: [1, 2], mode: 'fill', dry_run: true, fill: { scope: 'mailbox', into: 'recovered', recovered_folder: 'Recovered items', before: '2026-04-01' } });

		await dialog.getByTestId('fill-open-job').click();
		const panel = page.getByTestId('job-panel');
		await expect(panel.getByTestId('job-fill-mode')).toHaveText('Fill missing (dry run)');
		await expect(panel.getByTestId('fill-apply')).toBeVisible({ timeout: 10_000 });
		await expect(panel.getByTestId('fill-safety')).toHaveText('Dry run: nothing was written.');
		await expect(panel.getByTestId('fill-row-mail').locator('td').nth(3)).toHaveText('4');
		await expect(panel.getByTestId('fill-item')).toHaveCount(5);
		await expect(panel.getByTestId('fill-items')).toContainText('Quarterly figures, final version');
		await expect(panel.getByTestId('fill-csv')).toHaveAttribute('href', /\/api\/jobs\/\d+\/missing\.csv$/);
		await panel.getByTestId('fill-kind').selectOption('contacts');
		await expect(panel.getByTestId('fill-item')).toHaveCount(1);
		await panel.getByTestId('fill-kind').selectOption('');
		if (SHOTS) await page.screenshot({ path: `${SHOTS}/fill-dry-run.png` });

		// Cancel: nothing applied.
		await panel.getByTestId('fill-apply').click();
		const confirm = page.getByRole('dialog', { name: 'Add the missing items?' });
		await expect(confirm).toContainText('below the folder Recovered items');
		await expect(confirm).toContainText('Nothing on the destination is deleted, moved or changed.');
		await confirm.getByRole('button', { name: 'Cancel' }).click();
		expect((await state(page)).fillCalls.filter((c: { apply?: number }) => c.apply)).toEqual([]);

		await panel.getByTestId('fill-apply').click();
		await page.getByRole('dialog', { name: 'Add the missing items?' }).getByRole('button', { name: 'Add them' }).click();
		await expect(page.getByTestId('toast').first()).toContainText('job queued');
		expect((await state(page)).fillCalls.filter((c: { apply?: number }) => c.apply)).toHaveLength(1);
		await expect(panel.getByTestId('job-fill-mode')).toHaveText('Fill missing', { timeout: 10_000 });
		await expect(panel.getByTestId('fill-row-mail').locator('td').nth(7)).toHaveText('4', { timeout: 10_000 });
		await expect(panel.getByTestId('fill-item').first()).toContainText('Written');
		await expect(panel.getByTestId('fill-apply')).toHaveCount(0);
		if (SHOTS) await page.screenshot({ path: `${SHOTS}/fill-applied.png` });
	});

	test('compare with another file: the request names it, the job says it, the apply keeps it', async ({ page }) => {
		await ready(page, '/?account=1');
		const panel = page.getByTestId('job-panel');
		await panel.getByTestId('account-fill-file').click();
		const dialog = page.getByRole('dialog', { name: 'Fill missing items' });
		// alice reads alice.pst: bob.pst is the other valid file, picked.
		await expect(dialog.getByTestId('fill-with')).toHaveValue('2');
		await expect(dialog.getByTestId('fill-with').locator('option')).toHaveText(['Its own source', 'bob.pst']);
		await dialog.getByTestId('fill-compare').click();
		await expect(dialog.getByTestId('fill-account-started')).toHaveCount(1);
		expect((await state(page)).fillCalls.at(-1)).toMatchObject({ account_ids: [1], mode: 'fill', dry_run: true, pst_id: 2 });
		await dialog.getByTestId('fill-open-job').click();
		await expect(panel.getByTestId('fill-file')).toHaveText('Compared with the file bob.pst');
		await expect(panel.getByTestId('fill-apply')).toBeVisible({ timeout: 10_000 });
		await panel.getByTestId('fill-apply').click();
		await page.getByRole('dialog', { name: 'Add the missing items?' }).getByRole('button', { name: 'Add them' }).click();
		await expect(panel.getByTestId('job-fill-mode')).toHaveText('Fill missing', { timeout: 10_000 });
		await expect(panel.getByTestId('fill-file')).toHaveText('Compared with the file bob.pst');
		// The mailbox keeps its own file.
		expect((await state(page)).accounts.find((a: { id: number }) => a.id === 1).pst_id).toBe(1);
	});
});

test.describe('fill missing: review before writing', () => {
	test.beforeEach(async ({ signedIn }) => signedIn);

	/** A dry run of alice, finished, its panel open. */
	async function dryRun(page: Page) {
		await ready(page, '/?account=1');
		const panel = page.getByTestId('job-panel');
		await panel.getByTestId('account-fill').click();
		const dialog = page.getByRole('dialog', { name: 'Fill missing items' });
		// A separate folder of the day is the default.
		await expect(dialog.getByTestId('fill-into-recovered')).toBeChecked();
		await dialog.getByTestId('fill-compare').click();
		await dialog.getByTestId('fill-open-job').click();
		await expect(panel.getByTestId('fill-apply')).toBeVisible({ timeout: 10_000 });
		return panel;
	}

	test('search, sort and page the missing items, preview one (and a preview that fails)', async ({ page }) => {
		await mock(page.request, 'fill', { extra: 60, previewFail: [1] });
		const panel = await dryRun(page);
		const items = panel.getByTestId('fill-item');
		await expect(panel.getByTestId('fill-page')).toHaveText('1 to 50 of 65');
		await panel.getByTestId('fill-next').click();
		await expect(panel.getByTestId('fill-page')).toHaveText('51 to 65 of 65');
		await panel.getByTestId('fill-sort-subject').click();
		await expect(panel.getByTestId('fill-page')).toHaveText('1 to 50 of 65');
		await expect(items.first()).toContainText('Archived note 000');
		await panel.getByTestId('fill-sort-subject').click();
		await expect(items.first()).toContainText('Signed contract attached');
		await expect(panel.locator('th[aria-sort="descending"]')).toContainText('Subject');

		await panel.getByTestId('fill-search').fill('signed');
		await panel.getByTestId('fill-search').press('Enter');
		await expect(items).toHaveCount(1);
		await items.getByTestId('fill-preview-open').click();
		const preview = page.getByRole('dialog', { name: 'Preview of a missing item' });
		await expect(preview.getByTestId('fill-preview-loading')).toBeVisible();
		await expect(preview.getByTestId('fill-preview-headers')).toContainText('Signed contract attached');
		await expect(preview.getByTestId('fill-preview-text')).toContainText('Best regards');
		await expect(preview.getByTestId('fill-preview-attachments')).toContainText('contract-signed.pdf');
		await preview.getByRole('button', { name: 'Close' }).last().click();
		await expect(preview).toHaveCount(0);

		await panel.getByTestId('fill-search').fill('quarterly');
		await panel.getByTestId('fill-search').press('Enter');
		await expect(items).toHaveCount(1);
		await items.getByTestId('fill-preview-open').click();
		await expect(page.getByRole('dialog', { name: 'Preview of a missing item' })).toContainText('PST block 0x3f2 unreadable');

		const call = (await state(page)).fillCalls.at(-1);
		expect(call.fill).toMatchObject({ into: 'recovered' });
	});

	test('select per folder, all, none, add a weak match anyway, confirm with the summary, then the report', async ({ page }) => {
		const panel = await dryRun(page);
		const selected = panel.getByTestId('fill-selected');
		await expect(selected).toContainText('5 selected');

		// One folder: select none in it.
		await panel.getByTestId('fill-folder-filter').selectOption('Inbox');
		await expect(panel.getByTestId('fill-item')).toHaveCount(2);
		await expect(panel.getByTestId('fill-select-none')).toHaveText('Select none in this folder');
		await panel.getByTestId('fill-select-none').click();
		await expect(selected).toContainText('3 selected');
		expect((await state(page)).fillSelections.at(-1)).toMatchObject({ selected: false, folder: 'Inbox', weak: false });

		// Every row again, then one unticked by hand.
		await panel.getByTestId('fill-folder-filter').selectOption('');
		await expect(panel.getByTestId('fill-select-all')).toHaveText('Select all');
		await panel.getByTestId('fill-select-all').click();
		await expect(selected).toContainText('5 selected');
		await panel.getByRole('checkbox', { name: 'Add Minutes of the kick-off meeting' }).uncheck();
		await expect(selected).toContainText('4 selected');

		// The weak matches: not ticked, one added anyway.
		await panel.getByTestId('fill-view').selectOption('weak');
		await expect(panel.getByTestId('fill-item')).toHaveCount(2);
		await expect(panel.getByTestId('fill-tick').first()).not.toBeChecked();
		await panel.getByRole('checkbox', { name: 'Add anyway: Lunch on Friday' }).check();
		await expect(selected).toContainText('5 selected');
		await expect(panel.getByTestId('fill-forced')).toHaveText('1 added anyway');

		await expect(panel.getByTestId('fill-apply')).toHaveText('Add the 5 selected items');
		await panel.getByTestId('fill-apply').click();
		const confirm = page.getByRole('dialog', { name: 'Add the missing items?' });
		await expect(confirm.getByTestId('fill-confirm-count')).toContainText('5 items');
		await expect(confirm.getByTestId('fill-confirm-forced')).toContainText('1 found present by a weaker rule');
		await expect(confirm.getByTestId('fill-confirm-destination')).toHaveText('Destination: server Production, mailbox alice@example.com');
		await expect(confirm.getByTestId('fill-confirm-recovered')).toBeChecked();
		await expect(confirm.getByTestId('fill-confirm-where')).toContainText('Undoing is deleting this one folder.');
		await expect(confirm.getByTestId('fill-confirm-safety')).toHaveText('Nothing on the destination is deleted, moved or changed.');
		await confirm.getByTestId('fill-confirm-apply').click();
		await expect(confirm).toHaveCount(0);
		const apply = (await state(page)).fillCalls.at(-1);
		expect(apply.body.into).toBe('recovered');
		expect(apply.body.recovered_folder).toMatch(/^Recovered items \d{4}-\d{2}-\d{2}$/);

		// The report: what became of each row, the unticked one not written.
		await expect(panel.getByTestId('job-fill-mode')).toHaveText('Fill missing', { timeout: 10_000 });
		await expect(panel.getByTestId('fill-selection-note')).toContainText('5 items ticked, 1 of them added anyway');
		await expect(panel.getByTestId('fill-row-mail').locator('td').nth(7)).toHaveText('4', { timeout: 10_000 });
		await panel.getByTestId('fill-status').selectOption('not_selected');
		await expect(panel.getByTestId('fill-item')).toHaveCount(1);
		await expect(panel.getByTestId('fill-item')).toContainText('Minutes of the kick-off meeting');
		await expect(panel.getByTestId('fill-item')).toContainText('Not selected');
		await panel.getByTestId('fill-status').selectOption('written');
		await expect(panel.getByTestId('fill-item')).toHaveCount(5);
		await expect(panel.getByTestId('fill-item').filter({ hasText: 'Lunch on Friday' })).toContainText('added anyway');
		await expect(panel.getByTestId('fill-csv')).toHaveText('Download CSV');
		const href = await panel.getByTestId('fill-csv').getAttribute('href');
		const csv = await (await page.request.get(href!)).text();
		expect(csv.split('\r\n')[0]).toBe('kind,folder,target_folder,date_utc,from,subject,status,error,to,size,attachments,selected,forced');
		expect(csv).toContain('not_selected');
	});
});
