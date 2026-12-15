import { randomUUID } from 'node:crypto';
import { test, expect, closeOnboarding, login } from './fixtures';

for (const kind of ['Doc', 'Table']) {
  test(`create a ${kind.toLowerCase()} through its form and reopen it from the list`, async ({ page }) => {
    const route = `/${kind.toLowerCase()}s`;
    await login(page, 'alice@quest.local', route);
    await page.getByRole('button', { name: `New ${kind}`, exact: true }).click();
    const dialog = page.getByRole('dialog');
    const create = dialog.getByRole('button', { name: `Create ${kind}`, exact: true });
    await expect(create).toBeDisabled();
    const title = `E2E ${kind} ${randomUUID()}`;
    await dialog.getByLabel('Title', { exact: true }).fill(title);
    await create.click();
    await expect(page).toHaveURL(new RegExp(`${route}/[^/]+$`));
    await expect(page.getByRole('button', { name: title, exact: true })).toBeVisible();
    const viewerURL = page.url();
    await page.reload();
    await closeOnboarding(page);
    await expect(page.getByRole('button', { name: title, exact: true })).toBeVisible();
    await page.goto(route);
    await closeOnboarding(page);
    await page.getByRole('link').filter({ hasText: title }).click();
    await expect(page).toHaveURL(viewerURL);
    await expect(page.getByRole('button', { name: title, exact: true })).toBeVisible();
  });
}

test('share a table with another user, persist across reload, and revoke access', async ({ page }) => {
  await login(page, 'alice@quest.local', '/tables');
  await page.getByRole('button', { name: 'New Table', exact: true }).click();
  const createDialog = page.getByRole('dialog');
  const title = `E2E Shared Table ${randomUUID()}`;
  await createDialog.getByLabel('Title', { exact: true }).fill(title);
  await createDialog.getByRole('button', { name: 'Create Table', exact: true }).click();
  await expect(page).toHaveURL(/\/tables\/[^/]+$/);

  await page.getByRole('button', { name: 'Share', exact: true }).click();
  const shareDialog = page.getByRole('dialog', { name: `Share '${title}'` });
  await shareDialog.getByRole('combobox', { name: 'Name or email' }).fill('bob@quest.local');
  await shareDialog.getByRole('combobox', { name: 'Permission for the person you add' }).selectOption('write');
  await shareDialog.getByRole('button', { name: 'Add', exact: true }).click();
  await expect(shareDialog.getByRole('list', { name: 'People with access' })).toContainText('Bob Rivera');
  await shareDialog.getByRole('button', { name: 'Done', exact: true }).click();
  await expect(shareDialog).toHaveCount(0);

  const chip = page.getByRole('button', { name: 'Bob Rivera · can edit', exact: true });
  await expect(chip).toBeVisible();

  await page.reload();
  await closeOnboarding(page);
  await expect(chip).toBeVisible();

  await chip.click();
  const reopened = page.getByRole('dialog', { name: `Share '${title}'` });
  await reopened.getByRole('button', { name: 'Remove bob@quest.local' }).click();
  await expect(reopened.getByText('Not shared with anyone yet.')).toBeVisible();
  await reopened.getByRole('button', { name: 'Done', exact: true }).click();
  await expect(chip).toHaveCount(0);
});
