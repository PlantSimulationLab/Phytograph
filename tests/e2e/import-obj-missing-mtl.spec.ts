import { test, expect, type Page } from '@playwright/test';
import { copyFileSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { launchApp, repoRoot } from './helpers/launchApp';
import { importFiles } from './helpers/importFiles';

// Each test launches its own app: the first is about a cold launch itself.
const fixture = (name: string) => join(repoRoot, 'tests', 'e2e', 'fixtures', name);

const expectMeshRow = async (page: Page) => {
  const row = page.getByTestId('mesh-row').first();
  await expect(row).toBeVisible({ timeout: 60_000 });
  await expect(row).toHaveAttribute('data-triangle-count', '2');
  return row;
};

// A file double-clicked in Finder starts the app, so macOS delivers it seconds
// before the backend listens. The import used to run right away and blame an
// unreachable backend for the lost materials.
test('an OBJ that launches the app keeps its materials', async () => {
  const { page, close } = await launchApp(undefined, async (app) => {
    await app.evaluate(({ app: electronApp }, p) => {
      electronApp.emit('open-file', { preventDefault() {} }, p);
    }, fixture('two-material.obj'));
  });
  try {
    const row = await expectMeshRow(page);
    await expect(row).toHaveAttribute('data-has-vertex-colors', 'true');
    await expect(page.getByTestId('toast-success')).toContainText('Loaded mesh with 2 triangles');
    await expect(page.getByTestId('toast-warning')).toHaveCount(0);
  } finally {
    await close();
  }
});

test('an OBJ without its .mtl imports and names the missing file', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'phyto-missing-mtl-'));
  const obj = join(dir, 'two-material.obj');
  copyFileSync(fixture('two-material.obj'), obj);
  const { app, page, close } = await launchApp();
  try {
    await importFiles(app, page, 'import-auto', obj);
    await expectMeshRow(page);
    const toast = page.getByTestId('toast-warning');
    await expect(toast).toContainText('its material file is missing');
    await expect(toast).toContainText('two-material.obj uses two-material.mtl, which was not found');
    await expect(toast).not.toContainText('backend');
  } finally {
    await close();
    rmSync(dir, { recursive: true, force: true });
  }
});
