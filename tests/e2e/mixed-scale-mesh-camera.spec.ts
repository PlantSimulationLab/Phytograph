import { test, expect } from '@playwright/test';
import { join } from 'node:path';
import { launchApp, repoRoot, type LaunchedApp } from './helpers/launchApp';
import { importFiles } from './helpers/importFiles';
import { completeImportWizard } from './helpers/importWizard';
import { wheelNotches } from './helpers/wheel';

// The reported failure: a ~2 m cucumber cloud (imported in millimeters), then
// an OBJ written in the same millimeter coordinates but read as meters, so the
// mesh is ~1000x the cloud. The viewport locked "super zoomed in" and the wheel
// would not zoom out.
//
// The camera's zoom limits came from the cloud's percentile extent alone, which
// deliberately left meshes out. So maxDistance was 40x the CLOUD. Framing the
// new mesh asked for 2x the MESH, OrbitControls clamped that to maxDistance and
// parked the camera inside the mesh, and both outward zoom clamps then refused
// every notch. Same shape here: a ~20 m cloud plus a 2 km cube.
//
// One test, so a per-test launch would cost the same as a shared one.

const CLOUD = join(repoRoot, 'tests', 'e2e', 'fixtures', 'multi_tree.xyz');
const MESH = join(repoRoot, 'tests', 'e2e', 'fixtures', 'giant-cube-mesh.obj');
const MESH_CENTER = [0, 0, 1000];
const MESH_SIZE = 2000;

let session: LaunchedApp;
test.beforeAll(async () => {
  session = await launchApp();
});
test.afterAll(async () => {
  await session?.close();
});

const readState = () => session.page.evaluate(() => (window as any).__getCameraState());

function distTo(s: any, worldPoint: number[]): number {
  const p = worldPoint.map((v, i) => v - s.displayOffset[i]);
  return Math.hypot(s.position[0] - p[0], s.position[1] - p[1], s.position[2] - p[2]);
}

test('a mesh far larger than the cloud is framed whole, and the wheel zooms back out', async () => {
  const { app, page } = session;

  await importFiles(app, page, 'import-auto', CLOUD);
  await completeImportWizard(page);
  await expect(
    page.locator('[data-testid="scan-row"][data-scan-name="multi_tree"]'),
  ).toBeVisible({ timeout: 20_000 });
  await page.waitForFunction(
    () => (window as any).__getCameraState?.()?.framedContent === true,
    { timeout: 20_000 },
  );
  // The cloud alone sets a ~20 m scale; the bug needs that starting point.
  const before = await readState();
  expect(before.zoomLimits.scale).toBeLessThan(100);

  await importFiles(app, page, 'import-auto', MESH);
  await expect(
    page.locator('[data-testid="mesh-row"][data-mesh-name="giant-cube-mesh"]'),
  ).toBeVisible({ timeout: 20_000 });
  // The mesh frames itself on a 50 ms timer after it appears.
  await expect.poll(
    async () => distTo(await readState(), MESH_CENTER),
    { timeout: 10_000 },
  ).toBeGreaterThan(MESH_SIZE);

  const framed = await readState();
  // The limits now cover the mesh, so the frame (2x its size) is not clamped.
  expect(framed.zoomLimits.scale).toBeGreaterThanOrEqual(MESH_SIZE * 0.99);
  expect(framed.zoomLimits.maxDistance).toBeGreaterThan(2 * MESH_SIZE);
  // Before the fix: clamped to 40x the cloud's scale, inside the 2 km cube.
  const framedDist = distTo(framed, MESH_CENTER);
  expect(framedDist).toBeGreaterThan(1.5 * MESH_SIZE);
  expect(framedDist).toBeLessThan(3 * MESH_SIZE);

  // "Fit everything" fits the union of the cloud and the mesh. The cloud
  // (x -2.1..15, y -2.4..8.6, z -1.1..20.6) lies inside the cube except its
  // floor, which sits ~1 m below the cube's z = 0.
  const fb = framed.framingBounds;
  for (const s of fb.size) expect(s).toBeGreaterThanOrEqual(MESH_SIZE * 0.99);
  expect(fb.size[2]).toBeLessThan(MESH_SIZE * 1.01);
  MESH_CENTER.forEach((v, i) => expect(Math.abs(fb.center[i] - v)).toBeLessThan(5));

  // Zoom out from the middle of the viewport: the camera must move away.
  const canvas = page.locator('canvas').first();
  const box = (await canvas.boundingBox())!;
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await wheelNotches(page, 5);
  await expect.poll(
    async () => distTo(await readState(), MESH_CENTER),
    { timeout: 5_000 },
  ).toBeGreaterThan(framedDist * 1.2);

  // And back in: zoom is alive in both directions.
  const out = distTo(await readState(), MESH_CENTER);
  await wheelNotches(page, -5);
  await expect.poll(
    async () => distTo(await readState(), MESH_CENTER),
    { timeout: 5_000 },
  ).toBeLessThan(out * 0.8);
});
