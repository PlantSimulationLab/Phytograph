import { test, expect } from '@playwright/test';
import { join } from 'node:path';
import { launchApp, repoRoot, type LaunchedApp } from './helpers/launchApp';
import { importFiles } from './helpers/importFiles';
import { completeImportWizard } from './helpers/importWizard';
import { resetToFreshScene } from './helpers/resetApp';
import { expectClassLegend } from './helpers/classLegend';

// Every supported point-cloud format imports through the UI as a streaming
// octree (not a flat in-renderer cloud). Before this, only the XYZ family
// went through the backend octree converter; PLY/PCD loaded flat via open3d
// and LAS/LAZ via the in-renderer parser / multipart upload. Now all formats
// route through convert_to_octree when dropped with a real disk path.
//
// Per CLAUDE.md Testing rules: live backend, drive the real UI via the file
// chooser, assert the concrete point count and octree-backing read from the
// rendered scan row. Each fixture is the same 60-point cylinder so the
// expected count is identical across formats.
//
// Shared session (CLAUDE.md E2E rule 6): one app + backend for the whole file,
// with File → New between formats. This spec previously called launchApp()
// per case, so the four formats started FOUR full Electron + PyInstaller
// instances (~1-1.5 GB RSS each). Nothing here is about launch lifecycle — the
// subject is which reader a format routes to — so that cost bought nothing and
// made the file a contention source: with `workers: 2` it ran beside another
// spec doing the same, and this file sits in the alphabetical `generate-*` /
// `import-*` shard next to the DEM and triangulation specs. That pairing is the
// documented flake shape in playwright.config.ts (heavy specs concurrent under
// a homogeneous shard, failing as timeouts rather than wrong answers), and it
// showed up here as an intermittent miss on the 20 s row-visibility wait.
const FIXTURES = join(repoRoot, 'tests', 'e2e', 'fixtures');

// The auto-name is the file's STEM, extension trimmed — so every case
// import as "tiny". They never collide: each test runs on a fresh scene.
// tiny.ascii is headerless with 5 space-delimited columns
// (x y z gps_time reflectance), mirroring a RiSCAN PRO export. `.ascii` was
// absent from every extension allowlist, so such a file skipped the wizard
// and fell through to the flat in-renderer parser — which on a real 1.25 GB
// scan reported the bogus "No data found in file".
// tiny.pth is a PyTorch torch.save archive in Pointcept's layout (coord, color,
// normal, segment, instance, strength), written by
// backend-api/tests/fixtures/generate_pth_fixtures.py.
const CASES = ['tiny.ply', 'tiny.pcd', 'tiny.las', 'tiny.laz', 'tiny.ascii', 'tiny.pth']
  .map(file => ({ file, name: file.replace(/\.[^.]+$/, '') }));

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

for (const { file, name } of CASES) {
  test(`imports ${file} as an octree-backed cloud`, async () => {
    const { app, page } = session;

    await importFiles(app, page, 'import-point-cloud', [join(FIXTURES, file)]);
    await completeImportWizard(page);

    const row = page.locator(`[data-testid="scan-row"][data-scan-name="${name}"]`);
    await expect(row).toBeVisible({ timeout: 20_000 });

    // All four fixtures are the same 60-point cylinder.
    expect(parseInt((await row.getAttribute('data-point-count')) ?? '0', 10)).toBe(60);
    // Load-bearing: the import went through the backend octree pipeline, not
    // a flat in-renderer parse.
    await expect(row).toHaveAttribute('data-octree', 'true');

    await expect(page.locator('canvas').first()).toBeAttached();
  });
}

test('a .pth offers its label tensors as Labels, and they color as classes', async () => {
  const { app, page } = session;
  await importFiles(app, page, 'import-point-cloud', [join(FIXTURES, 'tiny.pth')], { keepOpen: true });

  const wizard = page.getByTestId('file-browser');
  await expect(wizard).toBeVisible({ timeout: 30_000 });
  // coord x3, color x3, strength (intensity), normal x3, segment, instance.
  // scene_id is a string, not a per-point field, so it is not offered.
  await expect(page.getByTestId('import-wizard-column')).toHaveCount(12, { timeout: 30_000 });
  const roleOf = (header: string) =>
    page.getByTestId('import-wizard-column').filter({ hasText: header }).getByTestId('import-wizard-role');
  await expect(roleOf('segment')).toHaveValue('label');
  await expect(roleOf('instance')).toHaveValue('label');

  await page.getByTestId('file-browser-import').click();
  await expect(wizard).toBeHidden();

  const row = page.locator('[data-testid="scan-row"][data-scan-name="tiny"]');
  await expect(row).toBeVisible({ timeout: 20_000 });
  await expect(row).toHaveAttribute('data-point-count', '60');
  await expect(row).toHaveAttribute('data-selected', 'true');

  await page.getByRole('button', { name: 'Display' }).click();
  const colorMode = page.getByTestId('display-color-mode');
  await expect(colorMode).toBeVisible();
  // Normals arrive under the canonical slugs, so they are offered as normals.
  await expect(colorMode.locator('option[value="scalar:nx"]')).toHaveCount(1);

  await colorMode.selectOption('scalar:instance');
  await expectClassLegend(page);
  const legend = page.getByTestId('class-legend');
  await expect(legend).toHaveAttribute('data-legend-attribute', 'instance');
  await expect(page.getByTestId('colorbar')).toBeHidden();

  // `segment` holds Pointcept's -1 ignore label beside classes 0..2: a negative
  // class id must still reach the octree and color as a class.
  await colorMode.selectOption('scalar:segment');
  await expect(legend).toHaveAttribute('data-legend-attribute', 'segment');
  await expect(page.getByTestId('colorbar')).toBeHidden();
  await expect(legend).toContainText('-1');
});
