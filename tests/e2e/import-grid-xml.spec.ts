import { test, expect } from '@playwright/test';
import { join } from 'node:path';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { launchApp, repoRoot } from './helpers/launchApp';
import { stubOpenDialog } from './helpers/stubOpenDialog';
import { completeImportWizard } from './helpers/importWizard';

// Importing a Helios XML with a top-level <grid> block auto-creates a matching
// voxel-grid mesh ("Grid 1"). The fixture has one resolvable scan plus a grid
// at center (0.25, -0.5, 0.75), size (1.5, 2, 2.5), Nx/Ny/Nz = 2/3/4, rotated
// 30° about z. We drive the real "Import from XML" flow and assert the grid
// mesh lands with that transform and subdivisions — usable directly for LAD.
test('imports a Helios <grid> block as a voxel-grid mesh', async () => {
  const { app, page, close } = await launchApp();

  try {
    const fixture = join(repoRoot, 'tests', 'e2e', 'fixtures', 'sphere-scan', 'sphere-with-grid.xml');
    await stubOpenDialog(app, fixture);

    const scansPanel = page.getByTestId('scans-panel');
    await expect(scansPanel).toBeVisible();

    // Drive the add-scan → import-from-XML flow.
    await page.getByTestId('tool-add-scan').click();
    const popup = page.getByTestId('scan-parameters-popup');
    await expect(popup).toBeVisible();
    await page.getByTestId('scan-import-xml').click();
    await expect(popup).not.toBeVisible({ timeout: 15_000 });

    // One scan goes through the wizard; the grid needs none.
    await completeImportWizard(page);
    await expect(page.getByTestId('scan-import-error')).toHaveCount(0);

    // The scan landed.
    const scanRows = scansPanel.locator('[data-testid="scan-row"]');
    await expect(scanRows).toHaveCount(1, { timeout: 40_000 });

    // The grid landed as a voxel-grid mesh named "Grid 1".
    const meshRows = page.getByTestId('mesh-row');
    await expect(meshRows).toHaveCount(1);
    const grid = meshRows.first();
    await expect(grid).toHaveAttribute('data-mesh-name', 'Grid 1');

    // center → position, size → scale, rotation (deg about z) → mesh z-rotation.
    await expect(grid).toHaveAttribute('data-mesh-position', '0.25,-0.50,0.75');
    await expect(grid).toHaveAttribute('data-mesh-scale', '1.50,2.00,2.50');
    await expect(grid).toHaveAttribute('data-mesh-rotation', '0.0,0.0,30.0');

    // Open the Transform panel for this mesh via its row's double-arrow button
    // (which also selects the row) to read its subdivisions.
    await grid.getByTestId('mesh-transform-toggle').click();
    await expect(grid).toHaveAttribute('data-selected', 'true');

    await expect(page.getByTestId('voxel-grid-x')).toHaveValue('2');
    await expect(page.getByTestId('voxel-grid-y')).toHaveValue('3');
    await expect(page.getByTestId('voxel-grid-z')).toHaveValue('4');
  } finally {
    await close();
  }
});

// The grid's <center> is a world coordinate, like the points beside it. Those are
// imported with a global shift by default when they are georeferenced, so the
// grid has to be placed in the same shifted frame or it lands thousands of
// kilometers from its scan.
test('a georeferenced <grid> lands on its scan', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'phytograph-georef-grid-'));
  const [ox, oy] = [609000, 4264000];
  const rows: string[] = [];
  for (let i = 0; i < 400; i++) {
    rows.push(`${ox + (i % 20) * 0.2} ${oy + Math.floor(i / 20) * 0.2} ${(i % 7) * 0.3}`);
  }
  writeFileSync(join(dir, 'plot.xyz'), rows.join('\n') + '\n');
  writeFileSync(join(dir, 'plot.xml'), `<?xml version="1.0"?>
<helios>
<scan><filename>plot.xyz</filename><ASCII_format>x y z</ASCII_format>
<origin>${ox + 2} ${oy - 3} 1.5</origin><size>20 20</size></scan>
<grid><center>${ox + 2} ${oy + 1.5} 1</center><size>4 4 2</size><Nx>1</Nx><Ny>1</Ny><Nz>1</Nz></grid>
</helios>
`);
  const { app, page, close } = await launchApp();
  try {
    await stubOpenDialog(app, join(dir, 'plot.xml'));
    await page.getByTestId('tool-add-scan').click();
    await page.getByTestId('scan-import-xml').click();
    await completeImportWizard(page);
    const scan = page.locator('[data-testid="scan-row"]');
    await expect(scan).toHaveCount(1, { timeout: 40_000 });
    const grid = page.getByTestId('mesh-row').first();
    await expect(grid).toHaveAttribute('data-mesh-position', '2.00,1.50,1.00');
    // The scan's own bounds, in the same frame, contain the grid's center.
    const b = (await scan.getAttribute('data-scan-bounds'))!.split(',').map(Number);
    expect(b[0]).toBeLessThan(2);
    expect(b[3]).toBeGreaterThan(2);
    expect(b[1]).toBeLessThan(1.5);
    expect(b[4]).toBeGreaterThan(1.5);
  } finally {
    await close();
    rmSync(dir, { recursive: true, force: true });
  }
});
