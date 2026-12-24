import { test, expect } from '@playwright/test';
import { join } from 'node:path';
import { launchApp, repoRoot } from './helpers/launchApp';
import { stubOpenDialog } from './helpers/stubOpenDialog';
import { completeImportWizard } from './helpers/importWizard';

// "New triangulation" on a run too large for the app to hold its mesh. The size limit is
// lowered so the leaf cube counts as large, which is why this needs its own app. The same
// cube goes the ordinary way in lad.spec.ts: the same LAD must come out, with no mesh in
// the Meshes panel, and the user told so.
test('A large new triangulation is computed without showing its mesh', async () => {
  const { app, page, close } = await launchApp({ PHYTOGRAPH_LAD_MESH_MAX_RETURNS: '100' });

  try {
    const xmlFixture = join(repoRoot, 'tests', 'e2e', 'fixtures', 'lad-leafcube', 'leafcube.xml');
    await stubOpenDialog(app, xmlFixture);

    // Import the single scan from XML (attaches both data + per-scan params).
    await page.getByTestId('tool-add-scan').click();
    const popup = page.getByTestId('scan-parameters-popup');
    await expect(popup).toBeVisible();
    await page.getByTestId('scan-import-xml').click();
    await expect(popup).not.toBeVisible({ timeout: 20_000 });
    await completeImportWizard(page);

    const scansPanel = page.getByTestId('scans-panel');
    const scanRows = scansPanel.locator('[data-testid="scan-row"]');
    await expect(scanRows).toHaveCount(1, { timeout: 20_000 });
    await expect(scanRows.nth(0)).toHaveAttribute('data-has-data', 'true');
    await expect(scanRows.nth(0)).toHaveAttribute('data-has-params', 'true');

    // --- Build the required voxel grid -------------------------------------
    // A new voxel box is a 1x1x1 m cube at the origin (covers z in [-0.5,0.5]).
    // The leaf cube sits at z in [0,1], so raise the box to center z=0.5. This
    // also opens the Transform panel and selects the box.
    await page.getByTestId('tool-create-voxel').click();
    const posZ = page.getByTestId('mesh-pos-z');
    await expect(posZ).toBeVisible();
    await posZ.fill('0.5');
    await posZ.press('Enter');

    // --- Run LAD ------------------------------------------------------------
    // Creating a voxel box leaves a mixed selection (scan + box). The LAD tool
    // lives on the single-cloud toolbar, so click the scan row to refocus it:
    // in mixed mode a plain click keeps the scan and clears the box selection
    // (it does NOT toggle the scan off — that only happens when the scan is the
    // entire selection).
    // Click the row's NAME, not the row center: the row packs action buttons
    // (eye / misses / edit) on the right, each stopping propagation, and a
    // center click can land on one of those instead of the row's select
    // handler. The name label has no such child, matching how a user clicks a
    // scan to focus it.
    await scanRows.nth(0).getByTestId('scan-row-name').click();
    await expect(scanRows.nth(0)).toHaveAttribute('data-selected', 'true');

    await page.getByTestId('tool-compute-lad').click();
    const ladPopup = page.getByTestId('lad-popup');
    await expect(ladPopup).toBeVisible();

    await page.getByTestId('lad-input-lmax').fill('0.04');
    await page.getByTestId('lad-input-aspect').fill('10');
    await page.getByTestId('lad-input-min-hits').fill('1');
    await page.getByTestId('lad-compute-button').click();

    await expect(page.getByText('not added to the Meshes panel')).toBeVisible({ timeout: 60_000 });
    const ladRow = page.getByTestId('lad-row').first();
    await expect(ladRow).toBeVisible({ timeout: 120_000 });
    const ladMax = parseFloat((await ladRow.getAttribute('data-lad-max'))!);
    expect(ladMax).toBeGreaterThan(1.5);
    expect(ladMax).toBeLessThan(2.7);

    // The result says what G(theta) came from, since no mesh is there to show it.
    const summary = page.getByTestId('lad-hidden-mesh');
    await expect(summary).toContainText('Lmax 4.0 cm, aspect ≤ 10');
    const triangles = parseInt((await summary.innerText()).replace(/,/g, '').match(/from (\d+)/)![1], 10);
    expect(triangles).toBeGreaterThan(100);
    // A triangulated mesh carries the Lmax filter controls; the voxel box does not.
    await expect(page.getByTestId('mesh-tri-filter')).toHaveCount(0);

    // On Auto, the estimate is made and reported. The dialog keeps the last value typed.
    await scanRows.nth(0).getByTestId('scan-row-name').click();
    await page.getByTestId('tool-compute-lad').click();
    await expect(ladPopup).toBeVisible();
    await page.getByTestId('lad-input-lmax').fill('');
    await page.getByTestId('lad-compute-button').click();
    await expect(page.getByTestId('lad-row')).toHaveCount(2, { timeout: 120_000 });
    await expect(summary).toContainText('(estimated), aspect ≤ 4');
  } finally {
    await close();
  }
});
