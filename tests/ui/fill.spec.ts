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
		await expect(dialog).toContainText('Nothing on the destination is deleted or changed.');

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
		await expect(confirm).toContainText('Nothing on the destination is deleted or changed.');
		await confirm.getByRole('button', { name: 'Cancel' }).click();
		expect((await state(page)).fillCalls.filter((c: { apply?: number }) => c.apply)).toEqual([]);

		await panel.getByTestId('fill-apply').click();
		await page.getByRole('dialog', { name: 'Add the missing items?' }).getByRole('button', { name: 'Add them' }).click();
		await expect(page.getByTestId('toast').first()).toContainText('job queued');
		expect((await state(page)).fillCalls.filter((c: { apply?: number }) => c.apply)).toHaveLength(1);
		await expect(panel.getByTestId('job-fill-mode')).toHaveText('Fill missing', { timeout: 10_000 });
		await expect(panel.getByTestId('fill-row-mail').locator('td').nth(6)).toHaveText('4', { timeout: 10_000 });
		await expect(panel.getByTestId('fill-item').first()).toContainText('Written');
		await expect(panel.getByTestId('fill-apply')).toHaveCount(0);
		if (SHOTS) await page.screenshot({ path: `${SHOTS}/fill-applied.png` });
	});
});
