import { test, expect } from '@playwright/test';
import { join } from 'node:path';
import { launchApp, repoRoot } from './helpers/launchApp';
import { stubOpenDialog } from './helpers/stubOpenDialog';
import { completeImportWizard } from './helpers/importWizard';

// A drone pass with two returns a pulse and no sky/miss points, through the UI. Both used to
// stop it: Helios took the returns of a pulse for several pulses, because it was not told
// that the scan moved, and LAD asked for misses that a flight over the ground does not need.
// The canopy (fixtures/lad-flight/generate.py) has LAD 2.0 and G(theta) 0.5.
test('Computes leaf area density for a multi-return flight without misses', async () => {
  const { app, page, close } = await launchApp();

  try {
    const dir = join(repoRoot, 'tests', 'e2e', 'fixtures', 'lad-flight');
    const xmlFixture = join(dir, 'flight.xml');
    const trajFixture = join(dir, 'trajectory.csv');
    // Two sequential file dialogs: first the scan XML, then the trajectory CSV.
    await stubOpenDialog(app, [xmlFixture, trajFixture]);

    // --- Import the scan from XML (data + per-scan params) ------------------
    await page.getByTestId('tool-add-scan').click();
    const popup = page.getByTestId('scan-parameters-popup');
    await expect(popup).toBeVisible();
    await page.getByTestId('scan-import-xml').click();
    await expect(popup).not.toBeVisible({ timeout: 20_000 });
    await completeImportWizard(page);

    const scansPanel = page.getByTestId('scans-panel');
    const scanRows = scansPanel.locator('[data-testid="scan-row"]');
    await expect(scanRows).toHaveCount(1, { timeout: 40_000 });
    await expect(scanRows.nth(0)).toHaveAttribute('data-has-data', 'true');
    await expect(scanRows.nth(0)).toHaveAttribute('data-has-params', 'true');
    const scanId = await scanRows.nth(0).getAttribute('data-scan-id');

    // --- Attach the trajectory: edit the scan, import the CSV --------------
    await page.getByTestId(`scan-edit-${scanId}`).click();
    await expect(popup).toBeVisible();
    await page.getByTestId('scan-trajectory-import').click();
    // The trajectory summary appears once parsed (2 poses) — proves the file was
    // read and parsed, not just that a dialog opened.
    await expect(page.getByTestId('scan-trajectory-label')).toBeVisible();
    await page.getByTestId('scan-submit').click();
    await expect(popup).not.toBeVisible();

    // --- Build the required voxel grid (1×1×1 m box raised to z=0.5) --------
    await page.getByTestId('tool-create-voxel').click();
    const posZ = page.getByTestId('mesh-pos-z');
    await expect(posZ).toBeVisible();
    await posZ.fill('0.5');
    await posZ.press('Enter');

    // Refocus the scan (creating the box left a mixed selection).
    await scanRows.nth(0).getByTestId('scan-row-name').click();
    await expect(scanRows.nth(0)).toHaveAttribute('data-selected', 'true');

    // --- Run LAD -----------------------------------------------------------
    await page.getByTestId('tool-compute-lad').click();
    const ladPopup = page.getByTestId('lad-popup');
    await expect(ladPopup).toBeVisible();

    // A moving scan can't be triangulated, so the UI forces the "supply G(theta)
    // directly" path: the supply panel is shown and the source toggle is on
    // "supplied". Its presence proves the UI recognized the trajectory and will
    // take the beam-based path. Pin G(theta) to spherical 0.5 for the uniform cube.
    await expect(page.getByTestId('lad-gtheta-supply-panel')).toBeVisible();
    await page.getByTestId('lad-gtheta-method-constant').click();
    await page.getByTestId('lad-gtheta-preset-spherical').click();
    await expect(page.getByTestId('lad-gtheta-value')).toHaveValue('0.5');

    await page.getByTestId('lad-input-min-hits').fill('1');
    await page.getByTestId('lad-preset-broadleaf').click();

    // No misses, and still allowed, with the reason.
    await expect(page.getByTestId('lad-moving-no-misses')).toContainText("doesn't need them");
    await expect(page.getByTestId('lad-compute-button')).toBeEnabled();
    await page.getByTestId('lad-compute-button').click();
    await expect(page.getByText('has no sky/miss points and looks down')).toBeVisible({ timeout: 60_000 });

    const ladRow = page.getByTestId('lad-row').first();
    await expect(ladRow).toBeVisible({ timeout: 120_000 });

    const voxelCount = parseInt((await ladRow.getAttribute('data-voxel-count'))!, 10);
    expect(voxelCount).toBeGreaterThanOrEqual(1);

    // The true value is 2.0 m²/m³.
    const ladMax = parseFloat((await ladRow.getAttribute('data-lad-max'))!);
    expect(ladMax).toBeGreaterThan(1.85);
    expect(ladMax).toBeLessThan(2.15);

    const colorbar = page.getByTestId('lad-colorbar');
    await expect(colorbar).toBeVisible();
    await expect(colorbar).toHaveAttribute('data-colorbar-label', /LAD/);
  } finally {
    await close();
  }
});
