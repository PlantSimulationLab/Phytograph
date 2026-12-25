import { test, expect, type ElectronApplication, type Page } from '@playwright/test';
import { join } from 'node:path';
import { launchApp, repoRoot } from './helpers/launchApp';
import { stubOpenDialog } from './helpers/stubOpenDialog';
import { completeImportWizard } from './helpers/importWizard';
import { resetToFreshScene } from './helpers/resetApp';

// Backfill Misses on a moving platform follows the rotation of the scanner's head to find
// where the pulses with no return were aimed.
let app: ElectronApplication;
let page: Page;
let close: () => Promise<void>;

test.beforeAll(async () => {
  ({ app, page, close } = await launchApp());
});
test.afterAll(async () => {
  await close();
});
test.beforeEach(async () => {
  await resetToFreshScene(app, page);
});

/** Import a scan from its XML and attach a trajectory to it. */
async function importMoving(xml: string[], trajectory: string[]) {
  const fixtures = join(repoRoot, 'tests', 'e2e', 'fixtures');
  await stubOpenDialog(app, [join(fixtures, ...xml), join(fixtures, ...trajectory)]);
  await page.getByTestId('tool-add-scan').click();
  const popup = page.getByTestId('scan-parameters-popup');
  await page.getByTestId('scan-import-xml').click();
  await expect(popup).not.toBeVisible({ timeout: 20_000 });
  await completeImportWizard(page);
  const scan = page.getByTestId('scans-panel').locator('[data-testid="scan-row"]');
  await expect(scan).toHaveCount(1, { timeout: 40_000 });
  await expect(scan).toHaveAttribute('data-has-data', 'true');
  await page.getByTestId(`scan-edit-${await scan.getAttribute('data-scan-id')}`).click();
  await page.getByTestId('scan-trajectory-import').click();
  await expect(page.getByTestId('scan-trajectory-label')).toBeVisible();
  await page.getByTestId('scan-submit').click();
  await expect(popup).not.toBeVisible();
  const select = async () => {
    if ((await scan.getAttribute('data-selected')) !== 'true') {
      await scan.getByTestId('scan-row-name').click();
    }
    await expect(scan).toHaveAttribute('data-selected', 'true');
  };
  await select();
  return { scan, select };
}

// fixtures/lad-drive/generate.py: a scanner driven under a canopy with LAD 2.0. 3,297 of its
// pulses reached the sky, and they are not in the file.
test('recovers the misses of a rotating scanner, and leaf area comes out right', async () => {
  const { select } = await importMoving(['lad-drive', 'drive.xml'], ['lad-drive', 'trajectory.csv']);

  await page.getByTestId('tool-create-voxel').click();
  const posZ = page.getByTestId('mesh-pos-z');
  await posZ.fill('2.5');
  await posZ.press('Enter');
  await select();

  // From the LAD dialog, which reopens when it is done.
  await page.getByTestId('tool-compute-lad').click();
  await expect(page.getByTestId('lad-moving-no-misses')).toContainText('recover them first');
  await page.getByTestId('lad-backfill-moving-button').click();
  const title = page.getByText(/Recovered [\d,]+ sky\/miss point/);
  await expect(title).toBeVisible({ timeout: 60_000 });
  const recovered = parseInt((await title.innerText()).replace(/\D/g, ''), 10);
  expect(recovered).toBeGreaterThan(3297 * 0.99);
  expect(recovered).toBeLessThan(3297 * 1.01);
  await expect(page.getByText(/Experimental: sky\/miss points were recovered/)).toBeVisible();

  const popup = page.getByTestId('lad-popup');
  await expect(popup).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTestId('lad-backfill-hint')).toHaveCount(0);
  await page.getByTestId('lad-gtheta-method-constant').click();
  await page.getByTestId('lad-gtheta-preset-spherical').click();
  await page.getByTestId('lad-input-min-hits').fill('1');
  await page.getByTestId('lad-compute-button').click();
  const row = page.getByTestId('lad-row').first();
  await expect(row).toBeVisible({ timeout: 120_000 });
  const lad = parseFloat((await row.getAttribute('data-lad-max'))!);
  expect(lad).toBeGreaterThan(1.8);
  expect(lad).toBeLessThan(2.2);
});

test('refuses a scan that does not rotate steadily, and leaves it alone', async () => {
  // A tripod scan with a trajectory put on it.
  const { scan } = await importMoving(
    ['lad-leafcube-backfill', 'leafcube_backfill.xml'], ['lad-leafcube-moving', 'trajectory.csv']);
  await page.getByTestId('tool-backfill-misses').click();
  await expect(page.getByTestId('backfill-scan-row')).toHaveCount(1);
  await expect(page.getByTestId('backfill-moving-note')).toContainText('Experimental');
  await page.getByTestId('backfill-run-button').click();
  await expect(page.getByText(/Could not recover sky\/miss points for this moving scan/))
    .toBeVisible({ timeout: 60_000 });
  await expect(page.getByText(/Recovered [\d,]+ sky\/miss point/)).toHaveCount(0);
  await expect(scan.getByTestId(/^scan-toggle-misses-/)).toHaveCount(0);
});
