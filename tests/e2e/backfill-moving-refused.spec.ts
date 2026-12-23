import { test, expect } from '@playwright/test';
import { join } from 'node:path';
import { launchApp, repoRoot } from './helpers/launchApp';
import { stubOpenDialog } from './helpers/stubOpenDialog';
import { completeImportWizard } from './helpers/importWizard';

// Backfill Misses reconstructs a scan as seen from one fixed point, so on a moving
// platform it invents misses. Attaching a trajectory to a scan it would otherwise accept
// must close both ways to it: the Backfill dialog and the button in the LAD dialog.
test('Backfill Misses is refused for a moving-platform scan', async () => {
  const { app, page, close } = await launchApp();
  try {
    const fixtures = join(repoRoot, 'tests', 'e2e', 'fixtures');
    await stubOpenDialog(app, [
      join(fixtures, 'lad-leafcube-backfill', 'leafcube_backfill.xml'),
      join(fixtures, 'lad-leafcube-moving', 'trajectory.csv'),
    ]);
    await page.getByTestId('tool-add-scan').click();
    const popup = page.getByTestId('scan-parameters-popup');
    await page.getByTestId('scan-import-xml').click();
    await expect(popup).not.toBeVisible({ timeout: 20_000 });
    await completeImportWizard(page);
    const scan = page.getByTestId('scans-panel').locator('[data-testid="scan-row"]');
    await expect(scan).toHaveCount(1, { timeout: 40_000 });
    await expect(scan).toHaveAttribute('data-has-data', 'true');
    const scanId = await scan.getAttribute('data-scan-id');
    const select = async () => {
      if ((await scan.getAttribute('data-selected')) !== 'true') {
        await scan.getByTestId('scan-row-name').click();
      }
      await expect(scan).toHaveAttribute('data-selected', 'true');
    };

    // Standing still, the scan is eligible: what changes below is the trajectory alone.
    await select();
    await page.getByTestId('tool-backfill-misses').click();
    await expect(page.getByTestId('backfill-scan-row')).toHaveCount(1);
    await expect(page.getByTestId('backfill-run-button')).toBeEnabled();
    await page.getByTestId('backfill-close').click();

    await page.getByTestId(`scan-edit-${scanId}`).click();
    await page.getByTestId('scan-trajectory-import').click();
    await expect(page.getByTestId('scan-trajectory-label')).toBeVisible();
    await page.getByTestId('scan-submit').click();
    await expect(popup).not.toBeVisible();

    await select();
    await page.getByTestId('tool-backfill-misses').click();
    await expect(page.getByTestId('backfill-moving-note')).toContainText(
      'works only for a scanner that stood still');
    await expect(page.getByTestId('backfill-scan-row')).toHaveCount(0);
    await expect(page.getByTestId('backfill-run-button')).toBeDisabled();
    await page.getByTestId('backfill-close').click();

    await select();
    await page.getByTestId('tool-compute-lad').click();
    await expect(page.getByTestId('lad-moving-no-misses')).toContainText('from a moving platform');
    await expect(page.getByTestId('lad-backfill-button')).toHaveCount(0);
    await expect(page.getByTestId('lad-compute-button')).toBeDisabled();
  } finally {
    await close();
  }
});
