import { test, expect } from '@playwright/test';
import { join } from 'node:path';
import { launchApp, repoRoot } from './helpers/launchApp';
import { stubOpenDialog } from './helpers/stubOpenDialog';
import { completeImportWizard } from './helpers/importWizard';
import { expectClassLegend } from './helpers/classLegend';

// The multi-return bias correction through the UI against the live backend.
//
// lad-multireturn-ground is a finite-footprint multi-return synthetic scan of a 1 m
// box of 4 cm leaves (LAD 2, G 0.5) held 1-2 m above a ground plane, seen from the
// side at 1.5 m: pulses through the lower half of the box meet the ground behind it,
// pulses through the upper half the sky, where equal weighting reads high. The flow
// is the user's: import, make a voxel grid, see the option explain that it needs a
// DEM, segment ground and make one, then run LAD with the correction on.
//
// Asserted on numbers, not on "no error": the correction was applied with a kappa in
// the range the scene gives (1.78 through the client on this fixture; footprint
// dilation of 4 cm leaves by a 7 mm beam), the corrected leaf area is BELOW the
// uncorrected leaf area of the same voxels (the bias it removes is upward), and the
// voxels are colored by the corrected field, which the colorbar names.
const XML = join(repoRoot, 'tests', 'e2e', 'fixtures', 'lad-multireturn-ground', 'leafbox_ground.xml');

test('corrects multi-return LAD with a kappa measured on ground-backed pulses', async () => {
  // Ground segmentation, a DEM and four LAD inversions on a small grid.
  test.setTimeout(360_000);
  const { app, page, close } = await launchApp();

  try {
    // ── 1. Import the scan (XML carries origin and angular window) ───────
    await stubOpenDialog(app, XML);
    await page.getByTestId('tool-add-scan').click();
    const popup = page.getByTestId('scan-parameters-popup');
    await expect(popup).toBeVisible();
    await page.getByTestId('scan-import-xml').click();
    await expect(popup).not.toBeVisible({ timeout: 20_000 });
    await completeImportWizard(page);
    const scanRow = page.locator('[data-testid="scan-row"]').first();
    await expect(scanRow).toHaveAttribute('data-has-data', 'true', { timeout: 40_000 });
    const selectScan = async () => {
      if ((await scanRow.getAttribute('data-selected')) === 'true') return;
      await scanRow.getByTestId('scan-row-name').click();
      await expect(scanRow).toHaveAttribute('data-selected', 'true', { timeout: 10_000 });
    };
    await expect(async () => { await selectScan(); }).toPass({ timeout: 30_000 });

    // ── 2. A 4x4x4 voxel grid over the 1 m leaf box at z 1-2 m ───────────
    await page.getByTestId('tool-create-voxel').click();
    const posZ = page.getByTestId('mesh-pos-z');
    await expect(posZ).toBeVisible();
    await posZ.fill('1.5');
    await posZ.press('Enter');
    for (const axis of ['x', 'y', 'z']) {
      await page.getByTestId(`voxel-grid-${axis}`).fill('4');
      await page.getByTestId(`voxel-grid-${axis}`).press('Enter');
    }

    // ── 3. Without a DEM the option is off and says what it needs ────────
    await expect(async () => { await selectScan(); }).toPass({ timeout: 30_000 });
    await page.getByTestId('tool-compute-lad').click();
    const ladPopup = page.getByTestId('lad-popup');
    await expect(ladPopup).toBeVisible();
    await expect(page.getByTestId('lad-correct-multireturn')).toBeDisabled();
    await expect(page.getByTestId('lad-correct-multireturn-blocker')).toContainText('DEM');
    await page.getByTestId('lad-close').click();
    await expect(ladPopup).not.toBeVisible();

    // ── 4. Segment ground and make the DEM ───────────────────────────────
    await expect(async () => { await selectScan(); }).toPass({ timeout: 30_000 });
    await page.getByTestId('tool-ground-segment').click();
    await page.getByTestId('ground-segment-run-button').click();
    await expectClassLegend(page, 60_000);
    await page.getByTestId('tool-dem').click();
    await expect(page.getByTestId('dem-panel')).toBeVisible();
    await page.getByTestId('dem-cell-size').fill('0.5');
    await page.getByTestId('dem-run-button').click();
    await expect(page.locator('[data-testid="mesh-row"][data-mesh-name$=" DEM"]'))
      .toBeVisible({ timeout: 60_000 });

    // ── 5. LAD with the correction on ─────────────────────────────────────
    await expect(async () => { await selectScan(); }).toPass({ timeout: 30_000 });
    await page.getByTestId('tool-compute-lad').click();
    await expect(ladPopup).toBeVisible();
    // The leaves are randomly oriented: supply G = 0.5 (the dialog's default
    // constant) rather than triangulate, which keeps the run short.
    await page.getByTestId('lad-gtheta-source-supplied').click();
    const correct = page.getByTestId('lad-correct-multireturn');
    await expect(correct).toBeEnabled();
    await expect(page.getByTestId('lad-correct-multireturn-blocker')).toHaveCount(0);
    await correct.check();
    const demSelect = page.getByTestId('lad-correction-dem');
    await expect(demSelect).toBeVisible();
    await expect(demSelect.locator('option')).toHaveCount(1);
    await expect(page.getByTestId('lad-compute-button')).toBeEnabled({ timeout: 10_000 });
    await page.getByTestId('lad-compute-button').click();

    const ladRow = page.getByTestId('lad-row').first();
    const failToast = page.getByTestId('toast-title').filter({ hasText: 'Leaf Area Density Failed' });
    await expect(async () => {
      if (await failToast.count()) {
        const msg = await page.getByTestId('toast-message').first().textContent().catch(() => '');
        throw new Error(`LAD failed: ${msg}`);
      }
      await expect(ladRow).toBeVisible({ timeout: 5_000 });
    }).toPass({ timeout: 240_000 });
    await expect(ladRow).toHaveAttribute('data-return-mode', 'multi');

    // ── 6. What the correction measured and applied ──────────────────────
    if ((await ladRow.getAttribute('data-selected')) !== 'true') await ladRow.click();
    const summary = page.getByTestId('lad-correction-summary');
    await expect(summary).toBeVisible();
    await expect(summary).toHaveAttribute('data-applied', 'true');
    const kappa = parseFloat((await summary.getAttribute('data-kappa'))!);
    expect(kappa).toBeGreaterThan(1.4);
    expect(kappa).toBeLessThan(2.2);
    const totals = (await page.getByTestId('lad-correction-totals').textContent()) ?? '';
    const m = totals.match(/Leaf area ([\d.]+) m² corrected, ([\d.]+) m² uncorrected/);
    expect(m, totals).not.toBeNull();
    const corrected = parseFloat(m![1]);
    const uncorrected = parseFloat(m![2]);
    // True leaf area of the box is 2 m²; equal weighting reads it high with the sky
    // behind its upper half, and the correction brings it down near the truth.
    expect(uncorrected).toBeGreaterThan(2.3);
    expect(corrected).toBeLessThan(uncorrected);
    expect(corrected).toBeGreaterThan(1.4);
    expect(corrected).toBeLessThan(2.3);

    // The voxels are colored by the corrected field, and the colorbar says so; the
    // uncorrected field stays one choice away.
    await expect(page.getByTestId('lad-display-field')).toHaveValue('lad_corrected');
    await expect(page.getByTestId('lad-colorbar')).toHaveAttribute('data-colorbar-label', /corrected/);
    await page.getByTestId('lad-display-field').selectOption('lad');
    await expect(page.getByTestId('lad-colorbar')).not.toHaveAttribute('data-colorbar-label', /corrected/);
  } finally {
    await close();
  }
});
