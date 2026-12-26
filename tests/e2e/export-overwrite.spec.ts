import { test, expect } from '@playwright/test';
import { join } from 'node:path';
import { copyFileSync, mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { launchApp, repoRoot } from './helpers/launchApp';
import { stubOpenDialog } from './helpers/stubOpenDialog';
import { stubExportFolder } from './helpers/exportFolder';
import { stubMessageBox, getMessageBoxCalls } from './helpers/stubMessageBox';
import { completeImportWizard } from './helpers/importWizard';

// Exporting scans asks for a FOLDER, so the OS never asks about replacing. An
// export back into the folder a scan came from, under its own name, replaced
// the user's raw data without a word. The app now asks, says when a file is one
// an open scan was imported from, and changes nothing unless told to.
test('an export asks before replacing files, and names the ones scans came from', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'phytograph-overwrite-'));
  const fixtures = join(repoRoot, 'tests', 'e2e', 'fixtures', 'sphere-scan');
  for (const f of ['sphere-with-grid.xml', 'sphere_scan0.xyz']) copyFileSync(join(fixtures, f), join(dir, f));
  const raw = join(dir, 'sphere_scan0.xyz');
  const original = readFileSync(raw, 'utf-8');

  const { app, page, close } = await launchApp();
  try {
    await stubOpenDialog(app, join(dir, 'sphere-with-grid.xml'));
    await page.getByTestId('tool-add-scan').click();
    await page.getByTestId('scan-import-xml').click();
    await completeImportWizard(page);
    await expect(page.locator('[data-testid="scan-row"]')).toHaveCount(1, { timeout: 40_000 });

    const exportOverRaw = async () => {
      await page.evaluate(() => (window as unknown as { __openExportPanel: () => void }).__openExportPanel());
      await expect(page.getByTestId('export-modal')).toBeVisible();
      await page.getByTestId('export-scan-mode-data').click();
      await page.getByTestId('export-scan-format-xyz').click();
      await stubExportFolder(app, page, dir, 'sphere_scan0');
      await page.getByTestId('export-scan-xml').click();
    };

    // Cancel: asked once, told what the file is, nothing changed.
    await stubMessageBox(app, 1);
    await exportOverRaw();
    await expect(page.getByTestId('toast-info').filter({ hasText: 'Export canceled' }))
      .toBeVisible({ timeout: 60_000 });
    const calls = await getMessageBoxCalls(app) as { message: string; detail: string; buttons: string[] }[];
    expect(calls).toHaveLength(1);
    expect(calls[0].message).toContain('"sphere_scan0.xyz" already exists');
    expect(calls[0].detail).toContain('an open scan was imported from');
    expect(calls[0].buttons).toEqual(['Replace', 'Cancel']);
    expect(readFileSync(raw, 'utf-8')).toBe(original);

    // Replace: the file is the export now, and no staging folder is left behind.
    await stubMessageBox(app, 0);
    await exportOverRaw();
    await expect(page.getByTestId('toast-success').filter({ hasText: 'Export Complete' }))
      .toBeVisible({ timeout: 60_000 });
    const replaced = readFileSync(raw, 'utf-8');
    expect(replaced).not.toBe(original);
    expect(replaced.startsWith('# x y z')).toBe(true);
    expect(readdirSync(dir).sort()).toEqual(['sphere-with-grid.xml', 'sphere_scan0.xyz']);
  } finally {
    await close();
    rmSync(dir, { recursive: true, force: true });
  }
});
