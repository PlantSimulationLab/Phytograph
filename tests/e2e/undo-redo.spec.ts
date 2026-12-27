import { test, expect } from '@playwright/test';
import { join } from 'node:path';
import { existsSync, mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { launchApp, repoRoot, type LaunchedApp } from './helpers/launchApp';
import { importFiles } from './helpers/importFiles';
import { completeImportWizard } from './helpers/importWizard';
import { resetToFreshScene } from './helpers/resetApp';
import { clickCanvasAt } from './helpers/canvasClick';
import { stubSaveDialog } from './helpers/stubSaveDialog';

const FIXTURE = join(repoRoot, 'tests', 'e2e', 'fixtures', 'tiny.xyz');
const TREE_FIXTURE = join(repoRoot, 'tests', 'e2e', 'fixtures', 'tree.xyz');

// Shared session: one app + backend for the whole file; File → New resets the
// scene between tests (see helpers/resetApp.ts). The unified history is
// scene-scoped, so the reset also clears the undo/redo stacks — no history
// entry from one test can leak into the next.
let session: LaunchedApp;
test.beforeAll(async () => {
  session = await launchApp();
});
test.afterAll(async () => {
  await session?.close();
});
test.beforeEach(async () => {
  await resetToFreshScene(session.app, session.page);
});

// Generalized undo/redo (Phase B): a mesh ADD is undoable, and undo/redo are
// reversible. Drives the real UI against the live backend per CLAUDE.md rules:
// import a cloud, triangulate (Open3D Ball Pivoting — the default), confirm the
// mesh row appears, then Cmd+Z removes it and Cmd+Shift+Z brings it back.
test('mesh add is undoable; undo removes it and redo restores it', async () => {
  const { app, page } = session;

  await importFiles(app, page, 'import-auto', FIXTURE);
  await completeImportWizard(page);

  const cloudRow = page.locator('[data-testid="scan-row"][data-scan-name="tiny"]');
  await expect(cloudRow).toBeVisible({ timeout: 20_000 });
  await expect(cloudRow).toHaveAttribute('data-selected', 'true');

  // Triangulate with the default Open3D method (reliable, fast on 60 pts).
  await page.getByTestId('tool-triangulate').click();
  const modal = page.getByTestId('triangulation-popup');
  await expect(modal).toBeVisible();
  await modal.getByTestId('triangulation-run-button').click();

  // The mesh row appears once the backend returns.
  const meshRow = page.getByTestId('mesh-row');
  await expect(meshRow.first()).toBeVisible({ timeout: 60_000 });
  await expect(meshRow).toHaveCount(1);

  // Close the triangulation modal so the keyboard reaches the viewer's window
  // keydown listener (Cmd+Z). Wait for it to actually be gone — pressing Cmd+Z
  // while it's still mounted is the race that intermittently swallowed the undo.
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('triangulation-popup')).toHaveCount(0);

  // Undo: the mesh add is reverted → no mesh rows.
  await page.keyboard.press('ControlOrMeta+z');
  await expect(meshRow).toHaveCount(0, { timeout: 10_000 });

  // Redo (Cmd+Shift+Z): the mesh comes back.
  await page.keyboard.press('ControlOrMeta+Shift+z');
  await expect(meshRow).toHaveCount(1, { timeout: 10_000 });
  await expect(meshRow.first().getByTestId('mesh-row-count')).toContainText('triangles');
});

// Deleting a mesh is undoable: after deletion, one undo restores the row.
test('mesh delete is undoable', async () => {
  const { app, page } = session;

  await importFiles(app, page, 'import-auto', FIXTURE);
  await completeImportWizard(page);

  const cloudRow = page.locator('[data-testid="scan-row"][data-scan-name="tiny"]');
  await expect(cloudRow).toBeVisible({ timeout: 20_000 });

  await page.getByTestId('tool-triangulate').click();
  const modal = page.getByTestId('triangulation-popup');
  await expect(modal).toBeVisible();
  await modal.getByTestId('triangulation-run-button').click();

  const meshRow = page.getByTestId('mesh-row');
  await expect(meshRow.first()).toBeVisible({ timeout: 60_000 });
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('triangulation-popup')).toHaveCount(0);

  // Select the mesh, then delete via the Meshes panel header (one confirm).
  await meshRow.first().click();
  await page.getByTestId('meshes-bulk-delete').click();
  await page.getByTestId('confirm-delete').click();
  await expect(meshRow).toHaveCount(0, { timeout: 10_000 });
  // Confirm dialog gone before the keyboard undo (avoids the focus race).
  await expect(page.getByTestId('confirm-delete')).toHaveCount(0);

  // Undo restores the deleted mesh.
  await page.keyboard.press('ControlOrMeta+z');
  await expect(meshRow).toHaveCount(1, { timeout: 10_000 });
});

// Phase C: skeleton extraction is undoable. Uses the Y-shaped tree fixture and
// non-default extraction params (matching skeleton-extract.spec) so the BFS
// actually produces a skeleton, then Cmd+Z removes it and redo restores it.
test('skeleton extraction is undoable', async () => {
  const { app, page } = session;

  await importFiles(app, page, 'import-point-cloud', TREE_FIXTURE);
  await completeImportWizard(page);

  const cloudRow = page.locator('[data-testid="scan-row"][data-scan-name="tree"]');
  await expect(cloudRow).toBeVisible({ timeout: 20_000 });
  await expect(cloudRow).toHaveAttribute('data-selected', 'true');

  await page.getByTestId('tool-skeleton').click();
  const panel = page.getByTestId('skeleton-panel');
  await expect(panel).toBeVisible();
  await page.getByTestId('skeleton-search-radius').fill('0.04');
  await page.getByTestId('skeleton-min-points').fill('1');
  await page.getByTestId('skeleton-extract-button').click();

  const skelRow = page.getByTestId('skeleton-row');
  await expect(skelRow.first()).toBeVisible({ timeout: 60_000 });
  await expect(skelRow).toHaveCount(1);

  // The skeleton panel auto-closes on successful extraction; wait for it to be
  // gone so the keyboard undo reaches the viewer's window listener.
  await expect(panel).toHaveCount(0);

  // Undo removes the skeleton; redo restores it.
  await page.keyboard.press('ControlOrMeta+z');
  await expect(skelRow).toHaveCount(0, { timeout: 10_000 });
  await page.keyboard.press('ControlOrMeta+Shift+z');
  await expect(skelRow).toHaveCount(1, { timeout: 10_000 });
});

// Phase D: deleting a scan (octree-backed cloud) is undoable. This is the
// deferred-free regression guard — the backend session must NOT be freed on
// delete, so undo can resurrect the scan with its data intact. We assert the
// row returns with the same point count after undo.
test('scan delete is undoable (octree cloud survives undo)', async () => {
  const { app, page } = session;

  await importFiles(app, page, 'import-auto', FIXTURE);
  await completeImportWizard(page);

  const row = page.locator('[data-testid="scan-row"][data-scan-name="tiny"]');
  await expect(row).toBeVisible({ timeout: 20_000 });
  await expect(row).toHaveAttribute('data-point-count', '60');
  await expect(row).toHaveAttribute('data-selected', 'true');

  // Delete via the Scans panel header (one confirm).
  await page.getByTestId('scans-bulk-delete').click();
  await page.getByTestId('confirm-delete').click();
  await expect(page.locator('[data-testid="scan-row"]')).toHaveCount(0, { timeout: 10_000 });
  await expect(page.getByTestId('confirm-delete')).toHaveCount(0);

  // Undo restores the scan with its original point count — proving the octree
  // session was kept alive (deferred-free), not torn down on delete.
  await page.keyboard.press('ControlOrMeta+z');
  await expect(row).toBeVisible({ timeout: 10_000 });
  await expect(row).toHaveAttribute('data-point-count', '60');
});

// The stitch/merge workflow — including that a single Cmd+Z reverses it — now
// lives in stitch-cloud.spec.ts, which asserts the merged cloud's real geometry
// (point count + world bounds), not just row counts. See GitHub issue #3.

// ── Undo on an imported cloud ────────────────────────────────────────────────
//
// An erase recorded no undo step, and neither does a segmentation, so Cmd+Z after
// either undid the only step there was: the import. The cloud vanished with its
// edits, and Redo brought back the import-time copy, erased points and all.
const PLANTS = join(repoRoot, 'tests', 'e2e', 'fixtures', 'ground_plants.xyz');
const plants = () => session.page.locator('[data-testid="scan-row"][data-scan-name="ground_plants"]');
const count = async () => Number(await plants().getAttribute('data-point-count'));

async function importPlants() {
  await importFiles(session.app, session.page, 'import-point-cloud', PLANTS);
  await completeImportWizard(session.page);
  await expect(plants()).toHaveAttribute('data-point-count', '2200', { timeout: 30_000 });
}

/** Erase one square at a fraction of the viewport; resolves to the count left. */
async function eraseAt(fx: number, fy: number) {
  const { page } = session;
  const panel = page.getByTestId('erase-panel');
  const before = await count();
  await page.getByTestId('erase-mode-toggle').click();
  await expect(panel).toHaveAttribute('data-erase-active', 'true');
  await page.waitForTimeout(300);
  const box = (await page.locator('canvas').first().boundingBox())!;
  await clickCanvasAt(page, { x: box.x + box.width * fx, y: box.y + box.height * fy }, 'erase stamp');
  await expect.poll(async () => Number(await panel.getAttribute('data-stamp-count'))).toBeGreaterThan(0);
  await page.getByTestId('erase-apply').click();
  await expect.poll(count, { timeout: 15_000 }).toBeLessThan(before);
  return count();
}

/** What the SESSION holds, which is what every tool and export reads. */
async function exportedCount() {
  const { app, page } = session;
  const path = join(mkdtempSync(join(tmpdir(), 'phytograph-undo-')), 'out.xyz');
  await stubSaveDialog(app, path);
  await page.evaluate(() => (window as any).__openExportPanel?.());
  await expect(page.getByTestId('export-modal')).toBeVisible();
  await page.getByTestId('export-format-xyz').click();
  await page.getByTestId('export-cloud-go').click();
  await expect.poll(() => existsSync(path), { timeout: 30_000 }).toBe(true);
  return readFileSync(path, 'utf-8').split('\n').filter(l => l.trim() && !l.startsWith('#')).length;
}

test('each erase undoes and redoes on its own, and redoing the import keeps what was done', async () => {
  test.setTimeout(240_000);
  const { page } = session;
  await importPlants();
  await page.waitForFunction(() => typeof (window as any).__orientToAxis === 'function');
  await page.evaluate(() => (window as any).__orientToAxis({ x: 0, y: 0, z: 1 }));
  await page.getByTestId('tool-erase').click();
  const one = await eraseAt(0.5, 0.5);
  const two = await eraseAt(0.42, 0.5);

  await page.keyboard.press('ControlOrMeta+z');
  await expect.poll(count).toBe(one);
  // The stroke before the last one is the case a display refresh used to end.
  await page.waitForTimeout(2_500);
  await page.keyboard.press('ControlOrMeta+z');
  await expect.poll(count).toBe(2200);
  await page.keyboard.press('ControlOrMeta+Shift+z');
  await expect.poll(count).toBe(one);
  await page.keyboard.press('ControlOrMeta+Shift+z');
  await expect.poll(count).toBe(two);

  // The panel's own button takes back the same step, not a second copy of it.
  await page.getByTestId('erase-undo-pending').click();
  await expect.poll(count).toBe(one);
  await page.keyboard.press('ControlOrMeta+z');
  await expect.poll(count).toBe(2200);
  await page.keyboard.press('ControlOrMeta+Shift+z');
  await expect.poll(count).toBe(one);
  expect(await exportedCount()).toBe(one);

  // Back past the import, and forward again to exactly here.
  await page.keyboard.press('ControlOrMeta+z');
  await expect.poll(count).toBe(2200);
  await page.keyboard.press('ControlOrMeta+z');
  await expect(plants()).toHaveCount(0);
  await page.keyboard.press('ControlOrMeta+Shift+z');
  await expect(plants()).toHaveCount(1);
  await page.keyboard.press('ControlOrMeta+Shift+z');
  await expect.poll(count).toBe(one);
  expect(await exportedCount()).toBe(one);
});

test('undo never takes a cloud away with a segmentation it cannot restore', async () => {
  test.setTimeout(180_000);
  const { page } = session;
  await importPlants();
  await page.getByTestId('tool-ground-segment').click();
  await page.getByTestId('ground-cloth-resolution').fill('0.1');
  await page.getByTestId('ground-auto-class-threshold').uncheck();
  await page.getByTestId('ground-class-threshold').fill('0.05');
  const split = page.getByTestId('ground-split-clouds');
  if (await split.isChecked()) await split.uncheck();
  await page.getByTestId('ground-segment-run-button').click();
  await expect(page.getByTestId('toast-success').filter({ hasText: 'Ground Segmentation Complete' }))
    .toBeVisible({ timeout: 60_000 });
  await page.locator('canvas').first().click({ position: { x: 5, y: 5 } });

  await page.keyboard.press('ControlOrMeta+z');
  await expect(page.getByTestId('toast-info').filter({ hasText: 'Nothing was undone' })).toBeVisible();
  await expect(plants()).toHaveCount(1);
  await page.keyboard.press('ControlOrMeta+z');
  await page.waitForTimeout(500);
  await expect(plants()).toHaveCount(1);
});
