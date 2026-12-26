import { test, expect } from '@playwright/test';
import { join } from 'node:path';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { launchApp, repoRoot, type LaunchedApp } from './helpers/launchApp';
import { importFiles } from './helpers/importFiles';
import { completeImportWizard } from './helpers/importWizard';
import { resetToFreshScene } from './helpers/resetApp';
import { stubOpenDialog } from './helpers/stubOpenDialog';
import { stubSaveDialog } from './helpers/stubSaveDialog';

const FIXTURE = join(repoRoot, 'tests', 'e2e', 'fixtures', 'tiny.xyz');
// A Helios scan XML that carries a defined scanner origin (0.5, -1.0, 0.25) and
// references tiny.xyz alongside it, so the import attaches both params and data.
const SCAN_XML = join(repoRoot, 'tests', 'e2e', 'fixtures', 'tiny-scan.xml');
// A 30 m cube spanning (10,10,10)..(40,40,40) — a cloud whose extent dwarfs the
// detail you'd zoom into. Used by the constant-screen-size gizmo test.
const LARGE_FIXTURE = join(repoRoot, 'tests', 'e2e', 'fixtures', 'large-extent.xyz');
// A 6 m plot with a one-sided halo of far strays that puts the RAW bounding-box
// center ~960 m off the points — the shape of a real terrestrial scan.
const HALO_FIXTURE = join(repoRoot, 'tests', 'e2e', 'fixtures', 'outlier-halo.xyz');

// Translate tool on an octree-backed cloud. The tool is a DRAFT editor with an
// explicit OK/Cancel flow (the pop-up the user drives):
//
//   1. Typing a value (or dragging the gizmo, or the Blender-style T-modal)
//      updates the viewport LIVE but does NOT bake. The values do NOT auto-reset.
//   2. OK bakes the pending translation into real geometry, then closes.
//   3. Cancel / X→Discard revert to baseline; nothing is baked.
//   4. While the panel is open, other tools are locked (can't compute against a
//      half-applied draft).
//
// Two underlying correctness properties these tests also guard:
//
//  - The offset must REACH the rendered points: a PointCloudOctree attaches to
//    the SCENE ROOT, not the cloud's <group>, so an early bug left the points
//    put while the bounds/gizmo moved. `net.x` on the live octree checks this.
//  - OK must BAKE into geometry: the backend session held untranslated points,
//    and the Helios path (triangulate/LAD) had no translation field — so a
//    compute op silently ran against un-moved points. The triangulate test
//    asserts on real exported OBJ vertex coordinates, which a render-position
//    check cannot catch.
test.describe('translate cloud', () => {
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

  // Export the selected mesh to OBJ through the real Export dialog and return
  // the file's text. Mesh export writes through the native Save dialog + the
  // real fs IPC, so we redirect the dialog to a tmp file (an OS-native window
  // can't be clicked) and read back the bytes actually written.
  async function exportMeshObj(stem: string): Promise<string> {
    const { app, page } = session;
    const dir = mkdtempSync(join(tmpdir(), 'translate-export-'));
    try {
      const objPath = join(dir, `${stem}.obj`);
      await stubSaveDialog(app, objPath);
      await page.evaluate(() => (window as any).__openExportPanel?.());
      await expect(page.getByTestId('export-modal')).toBeVisible();
      await page.getByTestId('export-mesh-obj').click();
      await expect(page.getByTestId('toast-title').filter({ hasText: 'Export Complete' }))
        .toBeVisible({ timeout: 20_000 });
      return readFileSync(objPath, 'utf8');
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  }

  // Import the fixture and wait for its octree to stream in.
  async function importTiny() {
    const { app, page } = session;
    await importFiles(app, page, 'import-auto', FIXTURE);
    await completeImportWizard(page);

    const cloudRow = page.locator('[data-testid="scan-row"][data-scan-name="tiny"]');
    await expect(cloudRow).toBeVisible({ timeout: 20_000 });
    // Load-bearing: this must be an octree cloud, the path the bugs affected.
    await expect(cloudRow).toHaveAttribute('data-octree', 'true');
    // Freshly imported scan is auto-selected, so the transform tools target it.
    // (No re-click — a plain click on the sole selection toggles it off.)
    await expect(cloudRow).toHaveAttribute('data-selected', 'true');

    await page.waitForFunction(() => {
      const reg = (window as any).__octreePositions;
      return reg && Object.keys(reg).length === 1;
    }, { timeout: 20_000 });
    return cloudRow;
  }

  // Read the live octree position entry for the cloud's CURRENT cacheId.
  //
  // Keying by the row's `data-octree-cache-id` (not `Object.keys(reg)[0]`) is
  // load-bearing: baking rebuilds the octree under a new cacheId, and during the
  // remount the outgoing entry can still be in the registry alongside the new
  // one. Reading an arbitrary key then returns the stale pre-bake entry — which
  // reports net.x === 5 and makes it look like nothing was baked.
  const readEntry = async (scanName = 'tiny') => {
    const cacheId = await session.page
      .locator(`[data-testid="scan-row"][data-scan-name="${scanName}"]`)
      .getAttribute('data-octree-cache-id');
    if (!cacheId) throw new Error('cloud row has no octree cache id');
    return session.page.evaluate((id) => {
      const reg = (window as any).__octreePositions;
      return (reg?.[id] ?? null) as {
        net: { x: number; y: number; z: number };
        world: { x: number; y: number; z: number };
      } | null;
    }, cacheId);
  };

  // readEntry, but fails the poll instead of throwing while the octree for a
  // freshly-rebuilt cacheId is still streaming in.
  const readEntryWhenReady = async (scanName = 'tiny') => {
    // Poll: right after import (and right after a bake rebuild) the row's
    // data-octree-cache-id and the registry entry for it can settle a frame
    // apart, so a one-shot read can miss. Retry until the current cacheId's
    // entry is present.
    let last: Awaited<ReturnType<typeof readEntry>> = null;
    await expect.poll(async () => {
      last = await readEntry(scanName);
      return last !== null;
    }, { timeout: 20_000, intervals: [100, 250, 500] }).toBe(true);
    if (!last) throw new Error('octree entry not registered yet');
    return last;
  };

  // Open the Translate tool (the OK/Cancel panel). Its toolbar button is
  // `tool-cloud-translate`; the panel appears with the selection targeted.
  async function openTranslateTool() {
    const { page } = session;
    await page.getByTestId('tool-cloud-translate').click();
    await expect(page.getByTestId('translate-panel')).toBeVisible();
  }

  // Type an exact axis value into the panel input. Updates the DRAFT + viewport
  // live; does NOT bake (that's the OK button). Requires the panel to be open.
  async function typeTranslate(axis: 'x' | 'y' | 'z', value: string) {
    const input = session.page.getByTestId(`translate-input-${axis}`);
    await input.fill(value);
    await input.press('Enter');  // commit the draft value (debounceMs=0, but be explicit)
  }

  // Set a translate value via the Blender-style T-modal (a separate input path
  // that now feeds the SAME draft — no bake on Enter). Requires the Translate
  // tool to be open first (the cloud T-gesture is gated on translate mode).
  async function tModalTranslate(axis: 'x' | 'y' | 'z', value: string) {
    const { page } = session;
    const canvas = page.locator('canvas').first();
    const box = await canvas.boundingBox();
    if (!box) throw new Error('canvas has no bounding box');
    // Move focus to <body> so the window keydown handler owns every key. Two
    // hazards this avoids: (a) a focused panel INPUT makes isInputFocused() true
    // and swallows the keys; (b) a focused BUTTON (e.g. the toolbar toggle just
    // clicked to open the tool) turns Enter into a button *click*, which would
    // toggle the tool instead of committing the modal. Focusing body neutralizes
    // both — the modal's own keydown handler then sees t / digits / Enter.
    const focusBody = () => page.evaluate(() => {
      (document.activeElement as HTMLElement | null)?.blur();
      document.body.focus();
    });
    await focusBody();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);

    await page.keyboard.press('t');
    await expect(page.getByTestId('transform-hud')).toHaveAttribute('data-transform-op', 'translate');
    await page.keyboard.press(axis);
    await expect(page.getByTestId('transform-hud')).toHaveAttribute('data-transform-axis', axis);
    for (const ch of value) await page.keyboard.press(ch);
    // The HUD echoes the typed buffer; wait for it so we know the digits landed
    // in the modal before committing.
    await expect(page.getByTestId('transform-hud')).toContainText(value);
    // Commit the modal with a LEFT CLICK in the viewport (the HUD's "click ·
    // ↵ confirm" path), not Enter: a window-level mousedown listener commits
    // the modal regardless of focus, sidestepping the focus tug-of-war between
    // the panel inputs (which stopPropagation Enter) and the toolbar button
    // (where Enter would re-toggle the tool). updateModal prefers the typed
    // numericBuffer over the mouse position, so the click keeps the value.
    await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
    // HUD gone → T-modal committed the draft; the panel stays open (not baked).
    await expect(page.getByTestId('transform-hud')).toHaveCount(0);
    await expect(page.getByTestId('translate-panel')).toBeVisible();
  }

  // Type an exact rotation value (degrees) into the panel. Updates the DRAFT +
  // viewport live; does NOT bake. Requires the panel to be open.
  async function typeRotate(axis: 'x' | 'y' | 'z', value: string) {
    const input = session.page.getByTestId(`rotation-input-${axis}`);
    await input.fill(value);
    await input.press('Enter');
  }

  // Open the Scene Origin panel and set an exact world origin via the numeric
  // inputs. Leaves the panel open; caller closes it (or opens Transform next).
  async function setSceneOrigin(x: string, y: string, z: string) {
    const { page } = session;
    await page.getByTestId('tool-set-scene-origin').click();
    await expect(page.getByTestId('scene-origin-panel')).toBeVisible();
    for (const [axis, v] of [['x', x], ['y', y], ['z', z]] as const) {
      const input = page.getByTestId(`scene-origin-input-${axis}`);
      await input.fill(v);
      await input.press('Enter');
    }
    await expect(page.getByTestId('scene-origin-panel')).toHaveAttribute('data-has-origin', 'true');
    // Close the origin panel so the Transform tool can open (panels are exclusive).
    await page.getByTestId('scene-origin-close').click();
    await expect(page.getByTestId('scene-origin-panel')).toBeHidden();
  }

  // Click Apply, wait for the bake to finish, then close the (still open) tool.
  async function clickOK() {
    const { page } = session;
    // Apply commits and leaves the tool open (fields back to zero); then close.
    await page.getByTestId('translate-ok').click();
    await expect(page.getByTestId('translate-panel')).toHaveAttribute('data-dirty', 'false', { timeout: 60_000 });
    await expect(page.getByTestId('translate-panel')).toHaveAttribute('data-applying', 'false');
    await page.getByTestId('translate-cancel').click();
    await expect(page.getByTestId('translate-panel')).toBeHidden();
  }

  test('typing a value updates the viewport as a draft, then OK bakes it', async () => {
    await importTiny();

    // Baseline: untranslated cloud has zero NET offset on top of its loader base.
    const before = await readEntryWhenReady();
    expect(before.net).toEqual({ x: 0, y: 0, z: 0 });

    // Regression guard for the "corner slammed to the origin" bug: the fixture
    // cylinder is centered at (x,y)=(0,0) spanning [-0.3,0.3], so its min-corner
    // (the octree's world position) must sit at clearly-negative x/y — NOT at the
    // origin, which is what overwriting the loader's base offset produced.
    expect(before.world.x).toBeLessThan(-0.05);
    expect(before.world.y).toBeLessThan(-0.05);

    await openTranslateTool();
    await typeTranslate('x', '5');

    // DRAFT phase: the viewport follows LIVE (net offset = +5) but the geometry
    // is NOT baked yet — this is the key UX the user asked for. The panel stays
    // open and reports it's dirty. Crucially, the value does NOT reset to 0.
    await expect.poll(async () => {
      const e = await readEntry();
      return e ? Math.round(e.net.x * 1000) / 1000 : null;
    }, { timeout: 10_000, intervals: [100, 250] }).toBe(5);
    await expect(session.page.getByTestId('translate-panel')).toHaveAttribute('data-dirty', 'true');
    // The draft is stable — it must NOT auto-bake/auto-reset after a delay.
    await session.page.waitForTimeout(800);
    expect(Math.round(((await readEntryWhenReady()).net.x) * 1000) / 1000).toBe(5);

    // COMMIT: OK bakes. Now the cloud is +5 in real WORLD position and the
    // render-only NET offset is back to zero (the move lives in geometry).
    await clickOK();
    await expect.poll(async () => {
      const e = await readEntry();
      if (!e) return null;
      return {
        netX: Math.round(e.net.x * 1000) / 1000,
        worldDx: Math.round((e.world.x - before.world.x) * 1000) / 1000,
      };
    // `worldDx` is the assertion that matters: the cloud is drawn +5 in world.
    //
    // `netX` is deliberately NOT checked. It used to be 0 because a translate
    // re-tiled the octree and cleared the draft; a translate now poses the
    // existing octree instead (re-tiling is O(file) and the pose is free), so
    // netX legitimately stays at the offset. Asserting it would pin the
    // mechanism rather than the result.
    }, { timeout: 60_000, intervals: [250, 500, 1000] }).toMatchObject({ worldDx: 5 });

    // Y/Z untouched.
    const after = await readEntryWhenReady();
    expect(Math.abs(after.world.y - before.world.y)).toBeLessThan(1e-3);
    expect(Math.abs(after.world.z - before.world.z)).toBeLessThan(1e-3);
  });

  test('Cancel discards the pending translation (viewport reverts, nothing baked)', async () => {
    await importTiny();
    const before = await readEntryWhenReady();

    await openTranslateTool();
    await typeTranslate('x', '5');
    // Draft applied live.
    await expect.poll(async () => {
      const e = await readEntry();
      return e ? Math.round(e.net.x * 1000) / 1000 : null;
    }, { timeout: 10_000, intervals: [100, 250] }).toBe(5);

    // Cancel: panel closes, offset reverts to baseline, NOTHING baked (world
    // position unchanged, net back to 0).
    await session.page.getByTestId('translate-cancel').click();
    await expect(session.page.getByTestId('translate-panel')).toBeHidden();
    const after = await readEntryWhenReady();
    expect(Math.abs(after.net.x)).toBeLessThan(1e-3);
    expect(Math.abs(after.world.x - before.world.x)).toBeLessThan(1e-3);
  });

  test('X-close with pending changes prompts, and Discard reverts', async () => {
    await importTiny();
    const before = await readEntryWhenReady();

    await openTranslateTool();
    await typeTranslate('x', '5');
    await expect.poll(async () => {
      const e = await readEntry();
      return e ? Math.round(e.net.x * 1000) / 1000 : null;
    }, { timeout: 10_000, intervals: [100, 250] }).toBe(5);

    // Clicking X with unsaved changes must PROMPT (not silently close/apply).
    await session.page.getByTestId('translate-close').click();
    await expect(session.page.getByTestId('translate-close-confirm')).toBeVisible();

    // Discard → revert to baseline, nothing baked.
    await session.page.getByTestId('translate-confirm-discard').click();
    await expect(session.page.getByTestId('translate-panel')).toBeHidden();
    const after = await readEntryWhenReady();
    expect(Math.abs(after.net.x)).toBeLessThan(1e-3);
    expect(Math.abs(after.world.x - before.world.x)).toBeLessThan(1e-3);
  });

  test('the T-modal (press T) feeds the same draft and OK bakes it', async () => {
    await importTiny();
    const before = await readEntryWhenReady();

    await openTranslateTool();
    await tModalTranslate('x', '5');
    // T-modal updated the DRAFT (net +5), panel still open, not baked.
    await expect.poll(async () => {
      const e = await readEntry();
      return e ? Math.round(e.net.x * 1000) / 1000 : null;
    }, { timeout: 10_000, intervals: [100, 250] }).toBe(5);

    await clickOK();
    await expect.poll(async () => {
      const e = await readEntry();
      if (!e) return null;
      return {
        netX: Math.round(e.net.x * 1000) / 1000,
        worldDx: Math.round((e.world.x - before.world.x) * 1000) / 1000,
      };
    // `worldDx` is the assertion that matters: the cloud is drawn +5 in world.
    //
    // `netX` is deliberately NOT checked. It used to be 0 because a translate
    // re-tiled the octree and cleared the draft; a translate now poses the
    // existing octree instead (re-tiling is O(file) and the pose is free), so
    // netX legitimately stays at the offset. Asserting it would pin the
    // mechanism rather than the result.
    }, { timeout: 60_000, intervals: [250, 500, 1000] }).toMatchObject({ worldDx: 5 });
  });

  // Two properties of the Transform gizmo, both driven through the real UI.
  //
  // 1. It is sized in SCREEN PIXELS, not off the cloud's bounds. `size` used to
  //    be `bounds.size.length() / 3`, so on a survey-scale cloud the arrows were
  //    tens of meters long. Framed on the whole cloud that looks fine, but the
  //    moment you zoom in to work on a detail — the normal reason to open
  //    Transform — every handle is far outside the viewport and the tool is
  //    unusable until you zoom back out.
  //
  // 2. It is anchored on the SCENE ORIGIN, concentric with the rotation rings.
  //    The arrows used to sit on the cloud's bounds center while the rings sat on
  //    the origin, so the two halves of one tool were drawn arbitrarily far apart.
  //
  // The test sets the origin well away from the cloud's bounds center, zooms in,
  // then grabs the arrow at the fixed pixel offset where a constant-size gizmo
  // draws its head. Either regression puts nothing at that pixel — the head is
  // meters off screen (1), or it's over by the bounds center (2) — the
  // pointerdown hits empty space and the draft stays at zero.
  test('the Transform gizmo is a fixed on-screen size, anchored on the scene origin', async () => {
    const { app, page } = session;

    await importFiles(app, page, 'import-auto', LARGE_FIXTURE);
    await completeImportWizard(page);
    const row = page.locator('[data-testid="scan-row"][data-scan-name="large-extent"]');
    await expect(row).toBeVisible({ timeout: 20_000 });
    await expect(row).toHaveAttribute('data-selected', 'true');
    await page.waitForFunction(() => {
      const reg = (window as any).__octreePositions;
      return reg && Object.keys(reg).length === 1;
    }, { timeout: 20_000 });

    // The fixture spans (10,10,10)..(40,40,40), so its bounds center is ~(25,25,25).
    // Put the origin at a corner instead: if the arrows regressed to the bounds
    // center they are ~26 m away from where this test clicks — at the zoom below,
    // thousands of pixels.
    const ORIGIN: [number, number, number] = [10, 10, 10];
    await page.getByTestId('tool-set-scene-origin').click();
    await expect(page.getByTestId('scene-origin-panel')).toBeVisible();
    for (const [axis, v] of [['x', '10'], ['y', '10'], ['z', '10']] as const) {
      const input = page.getByTestId(`scene-origin-input-${axis}`);
      await input.fill(v);
      await input.press('Enter');
    }
    await expect(page.getByTestId('scene-origin-panel')).toHaveAttribute('data-has-origin', 'true');
    // Look at the origin ("Frame origin" in the panel) — a corner of the cloud is
    // outside the default framing, and the gizmo has to be on screen to grab.
    await page.getByTestId('scene-origin-frame').click();
    // Close the origin panel so the Transform tool can open (panels are exclusive).
    await page.getByTestId('scene-origin-close').click();
    await expect(page.getByTestId('scene-origin-panel')).toBeHidden();

    const cam = await page.evaluate(() => (window as any).__getCameraState?.());
    const bmin = cam.bounds.min as number[];
    const bmax = cam.bounds.max as number[];
    const extent = Math.hypot(bmax[0] - bmin[0], bmax[1] - bmin[1], bmax[2] - bmin[2]);
    // Load-bearing: the whole point is a cloud far larger than the gizmo's ~90 px.
    // If the fixture ever shrank, a bounds-sized gizmo would pass too.
    expect(extent).toBeGreaterThan(20);
    // ...and that the origin is genuinely off the bounds center, or property 2
    // is untested.
    const boundsCenter = [(bmin[0] + bmax[0]) / 2, (bmin[1] + bmax[1]) / 2, (bmin[2] + bmax[2]) / 2];
    expect(Math.hypot(
      boundsCenter[0] - ORIGIN[0], boundsCenter[1] - ORIGIN[1], boundsCenter[2] - ORIGIN[2],
    )).toBeGreaterThan(10);

    await openTranslateTool();

    // Zoom in to a realistic "working on a detail" distance: roughly a 1 m field
    // of view on a 30 m cloud. Stepped with a re-check rather than a fixed notch
    // count — the wheel is zoom-to-cursor with a latched depth anchor, so how far
    // one notch travels depends on what it picked, and a fixed count either
    // undershoots or slams into the minDistance clamp (~3 mm), where even a
    // centimeter projects off screen and the probes below can't be taken.
    const camDist = async () => {
      const st = await page.evaluate(() => (window as any).__getCameraState?.());
      return Math.hypot(
        st.position[0] - st.target[0], st.position[1] - st.target[1], st.position[2] - st.target[2],
      ) as number;
    };
    const TARGET_DIST = 1.0;
    for (let i = 0; i < 40 && (await camDist()) > TARGET_DIST; i++) {
      // Re-aim each step: the origin drifts on screen as the camera flies in, and
      // zoom-to-cursor follows the pointer.
      const at = await worldToScreen(ORIGIN);
      await page.mouse.move(at.x, at.y);
      await page.mouse.wheel(0, -120);
    }
    const finalDist = await camDist();
    expect(finalDist).toBeLessThan(extent / 10);
    // Guard the other side too — at the clamp the probes below cannot be taken.
    expect(finalDist).toBeGreaterThan(0.05);

    // Where the gizmo center now projects, and the on-screen direction of each
    // axis. Pick the axis with the longest screen projection: the default
    // three-quarter view leaves one axis nearly edge-on, and dragging a
    // few-pixel-long arrow proves nothing.
    const screenCenter = await worldToScreen(ORIGIN);
    // Step a SMALL distance along each axis: at this zoom a full meter projects
    // off screen (which is the whole point), and worldToScreen refuses to return
    // a point outside the frustum. Only the direction and the px-per-meter ratio
    // are used, and both are linear in the step.
    const PROBE_M = finalDist / 50;
    const dirs = await Promise.all([0, 1, 2].map(async (i) => {
      const tip: [number, number, number] = [ORIGIN[0], ORIGIN[1], ORIGIN[2]];
      tip[i] += PROBE_M;
      const q = await worldToScreen(tip);
      return { dx: (q.x - screenCenter.x) / PROBE_M, dy: (q.y - screenCenter.y) / PROBE_M };
    }));
    let best = 0;
    dirs.forEach((d, i) => {
      if (Math.hypot(d.dx, d.dy) > Math.hypot(dirs[best].dx, dirs[best].dy)) best = i;
    });
    // Pixels per world METER along that axis (PROBE_M already divided out).
    const len = Math.hypot(dirs[best].dx, dirs[best].dy);
    const unit = { x: dirs[best].dx / len, y: dirs[best].dy / len };

    // The test is only meaningful if this viewpoint is one where the OLD sizing
    // actually failed. Old arrow length was `bounds.size.length() / 3` world
    // units; at `len` px per meter it has to overshoot the viewport for the grab
    // below to distinguish the two behaviors.
    const oldArrowPx = (extent / 3) * len;
    const canvasBox = (await page.locator('canvas').first().boundingBox())!;
    expect(oldArrowPx).toBeGreaterThan(Math.max(canvasBox.width, canvasBox.height));

    // Grab the ARROWHEAD of a constant-size gizmo: the shaft runs to 0.8 of the
    // nominal size and the cone to ~1.05, so ~0.92 × 90 px lands on the head.
    const grab = { x: screenCenter.x + unit.x * 83, y: screenCenter.y + unit.y * 83 };
    // The handle must be what is actually under that pixel — if a toast or panel
    // covers it, the drag would silently test nothing.
    expect(await page.evaluate(
      ([px, py]) => document.elementFromPoint(px as number, py as number)?.tagName,
      [grab.x, grab.y],
    )).toBe('CANVAS');

    await page.mouse.move(grab.x, grab.y);
    await page.mouse.move(grab.x, grab.y);   // settle: zero the travel r3f reports as delta
    await page.mouse.down();
    // Several moves — the drag handler treats the first as its baseline sample.
    await page.mouse.move(grab.x + unit.x * 20, grab.y + unit.y * 20, { steps: 4 });
    await page.mouse.move(grab.x + unit.x * 60, grab.y + unit.y * 60, { steps: 6 });
    await page.mouse.up();

    // The drag reached the gizmo and moved the DRAFT along that axis only.
    const axis = (['x', 'y', 'z'] as const)[best];
    const draft = await readEntryWhenReady('large-extent');
    expect(Math.abs(draft.net[axis])).toBeGreaterThan(1e-3);
    for (const other of ['x', 'y', 'z'] as const) {
      if (other !== axis) expect(Math.abs(draft.net[other])).toBeLessThan(1e-6);
    }
    // Nothing baked yet — this is still the draft the panel owns.
    await expect(page.getByTestId('translate-panel')).toHaveAttribute('data-dirty', 'true');
    await page.getByTestId('translate-cancel').click();
    await expect(page.getByTestId('translate-panel')).toBeHidden();
  });

  // The bug that motivated baking: a translated cloud fed to a COMPUTE tool.
  // Triangulation reads points by session_id, and HeliosScanEntry/PointSource
  // carried no translation for the Helios path — so the mesh came back at the
  // cloud's ORIGINAL location while the user saw the cloud 5 m away. Asserting
  // on real exported OBJ vertex coordinates is what catches that.
  test('a translated cloud triangulates at its translated position', async () => {
    const { page } = session;

    const cloudRow = await importTiny();

    const before = await readEntryWhenReady();
    await openTranslateTool();
    await typeTranslate('x', '5');
    await clickOK();
    // Wait for the bake to land: the geometry moved +5 AND the render-only
    // offset is back to zero (i.e. the new, post-bake octree is the one mounted).
    await expect.poll(async () => {
      const e = await readEntry();
      if (!e) return null;
      return {
        netX: Math.round(e.net.x * 1000) / 1000,
        worldDx: Math.round((e.world.x - before.world.x) * 1000) / 1000,
      };
    // `worldDx` is the assertion that matters: the cloud is drawn +5 in world.
    //
    // `netX` is deliberately NOT checked. It used to be 0 because a translate
    // re-tiled the octree and cleared the draft; a translate now poses the
    // existing octree instead (re-tiling is O(file) and the pose is free), so
    // netX legitimately stays at the offset. Asserting it would pin the
    // mechanism rather than the result.
    }, { timeout: 60_000, intervals: [250, 500, 1000] }).toMatchObject({ worldDx: 5 });

    // Triangulate through the real UI. Ball pivoting, not Poisson: Open3D
    // 0.19.0's Poisson fails nondeterministically on ~6% of calls, and the
    // subject here is the TRANSLATION — the mesh is just a carrier for it, so
    // there is no reason to inherit that flake rate. Ball pivoting is exactly
    // deterministic on this fixture and needs no depth parameter.
    await expect(cloudRow).toHaveAttribute('data-selected', 'true');
    await page.getByTestId('tool-triangulate').click();
    const triModal = page.getByTestId('triangulation-popup');
    await expect(triModal).toBeVisible();
    await triModal.getByTestId('triangulation-method').selectOption('ball_pivoting');
    await triModal.getByTestId('triangulation-run-button').click();

    const meshRow = page.getByTestId('mesh-row').first();
    await expect(meshRow).toBeVisible({ timeout: 60_000 });

    // Export the mesh to OBJ and read its real vertex coordinates off disk.
    await meshRow.click();
    await expect(meshRow).toHaveAttribute('data-selected', 'true');
    const obj = await exportMeshObj('translated');

    const xs = obj.split('\n')
      .filter((l) => l.startsWith('v '))
      .map((l) => parseFloat(l.slice(2).trim().split(/\s+/)[0]))
      .filter((n) => Number.isFinite(n));
    expect(xs.length).toBeGreaterThan(0);

    // The fixture cylinder spans x ∈ [-0.3, 0.3]; translated by +5 the mesh must
    // span roughly [4.7, 5.3]. Before the fix it came back at [-0.3, 0.3] — the
    // silent failure this guards. Bounds are loose to tolerate Poisson's
    // surface-extraction overshoot, but nowhere near the untranslated range.
    const minX = Math.min(...xs);
    const maxX = Math.max(...xs);
    expect(minX).toBeGreaterThan(4.0);
    expect(maxX).toBeLessThan(6.0);
  });

  // A baked translate is a permanent, non-undoable commit (like a filter/erase).
  // Before the review fix, the commit points recorded an undo entry whose `after`
  // was the not-yet-baked render offset; the bake then zeroed it, leaving a stale
  // entry. This asserts the intended contract: after a translate + bake, Undo
  // does NOT snap the cloud back (the geometry move stands), and — critically —
  // it does not double-move it either. The bake's scene.boundary purges the
  // touching history, so Undo is a no-op on this cloud.
  test('undo after a baked translate leaves the cloud moved (non-undoable)', async () => {
    const before = await (async () => { await importTiny(); return readEntryWhenReady(); })();

    await openTranslateTool();
    await typeTranslate('x', '5');
    await clickOK();
    await expect.poll(async () => {
      const e = await readEntry();
      if (!e) return null;
      return Math.round((e.world.x - before.world.x) * 1000) / 1000;
    }, { timeout: 60_000, intervals: [250, 500, 1000] }).toBe(5);

    // Undo. If the stale-history bug were present, this would either snap the
    // render offset around or (on redo) double-move; the correct behavior is
    // that the baked +5 geometry stays put.
    await session.page.keyboard.press('Meta+z');
    await session.page.keyboard.press('Control+z');  // cross-platform under E2E

    // Give any (incorrect) undo a chance to take effect, then assert the world
    // position is STILL +5 and the net offset is STILL 0.
    await session.page.waitForTimeout(500);
    const after = await readEntryWhenReady();
    // Still +5 in world — the point of the test. `net.x` is not checked: a
    // translate now poses the octree rather than re-tiling it, so the offset
    // lives in the pose instead of in the octree's own coordinates.
    expect(Math.round((after.world.x - before.world.x) * 1000) / 1000).toBe(5);
  });

  // Move to Origin is a canned cloud translation — it must bake too, or it
  // reintroduces the exact silent-offset bug for a different entry point. The
  // fixture cylinder is centered at (x,y)=(0,0), so to get a non-trivial recenter
  // we first translate it +5, bake, THEN Move to Origin and assert the cloud
  // returns to ~0 in real world position (net offset 0 = baked, not a render
  // offset).
  test('Move to Origin bakes the recentering into geometry', async () => {
    const before = await (async () => { await importTiny(); return readEntryWhenReady(); })();

    // First move it +5 and bake (so the recenter has something non-trivial to
    // undo). The Translate tool must be CLOSED before Move to Origin, which is
    // guarded (grayed out) while the Translate panel is open.
    await openTranslateTool();
    await typeTranslate('x', '5');
    await clickOK();
    await expect.poll(async () => {
      const e = await readEntry();
      return e ? Math.round((e.world.x - before.world.x) * 1000) / 1000 : null;
    }, { timeout: 60_000, intervals: [250, 500, 1000] }).toBe(5);

    // Invoke Move to Origin via the command palette (Cmd/Ctrl+K → type → Enter).
    // Cmd+K is a TOGGLE, so press exactly one modifier combo (pressing both would
    // open then immediately re-close it). Retry the other modifier only if the
    // first didn't surface the input (covers both macOS and Linux CI).
    const paletteInput = session.page.getByPlaceholder('Search commands...');
    await session.page.keyboard.press('Meta+k');
    if (!(await paletteInput.isVisible().catch(() => false))) {
      await session.page.keyboard.press('Control+k');
    }
    await expect(paletteInput).toBeVisible();
    await paletteInput.fill('Move to Origin');
    await paletteInput.press('Enter');

    // The cloud's real world center returns to ~origin AND the render offset is
    // zero — proving the recenter was baked, not left as a display transform.
    await expect.poll(async () => {
      const e = await readEntry();
      if (!e) return null;
      // The fixture min-corner sits at ~(-0.3,-0.3); after centering the cloud on
      // the origin its min-corner world x is ~ -0.3, and net offset is 0.
      return { worldNearZero: Math.abs(e.world.x) < 1.0, netZero: Math.abs(e.net.x) < 1e-3 };
    }, { timeout: 60_000, intervals: [250, 500, 1000] }).toEqual({ worldNearZero: true, netZero: true });
  });

  // While the Translate panel is open, other tools must be locked so the user
  // can't run a compute op against a half-applied (unbaked) draft. The toolbar
  // buttons for those tools disable; the button carries data-disabled/aria.
  test('other tools are locked while the Translate panel is open', async () => {
    await importTiny();

    // Triangulate is enabled before opening Translate.
    const triBtn = session.page.getByTestId('tool-triangulate');
    await expect(triBtn).toBeEnabled();

    await openTranslateTool();

    // Now it's disabled (the guard marks every non-translate tool unavailable).
    await expect(triBtn).toBeDisabled();

    // Closing Translate (Cancel) re-enables it.
    await session.page.getByTestId('translate-cancel').click();
    await expect(session.page.getByTestId('translate-panel')).toBeHidden();
    await expect(triBtn).toBeEnabled();
  });

  // A typed rotation is a DRAFT: the viewport rotates live but geometry is not
  // baked until OK. Cancel must revert it (net offset back to baseline, world
  // position unchanged) exactly like a translation draft.
  // Run a Blender-style gesture (t / r) from the keyboard: key, axis lock, typed
  // value, then a viewport click to set it. Unlike tModalTranslate this does NOT
  // assume the Transform tool is open — opening it is part of what's tested.
  async function keyGesture(key: 't' | 'r', axis: 'x' | 'y' | 'z', value: string) {
    const { page } = session;
    const box = (await page.locator('canvas').first().boundingBox())!;
    await page.evaluate(() => {
      (document.activeElement as HTMLElement | null)?.blur();
      document.body.focus();
    });
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.keyboard.press(key);
    const hud = page.getByTestId('transform-hud');
    await expect(hud).toHaveAttribute('data-transform-op', key === 't' ? 'translate' : 'rotate');
    await page.keyboard.press(axis);
    await expect(hud).toHaveAttribute('data-transform-axis', axis);
    for (const ch of value) await page.keyboard.press(ch);
    await expect(hud).toContainText(value);
    await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
    await expect(hud).toHaveCount(0);
  }

  // The cloud t/r shortcuts work like the mesh ones: with the Transform tool
  // CLOSED, pressing the key starts the gesture — and opens the tool, because its
  // panel is the only place a cloud transform is applied. Asserted on the live
  // octree object, not just the panel fields.
  test('t with the Transform tool closed opens it and drives the cloud draft', async () => {
    const { page } = session;
    await importTiny();
    await expect(page.getByTestId('translate-panel')).toBeHidden();

    await keyGesture('t', 'x', '2');
    await expect(page.getByTestId('translate-panel')).toBeVisible();
    await expect(page.getByTestId('translate-input-x')).toHaveValue('2.000');
    await expect(page.getByTestId('translate-panel')).toHaveAttribute('data-dirty', 'true');
    await expect.poll(async () => (await readEntryWhenReady()).net.x).toBeCloseTo(2, 3);

    // Still a draft: Cancel puts the cloud back.
    await page.getByTestId('translate-cancel').click();
    await expect(page.getByTestId('translate-panel')).toBeHidden();
    await expect.poll(async () => (await readEntryWhenReady()).net.x).toBeCloseTo(0, 3);
  });

  // Regression: a checkbox in the panel's Objects picker KEEPS focus after the
  // click that toggles it, and the shortcut guard counted any focused <input>
  // as "typing" — so t / s / r did nothing right after changing the checked
  // objects (the only visible effect was the checkbox's keyboard focus ring).
  //
  // Deliberately NO blur / focus-body here, unlike keyGesture above: every
  // other gesture test moves focus to <body> first, which is exactly why none
  // of them caught this.
  test('t works right after toggling an object in the Transform panel picker', async () => {
    const { page } = session;
    await importTiny();
    await openTranslateTool();

    const row = page.locator('[data-testid="transform-target-row"][data-label="tiny"]');
    await expect(row).toHaveAttribute('data-checked', 'true');
    const checkbox = row.locator('input[type="checkbox"]');
    await checkbox.click();
    await expect(row).toHaveAttribute('data-checked', 'false');
    await checkbox.click();
    await expect(row).toHaveAttribute('data-checked', 'true');
    // The failure condition itself: focus is still on the checkbox.
    await expect(checkbox).toBeFocused();

    const box = (await page.locator('canvas').first().boundingBox())!;
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await expect(checkbox).toBeFocused();

    const hud = page.getByTestId('transform-hud');
    await page.keyboard.press('t');
    await expect(hud).toHaveAttribute('data-transform-op', 'translate');
    await page.keyboard.press('x');
    await expect(hud).toHaveAttribute('data-transform-axis', 'x');
    await page.keyboard.press('2');
    await expect(hud).toContainText('2');
    await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
    await expect(hud).toHaveCount(0);

    // The gesture drove the real draft, and the cloud is still the target.
    await expect(page.getByTestId('translate-input-x')).toHaveValue('2.000');
    await expect(row).toHaveAttribute('data-checked', 'true');
    await expect.poll(async () => (await readEntryWhenReady()).net.x).toBeCloseTo(2, 3);

    await page.getByTestId('translate-cancel').click();
    await expect(page.getByTestId('translate-panel')).toBeHidden();
  });

  test('r rotates a cloud about the scene origin, and Esc undoes only that gesture', async () => {
    const { page } = session;
    await importTiny();
    // An origin OFF the cloud's center, so a rotation about the wrong point
    // (e.g. the cloud's own center) lands the cloud somewhere else.
    await setSceneOrigin('1', '0', '0');
    const before = await readEntryWhenReady();

    await keyGesture('r', 'z', '90');
    await expect(page.getByTestId('translate-panel')).toBeVisible();
    await expect(page.getByTestId('rotation-input-z')).toHaveValue('90.0');

    // The rendered octree turned 90° about +Z: column-major, so m[0] = cos, m[1] = sin.
    const readMatrix = async () => (await readEntryWhenReady() as any).matrix as number[];
    await expect.poll(async () => (await readMatrix())[1]).toBeCloseTo(1, 4);
    expect((await readMatrix())[0]).toBeCloseTo(0, 4);
    // ...about (1,0,0), not the cloud's center: the octree's base point b (its
    // object position before the turn, WORLD = position + displayOffset) must
    // land at R·(b − c) + c with c = (1,0,0) and R = +90° about Z.
    const m = await readMatrix();
    const bx = before.world.x, by = before.world.y;
    const off = (before as any).displayOffset as { x: number; y: number };
    expect(m[12] + off.x).toBeCloseTo(-by + 1, 3);
    expect(m[13] + off.y).toBeCloseTo(bx - 1, 3);

    // A second gesture cancelled with Esc restores ITS starting value (90), not 0.
    const box = (await page.locator('canvas').first().boundingBox())!;
    await page.evaluate(() => { (document.activeElement as HTMLElement | null)?.blur(); document.body.focus(); });
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.keyboard.press('r');
    await page.keyboard.press('z');
    for (const ch of '45') await page.keyboard.press(ch);
    await expect(page.getByTestId('rotation-input-z')).toHaveValue('135.0');
    await page.keyboard.press('Escape');
    await expect(page.getByTestId('transform-hud')).toHaveCount(0);
    await expect(page.getByTestId('rotation-input-z')).toHaveValue('90.0');

    await page.getByTestId('translate-cancel').click();
    await expect(page.getByTestId('translate-panel')).toBeHidden();
  });

  // The t gesture must move the cloud WITH the cursor. It measures the drag
  // against a pivot line through the cloud, and that pivot used to be the RAW
  // bounding-box center — which on a real scan with a one-sided halo of far
  // strays (outlier-halo.xyz: ~960 m off the 6 m plot) is nowhere near the
  // points, and can be behind the camera, where the ray/line math flips sign:
  // the cloud slid opposite to the mouse, on one scan and not another.
  test('t + axis moves a cloud with far strays the same way as the cursor', async () => {
    const { app, page } = session;
    await importFiles(app, page, 'import-auto', HALO_FIXTURE);
    await completeImportWizard(page);
    const row = page.locator('[data-testid="scan-row"][data-scan-name="outlier-halo"]');
    await expect(row).toBeVisible({ timeout: 20_000 });
    await expect(row).toHaveAttribute('data-selected', 'true');
    await page.waitForFunction(
      () => (window as any).__getCameraState?.()?.framedContent === true,
      { timeout: 20_000 },
    );

    // Screen direction of +X AT THE CONTENT, and its pixels per meter.
    const C: [number, number, number] = [3, 3, 1.5];
    const c = await worldToScreen(C);
    const tip = await worldToScreen([C[0] + 1, C[1], C[2]]);
    const pxPerM = Math.hypot(tip.x - c.x, tip.y - c.y);
    expect(pxPerM, '+X is edge-on from the default view; the drag would prove nothing').toBeGreaterThan(10);
    const u = { x: (tip.x - c.x) / pxPerM, y: (tip.y - c.y) / pxPerM };

    await page.evaluate(() => { (document.activeElement as HTMLElement | null)?.blur(); document.body.focus(); });
    await page.mouse.move(c.x, c.y);
    await page.keyboard.press('t');
    await expect(page.getByTestId('transform-hud')).toHaveAttribute('data-transform-op', 'translate');
    await page.keyboard.press('x');
    await expect(page.getByTestId('transform-hud')).toHaveAttribute('data-transform-axis', 'x');
    const DRAG_PX = 60;
    await page.mouse.move(c.x + u.x * DRAG_PX, c.y + u.y * DRAG_PX, { steps: 6 });

    // Same direction as the cursor, and about as far as the cursor went at the
    // content's depth (a far pivot scales the move by its distance instead).
    const moved = parseFloat(await page.getByTestId('translate-input-x').inputValue());
    expect(moved).toBeGreaterThan(0);
    expect(moved).toBeCloseTo(DRAG_PX / pxPerM, 0);

    await page.keyboard.press('Escape');
    await expect(page.getByTestId('transform-hud')).toHaveCount(0);
    await page.getByTestId('translate-cancel').click();
  });

  test('Cancel discards a pending rotation (nothing baked)', async () => {
    await importTiny();
    const before = await readEntryWhenReady();

    await openTranslateTool();
    // Rotate 90° about Z. The fixture cylinder is centered at (x,y)=(0,0), so a
    // rotation about its own bbox center leaves the octree object's WORLD position
    // essentially unchanged — the guard here is the Cancel/no-bake contract, which
    // the rotation-bakes test complements with a real geometry assertion.
    await typeRotate('z', '90');
    await expect(session.page.getByTestId('translate-panel')).toHaveAttribute('data-dirty', 'true');

    await session.page.getByTestId('translate-cancel').click();
    await expect(session.page.getByTestId('translate-panel')).toBeHidden();
    const after = await readEntryWhenReady();
    // Nothing baked: net offset ~0 and world position within a hair of baseline.
    expect(Math.abs(after.net.x)).toBeLessThan(1e-3);
    expect(Math.abs(after.world.x - before.world.x)).toBeLessThan(1e-2);
    expect(Math.abs(after.world.y - before.world.y)).toBeLessThan(1e-2);
  });

  // The motivating correctness property for rotation: a rotated cloud fed to a
  // COMPUTE tool must be computed at its rotated pose (same silent-offset class
  // of bug the translate test guards). We rotate 90° about Z around a scene
  // origin OFF the cloud center, bake, triangulate, and assert on real exported
  // OBJ vertex coordinates — which a render-only rotation could never produce.
  test('a rotated cloud (about a scene origin) triangulates at its rotated pose', async () => {
    const { page } = session;

    const cloudRow = await importTiny();

    // Set a scene origin at (2, 0, 0) — well off the cylinder (centered at origin,
    // x,y ∈ [-0.3, 0.3]). A +90° Z-rotation about (2,0,0) maps a world point
    // (x, y) → (2 − y, x − 2): new X ∈ [1.7, 2.3] (centered ~2) and new Y ∈
    // [-2.3, -1.7] (centered ~−2). That off-origin fingerprint is what we assert.
    await setSceneOrigin('2', '0', '0');

    await openTranslateTool();
    await typeRotate('z', '90');
    await clickOK();
    // The GEOMETRY is written on OK; the octree is not rebuilt for a rotation
    // (that would cost a full PotreeConverter reindex), so the cloud keeps being
    // drawn through a stored pose and `net` stays non-zero. Waiting for net→0
    // here would wait for a rebuild that deliberately never happens.
    //
    // What this test is actually about is the geometry, and the export below is
    // the assertion that proves it: a render-only rotation would export the
    // ORIGINAL coordinates.
    await expect(page.getByTestId('translate-panel')).toBeHidden({ timeout: 60_000 });

    // Ball pivoting, for the reason given at the other triangulation in this
    // file: the subject is the rotation, not the mesher, so it must not inherit
    // Poisson's ~6% nondeterministic failure.
    await expect(cloudRow).toHaveAttribute('data-selected', 'true');
    await page.getByTestId('tool-triangulate').click();
    const triModal = page.getByTestId('triangulation-popup');
    await expect(triModal).toBeVisible();
    await triModal.getByTestId('triangulation-method').selectOption('ball_pivoting');
    await triModal.getByTestId('triangulation-run-button').click();

    const meshRow = page.getByTestId('mesh-row').first();
    await expect(meshRow).toBeVisible({ timeout: 60_000 });

    await meshRow.click();
    await expect(meshRow).toHaveAttribute('data-selected', 'true');
    const obj = await exportMeshObj('rotated');
    const verts = obj.split('\n')
      .filter((l) => l.startsWith('v '))
      .map((l) => l.slice(2).trim().split(/\s+/).map(Number))
      .filter((c) => c.length >= 2 && c.every((n) => Number.isFinite(n)));
    expect(verts.length).toBeGreaterThan(0);
    const xs = verts.map((c) => c[0]);
    const ys = verts.map((c) => c[1]);
    const minX = Math.min(...xs), maxX = Math.max(...xs);
    const minY = Math.min(...ys), maxY = Math.max(...ys);

    // After the +90°-about-(2,0,0) rotation the mesh's X sits around 2 and its Y
    // around −2 (analytic centers; Poisson's surface extraction overshoots, so we
    // assert the band CENTERS rather than tight min/max) — decisively NOT the
    // original span (x,y ∈ [-0.3, 0.3], both centered ~0). Together these prove a
    // real rotation about the off-center origin was baked into geometry (a
    // render-only rotation would export the ORIGINAL coordinates).
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;
    expect(cx).toBeGreaterThan(1.5);
    expect(cx).toBeLessThan(2.5);
    expect(cy).toBeGreaterThan(-2.5);
    expect(cy).toBeLessThan(-1.5);
  });

  // The scene origin is viewport-level (rotation pivot + orbit center), NOT tied
  // to a selected scan — so its tool must be available on an EMPTY scene, and you
  // can set it by typing coordinates with nothing loaded. Guards against the tool
  // being (re)gated on a cloud selection.
  test('Set Scene Origin is available with no scan and accepts typed coordinates', async () => {
    const { page } = session;
    // beforeEach reset to a fresh (empty) scene; do NOT import anything.
    const btn = page.getByTestId('tool-set-scene-origin');
    await expect(btn).toBeEnabled();

    await btn.click();
    await expect(page.getByTestId('scene-origin-panel')).toBeVisible();
    // Type an origin with no geometry present.
    for (const [axis, v] of [['x', '3'], ['y', '-2'], ['z', '1']] as const) {
      const input = page.getByTestId(`scene-origin-input-${axis}`);
      await input.fill(v);
      await input.press('Enter');
    }
    await expect(page.getByTestId('scene-origin-panel')).toHaveAttribute('data-has-origin', 'true');
    expect(parseFloat(await page.getByTestId('scene-origin-input-x').inputValue())).toBeCloseTo(3, 3);
    expect(parseFloat(await page.getByTestId('scene-origin-input-y').inputValue())).toBeCloseTo(-2, 3);
    // Clean up so the shared-app next test starts without a lingering origin/panel.
    await page.getByTestId('scene-origin-clear').click();
    await page.getByTestId('scene-origin-close').click();
    await expect(page.getByTestId('scene-origin-panel')).toBeHidden();
  });

  // Click-to-place: opening the panel arms pick mode, and clicking the viewport
  // sets the origin and populates the panel's X/Y/Z fields (surface-snap or
  // ground-plane).
  test('Set Scene Origin — click-to-place sets the origin from a viewport click', async () => {
    const { page } = session;
    await importTiny();

    // Opening the panel ARMS click-to-place on its own — no second click on the
    // Pick button needed. Arming is not placing, so there is still no override.
    const panel = await openSceneOriginPanel();
    await expect(panel).toHaveAttribute('data-has-origin', 'false');

    // The Pick button is still a real toggle: off and back on again.
    await page.getByTestId('scene-origin-pick').click();
    await expect(panel).toHaveAttribute('data-place-mode', 'false');
    await page.getByTestId('scene-origin-pick').click();
    await expect(panel).toHaveAttribute('data-place-mode', 'true');
    await expect(panel).toHaveAttribute('data-has-origin', 'false');

    // Snapshot the camera BEFORE picking: placing an origin must NOT move the
    // view (it's the rotation pivot only, not an orbit re-target).
    const camState = () => page.evaluate(() => (window as any).__getCameraState?.());
    const camBefore = await camState();

    // Click OFF-center (so a would-be orbit re-target would be clearly visible)
    // — the cylinder still fills enough of the view to hit it.
    const canvas = page.locator('canvas').first();
    const box = await canvas.boundingBox();
    if (!box) throw new Error('canvas has no bounding box');
    await page.mouse.click(box.x + box.width * 0.42, box.y + box.height * 0.45);

    // The pick set an origin (marker + fields populated) and disarmed place mode.
    await expect(page.getByTestId('scene-origin-panel')).toHaveAttribute('data-has-origin', 'true');
    await expect(page.getByTestId('scene-origin-panel')).toHaveAttribute('data-place-mode', 'false');
    // The X field now holds a finite number (the picked world X). The cylinder is
    // near the origin, so it should be within a small window of 0.
    const xVal = await page.getByTestId('scene-origin-input-x').inputValue();
    expect(Number.isFinite(parseFloat(xVal))).toBe(true);
    expect(Math.abs(parseFloat(xVal))).toBeLessThan(2);

    // The camera did NOT move: both its position and orbit target are unchanged.
    const camAfter = await camState();
    const dist = (a: number[], b: number[]) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
    expect(dist(camBefore.position, camAfter.position)).toBeLessThan(1e-3);
    expect(dist(camBefore.target, camAfter.target)).toBeLessThan(1e-3);
  });

  // Regression: on a cloud whose ground is far above z = 0 (a georeferenced
  // scan, here +60 m) with NOTHING selected, click-to-place always produced
  // Z = 0. The picker only surface-snapped to the SELECTED cloud and its
  // ground-plane fallback was a hardcoded 0 when there was no selection. Both
  // paths are checked: a click on the cloud (surface snap) and a click on
  // empty viewport (ground plane), and each must land at the cloud's height.
  test('Set Scene Origin — click-to-place uses the cloud height with nothing selected', async () => {
    const { app, page } = session;
    await importFiles(app, page, 'import-auto',
      join(repoRoot, 'tests', 'e2e', 'fixtures', 'tiny-elevated.xyz'));
    await completeImportWizard(page);
    const cloudRow = page.locator('[data-testid="scan-row"][data-scan-name="tiny-elevated"]');
    await expect(cloudRow).toBeVisible({ timeout: 20_000 });
    await expect(cloudRow).toHaveAttribute('data-octree', 'true');
    await page.waitForFunction(() => {
      const reg = (window as any).__octreePositions;
      return reg && Object.keys(reg).length === 1;
    }, { timeout: 20_000 });
    // Deselect: a plain click on the sole selection toggles it off.
    await cloudRow.click();
    await expect(cloudRow).toHaveAttribute('data-selected', 'false');

    // Surface snap: click the middle of the cylinder. Any point on it has
    // z in [60, 61.5].
    const panel = await openSceneOriginPanel();
    const onCloud = await worldToScreen([0, 0, 60.75]);
    await page.mouse.click(onCloud.x, onCloud.y);
    await expect(panel).toHaveAttribute('data-has-origin', 'true');
    let [, , z] = await readOriginFields();
    expect(z).toBeGreaterThan(59.9);
    expect(z).toBeLessThan(61.6);

    // Ground-plane fallback: a click on empty space lands on the cloud's
    // floor (z = 60), not on z = 0.
    await page.getByTestId('scene-origin-pick').click();
    await expect(panel).toHaveAttribute('data-place-mode', 'true');
    const empty = await emptyViewportPoint();
    await page.mouse.click(empty.x, empty.y);
    await expect(panel).toHaveAttribute('data-place-mode', 'false');
    [, , z] = await readOriginFields();
    expect(z).toBeCloseTo(60, 1);
  });

  // Regression: with the picker armed, a click on a MESH selected the mesh
  // (its own click handler swallowed the event) and never placed the origin.
  // The origin must land on the clicked face and the selection must not change.
  test('Set Scene Origin — click-to-place snaps to a mesh surface without selecting it', async () => {
    const { app, page } = session;
    // Unit cube spanning [0, 1]^3.
    await importFiles(app, page, 'import-mesh',
      join(repoRoot, 'tests', 'e2e', 'fixtures', 'cube-mesh.ply'));
    await expect(page.getByTestId('mesh-row')).toHaveCount(1, { timeout: 30_000 });
    const selectedMeshes = page.locator('[data-testid="mesh-row"][data-selected="true"]');
    // Start from a deselected mesh so a stray selection would be visible.
    if (await selectedMeshes.count() > 0) {
      const empty = await emptyViewportPoint();
      await page.mouse.click(empty.x, empty.y);
    }
    await expect(selectedMeshes).toHaveCount(0);

    const panel = await openSceneOriginPanel();
    // Center of the top face; the default view looks down on the cube, so
    // that face is the nearest surface under the cursor. The ground-plane
    // fallback would report z = 0 instead.
    const onTop = await worldToScreen([0.5, 0.5, 1]);
    await page.mouse.click(onTop.x, onTop.y);
    await expect(panel).toHaveAttribute('data-has-origin', 'true');
    await expect(panel).toHaveAttribute('data-place-mode', 'false');
    const [x, y, z] = await readOriginFields();
    expect(x).toBeCloseTo(0.5, 1);
    expect(y).toBeCloseTo(0.5, 1);
    expect(z).toBeCloseTo(1, 2);
    await expect(selectedMeshes).toHaveCount(0);
  });

  // Open the Scene Origin panel. Opening AUTO-ARMS click-to-place (placing the
  // pivot by clicking is the common reason to open it), which mounts a
  // full-viewport picker plane that swallows every canvas click and makes the
  // marker itself non-interactive. Tests about the marker/gizmo therefore pass
  // `armed: false` to toggle it back off first — otherwise their very first
  // viewport click would be eaten by the picker.
  async function openSceneOriginPanel({ armed = true }: { armed?: boolean } = {}) {
    const { page } = session;
    await page.getByTestId('tool-set-scene-origin').click();
    const panel = page.getByTestId('scene-origin-panel');
    await expect(panel).toBeVisible();
    await expect(panel).toHaveAttribute('data-place-mode', 'true');
    if (!armed) {
      await page.getByTestId('scene-origin-pick').click();
      await expect(panel).toHaveAttribute('data-place-mode', 'false');
    }
    return panel;
  }

  // The "Origin marker" checkbox now lives with Grid/Axes in the Display panel
  // (it's a viewport display setting, not an origin setting), which starts
  // collapsed — so open it once and hand back the checkbox.
  async function originMarkerCheckbox() {
    const { page } = session;
    const box = page.getByTestId('display-origin-marker');
    if (!(await box.isVisible())) {
      await page.getByRole('button', { name: 'Display' }).click();
      await expect(box).toBeVisible();
    }
    return box;
  }

  // Read the three origin inputs as numbers. Requires the panel to be open.
  async function readOriginFields(): Promise<[number, number, number]> {
    const { page } = session;
    const v = await Promise.all((['x', 'y', 'z'] as const).map(async (axis) =>
      parseFloat(await page.getByTestId(`scene-origin-input-${axis}`).inputValue())));
    return [v[0], v[1], v[2]];
  }

  // Project a WORLD point to viewport pixels through the live camera (the same
  // hook the gizmo-drag tests use), so a click lands exactly where the renderer
  // drew something.
  async function worldToScreen(world: [number, number, number]) {
    const p = await session.page.evaluate(
      (w) => (window as any).__worldToScreen(w),
      world,
    ) as { x: number; y: number; visible: boolean };
    if (!p.visible) throw new Error(`world point ${world} is not on screen`);
    return p;
  }

  // A viewport point that is (a) actually the canvas — the corners are covered by
  // the floating toolbars/panels, whose clicks never reach three.js at all — and
  // (b) far from the scene center, so nothing is drawn there. Used to test
  // click-on-empty-space behavior.
  async function emptyViewportPoint() {
    const { page } = session;
    const box = (await page.locator('canvas').first().boundingBox())!;
    const candidates: [number, number][] = [
      [0.15, 0.75], [0.15, 0.5], [0.3, 0.85], [0.5, 0.9], [0.7, 0.85],
    ];
    for (const [fx, fy] of candidates) {
      const x = box.x + box.width * fx;
      const y = box.y + box.height * fy;
      const onCanvas = await page.evaluate(
        ([px, py]) => document.elementFromPoint(px, py)?.tagName === 'CANVAS',
        [x, y],
      );
      if (onCanvas) return { x, y };
    }
    throw new Error('no uncovered canvas point found');
  }

  // The origin marker is drawn as a ring ~12 px in radius, and its PICK target is
  // the ring band only (the middle is deliberately click-through so the marker
  // can't steal center clicks from cloud/mesh selection). So click 12 px off the
  // center, not on it.
  const RING_PX = 12;

  // Click the marker the way a HAND does: move onto it, let the pointer settle,
  // then press and release without traveling.
  //
  // `page.mouse.click()` teleports the pointer from wherever it last was (here,
  // a panel button hundreds of px away) and fires down/up with no intervening
  // move. r3f then reports that jump as the event's `delta`, and the marker's
  // own handler drops any click with `delta > 4` — the guard that stops the tail
  // of a camera orbit from selecting whatever it lands on. So a teleported click
  // is discarded even though the raycast hit the marker (the cursor does turn to
  // 'pointer'), and the test fails while the feature works.
  //
  // Whether the teleport is coalesced into a move first is timing-dependent,
  // which is why this passed on macOS and failed on CI's headless Linux for
  // MONTHS of green runs before it started failing — nothing about the marker
  // changed. Real users always generate the moves; only a synthetic click skips
  // them.
  async function clickMarkerAt(x: number, y: number) {
    const { page } = session;
    await page.mouse.move(x, y);
    // A second move at rest zeroes the accumulated travel r3f reports as delta.
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.up();
  }

  // The origin now always exists — with no user placement it sits at the scene
  // center, and its marker is up from the moment content loads. Guards against a
  // regression to "invisible until you set one", and against the default drifting
  // off the scene.
  test('Scene Origin defaults to the ground-anchored scene center with no user placement', async () => {
    const { page } = session;
    await importTiny();

    await page.getByTestId('tool-set-scene-origin').click();
    const panel = page.getByTestId('scene-origin-panel');
    await expect(panel).toBeVisible();
    // No override yet, but the fields are populated and the marker is drawn.
    await expect(panel).toHaveAttribute('data-has-origin', 'false');
    await expect(page.locator('[data-scene-bounds-size]'))
      .toHaveAttribute('data-origin-marker-visible', 'true');

    const origin = await readOriginFields();
    const viewerEl = page.locator('[data-scene-bounds-size]');
    const sceneCenter = (await viewerEl.getAttribute('data-scene-center'))!
      .split(',').map(parseFloat);
    const sceneMinZ = parseFloat((await viewerEl.getAttribute('data-scene-min-z'))!);
    // Laterally the scene center...
    // (the data attributes are rounded to 1 dp, hence the loose tolerance)
    expect(Math.abs(origin[0] - sceneCenter[0])).toBeLessThan(0.15);
    expect(Math.abs(origin[1] - sceneCenter[1])).toBeLessThan(0.15);
    // ...but vertically the FLOOR, not the mid-height: these scenes stand on the
    // ground, and this point is both the orbit pivot and the camera's default
    // look-at, so a mid-height default would put both in empty air.
    expect(Math.abs(origin[2] - sceneMinZ)).toBeLessThan(0.15);
    // Guard against the two coinciding and making the assertion vacuous — the
    // fixture must have real vertical extent for this to mean anything.
    expect(Math.abs(sceneCenter[2] - sceneMinZ)).toBeGreaterThan(0.2);

    // Reset is a no-op offer while the default is in force.
    await expect(page.getByTestId('scene-origin-clear')).toBeDisabled();

    // Typing an override flips data-has-origin and enables Reset; resetting puts
    // the origin back on the scene center.
    const xInput = page.getByTestId('scene-origin-input-x');
    await xInput.fill(String(origin[0] + 4));
    await xInput.press('Enter');
    await expect(panel).toHaveAttribute('data-has-origin', 'true');
    await page.getByTestId('scene-origin-clear').click();
    await expect(panel).toHaveAttribute('data-has-origin', 'false');
    expect(Math.abs((await readOriginFields())[0] - origin[0])).toBeLessThan(1e-3);

    await page.getByTestId('scene-origin-close').click();
  });

  // On an empty scene App draws its "Drag scan files here" hint across the middle
  // of the viewport, where the default origin projects. The marker must stay down
  // until something is loaded, then appear on its own.
  test('Scene Origin marker stays down while the empty-viewer hint is showing', async () => {
    const { page } = session;
    // beforeEach reset to a fresh (empty) scene; do NOT import yet.
    await expect(page.getByTestId('empty-viewer-hint')).toBeVisible();

    // Disarm click-to-place: this test's viewport clicks are about marker
    // selection, and an armed picker would swallow them.
    await openSceneOriginPanel({ armed: false });
    const viewer = page.locator('[data-scene-bounds-size]');
    // The origin still exists and is editable — only its marker is suppressed.
    await expect(viewer).toHaveAttribute('data-origin-marker-visible', 'false');
    // Empty scene: bounds fall back to a ±5 box at the world origin, so the
    // ground-anchored default origin is laterally (0,0) and vertically that
    // box's floor.
    expect(await readOriginFields()).toEqual([0, 0, -5]);
    // (__worldToScreen isn't installed on an empty scene, but the default camera
    // looks straight down its own -Z at the world origin, so the suppressed
    // marker would be drawn dead center.) Clicking there selects nothing.
    const box = (await page.locator('canvas').first().boundingBox())!;
    await page.mouse.click(box.x + box.width / 2 + RING_PX, box.y + box.height / 2);
    await expect(viewer).toHaveAttribute('data-origin-selected', 'false');

    // Loading content brings the marker up with no further interaction, and it
    // is a live click target from that moment. (Close the panel first — opening
    // the import tool would close it anyway, and the reopen re-reads the state.)
    await page.getByTestId('scene-origin-close').click();
    await importTiny();
    await expect(page.getByTestId('empty-viewer-hint')).toBeHidden();
    await openSceneOriginPanel({ armed: false });
    await expect(viewer).toHaveAttribute('data-origin-marker-visible', 'true');
    const loaded = await worldToScreen(await readOriginFields());
    await clickMarkerAt(loaded.x + RING_PX, loaded.y);
    await expect(viewer).toHaveAttribute('data-origin-selected', 'true');

    await page.getByTestId('scene-origin-close').click();
  });

  // The view turns about the scene origin, NOT about the pan-following
  // OrbitControls target. Stock OrbitControls translates its target on every pan,
  // which silently moved the rotation center away from the point the marker
  // claims is the pivot. The invariant here: after panning the view well off the
  // origin, an orbit keeps the camera's distance to the ORIGIN fixed (a rotation
  // about a point preserves distance to it) — under target-centered rotation that
  // distance changes.
  test('Scene Origin is the camera pivot: panning does not move the rotation center', async () => {
    const { page } = session;
    await importTiny();

    const camState = () => page.evaluate(() => (window as any).__getCameraState?.()) as Promise<{
      position: number[]; target: number[]; displayOffset: number[];
    }>;
    await page.getByTestId('tool-set-scene-origin').click();
    await expect(page.getByTestId('scene-origin-panel')).toBeVisible();
    const origin = await readOriginFields();
    await page.getByTestId('scene-origin-close').click();

    const box = (await page.locator('canvas').first().boundingBox())!;
    const cx = box.x + box.width / 2;
    const cy = box.y + box.height / 2;
    // Pivot in DISPLAY space — the frame the camera lives in.
    const pivotDisplay = async () => {
      const s = await camState();
      return [
        origin[0] - s.displayOffset[0],
        origin[1] - s.displayOffset[1],
        origin[2] - s.displayOffset[2],
      ];
    };
    const dist = (a: number[], b: number[]) =>
      Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);

    // Pan hard with the right button (OrbitControls' pan), which drags the orbit
    // target off the origin.
    const beforePan = await camState();
    await page.mouse.move(cx, cy);
    await page.mouse.down({ button: 'right' });
    await page.mouse.move(cx + 160, cy + 90, { steps: 8 });
    await page.mouse.up({ button: 'right' });
    const afterPan = await camState();
    const P = await pivotDisplay();
    // The pan really moved the target (otherwise the test proves nothing)...
    expect(dist(afterPan.target, beforePan.target)).toBeGreaterThan(0.1);
    // ...and it is now well away from the pivot.
    expect(dist(afterPan.target, P)).toBeGreaterThan(0.1);
    // Panning must not drag the origin itself along.
    await page.getByTestId('tool-set-scene-origin').click();
    expect(await readOriginFields()).toEqual(origin);
    await page.getByTestId('scene-origin-close').click();

    // Now orbit with the left button.
    const radiusBefore = dist(afterPan.position, P);
    await page.mouse.move(cx, cy);
    await page.mouse.down();
    await page.mouse.move(cx + 120, cy + 40, { steps: 10 });
    await page.mouse.up();
    const afterOrbit = await camState();

    // The camera moved (an orbit happened)...
    expect(dist(afterOrbit.position, afterPan.position)).toBeGreaterThan(0.05);
    // ...on a sphere centered on the ORIGIN, not on the panned target.
    const radiusAfter = dist(afterOrbit.position, P);
    expect(Math.abs(radiusAfter - radiusBefore)).toBeLessThan(radiusBefore * 0.02);
    // The view stayed rigid: camera→target distance is preserved too, so the
    // orbit is a rotation of the whole view rather than a re-target.
    expect(Math.abs(
      dist(afterOrbit.position, afterOrbit.target) - dist(afterPan.position, afterPan.target),
    )).toBeLessThan(1e-2);
  });

  // The marker can be hidden without disturbing the pivot — and once hidden it
  // is no longer a click target (no invisible hit zone left behind).
  test('Scene Origin marker can be hidden, which also disarms its click target', async () => {
    const { page } = session;
    await importTiny();

    // Disarm click-to-place — this test clicks the marker, not the picker.
    await openSceneOriginPanel({ armed: false });
    const origin = await readOriginFields();
    const viewer = page.locator('[data-scene-bounds-size]');

    // Visible: clicking the ring selects the origin (raises its gizmo).
    const p = await worldToScreen(origin);
    await clickMarkerAt(p.x + RING_PX, p.y);
    await expect(viewer).toHaveAttribute('data-origin-selected', 'true');

    // Hiding the marker drops the selection AND the hit target...
    const markerBox = await originMarkerCheckbox();
    await markerBox.uncheck();
    await expect(viewer).toHaveAttribute('data-origin-marker-visible', 'false');
    await expect(viewer).toHaveAttribute('data-origin-selected', 'false');
    await clickMarkerAt(p.x + RING_PX, p.y);
    await expect(viewer).toHaveAttribute('data-origin-selected', 'false');

    // ...while the origin itself is untouched.
    expect(await readOriginFields()).toEqual(origin);

    await markerBox.check();
    await expect(viewer).toHaveAttribute('data-origin-marker-visible', 'true');
    await page.getByTestId('scene-origin-close').click();
  });

  // Clicking the marker raises a translation gizmo; dragging an arrow MOVES the
  // origin along that axis (and only that axis); clicking empty space puts the
  // gizmo away. This is the drag-the-pivot path — the numeric fields are the
  // fallback, not the primary interaction.
  test('Scene Origin marker: click selects it, dragging its gizmo moves the origin', async () => {
    const { page } = session;
    await importTiny();

    // Disarm click-to-place — this test drags the marker's gizmo, and an armed
    // picker would eat the selecting click.
    await openSceneOriginPanel({ armed: false });
    const before = await readOriginFields();
    const viewer = page.locator('[data-scene-bounds-size]');

    // Select the marker by clicking its ring band.
    const center = await worldToScreen(before);
    await clickMarkerAt(center.x + RING_PX, center.y);
    await expect(viewer).toHaveAttribute('data-origin-selected', 'true');

    // Pick whichever axis projects longest on screen — the camera's default
    // three-quarter view leaves one axis nearly edge-on, and dragging an arrow
    // that's a few pixels long is not a meaningful test.
    const dirs = await Promise.all([0, 1, 2].map(async (i) => {
      const tip: [number, number, number] = [before[0], before[1], before[2]];
      tip[i] += 1;
      const q = await worldToScreen(tip);
      return { dx: q.x - center.x, dy: q.y - center.y };
    }));
    let best = 0;
    dirs.forEach((d, i) => {
      if (Math.hypot(d.dx, d.dy) > Math.hypot(dirs[best].dx, dirs[best].dy)) best = i;
    });
    const len = Math.hypot(dirs[best].dx, dirs[best].dy);
    const unit = { x: dirs[best].dx / len, y: dirs[best].dy / len };

    // Grab the ARROWHEAD (the widest part of the arrow, ~0.925 of the 90 px
    // gizmo) and drag 60 px further along the same screen direction.
    const grab = { x: center.x + unit.x * 83, y: center.y + unit.y * 83 };
    await page.mouse.move(grab.x, grab.y);
    await page.mouse.down();
    // Several moves: the drag handler treats the first as the baseline sample.
    await page.mouse.move(grab.x + unit.x * 20, grab.y + unit.y * 20, { steps: 4 });
    await page.mouse.move(grab.x + unit.x * 60, grab.y + unit.y * 60, { steps: 6 });
    await page.mouse.up();

    // The dragged axis moved in the drag direction; the other two did not.
    const after = await readOriginFields();
    expect(after[best]).toBeGreaterThan(before[best] + 0.05);
    for (let i = 0; i < 3; i++) {
      if (i !== best) expect(Math.abs(after[i] - before[i])).toBeLessThan(1e-3);
    }
    // A drag counts as a user placement, so Reset is now live.
    await expect(page.getByTestId('scene-origin-panel')).toHaveAttribute('data-has-origin', 'true');
    // The drag must NOT have deselected (its mouse-up lands on empty space).
    await expect(viewer).toHaveAttribute('data-origin-selected', 'true');

    // Clicking empty space, well clear of the cloud and the gizmo, deselects.
    const empty = await emptyViewportPoint();
    await page.mouse.click(empty.x, empty.y);
    await expect(viewer).toHaveAttribute('data-origin-selected', 'false');
    // Deselecting leaves the origin where the drag put it.
    expect(await readOriginFields()).toEqual(after);

    await page.getByTestId('scene-origin-clear').click();
    await page.getByTestId('scene-origin-close').click();
  });

  // Import the Helios scan XML (params + attached tiny.xyz data), returning its
  // row. The scan carries a defined scanner origin (0.5, -1.0, 0.25).
  async function importScanWithOrigin() {
    const { app, page } = session;
    await stubOpenDialog(app, SCAN_XML);
    await page.getByTestId('tool-add-scan').click();
    const popup = page.getByTestId('scan-parameters-popup');
    await expect(popup).toBeVisible();
    await page.getByTestId('scan-import-xml').click();
    await expect(popup).not.toBeVisible({ timeout: 15_000 });
    await completeImportWizard(page);

    // Find the origin-bearing row (the only one with a non-empty data-scan-origin
    // — works whether or not a plain target cloud was imported first), then
    // re-bind by its STABLE data-scan-id: the origin/cacheId attributes change
    // when a translate bakes, so a selector keyed on origin would go stale.
    const originRow = page.locator('[data-testid="scan-row"][data-scan-origin="0.500,-1.000,0.250"]');
    await expect(originRow).toBeVisible({ timeout: 20_000 });
    const scanId = await originRow.getAttribute('data-scan-id');
    const row = page.locator(`[data-testid="scan-row"][data-scan-id="${scanId}"]`);
    await expect(row).toHaveAttribute('data-has-params', 'true');
    // A freshly imported scan is auto-selected.
    await expect(row).toHaveAttribute('data-selected', 'true');
    // Wait for this row's octree to be registered (its cacheId keys the entry).
    await expect.poll(async () => {
      const cacheId = await row.getAttribute('data-octree-cache-id');
      if (!cacheId) return false;
      return page.evaluate((id) => {
        const reg = (window as any).__octreePositions;
        return !!(reg && reg[id]);
      }, cacheId);
    }, { timeout: 20_000, intervals: [100, 250, 500] }).toBe(true);
    return row;
  }

  // A ROTATION of a georeferenced scan. The points are stored with a large shift
  // subtracted while the origin stays in world coordinates, so a stored-frame
  // matrix applied to the origin lands (I − L)·shift away: thousands of km here,
  // and LAD then reads wrong beam directions without a word. A translation has
  // L = I and can never show it, which is why the test above never did. 90°
  // because it maps the box onto a box, so its center is exact from the bounds.
  test('a baked rotation keeps a georeferenced scanner in place relative to the cloud', async () => {
    const { app, page } = session;
    const SHIFT = [512_345, 4_271_234, 87];
    const ORIGIN = [0.5, -1.0, 0.25].map((v, i) => v + SHIFT[i]);
    const dir = mkdtempSync(join(tmpdir(), 'rotate-georef-'));
    try {
      const rows = readFileSync(FIXTURE, 'utf8').split('\n').filter(l => l.trim() && !l.startsWith('#'))
        .map(l => l.trim().split(/\s+/).slice(0, 3).map((v, i) => Number(v) + SHIFT[i]));
      writeFileSync(join(dir, 'tiny_utm.xyz'), rows.map(r => r.map(v => v.toFixed(6)).join(' ')).join('\n') + '\n');
      const xml = join(dir, 'tiny_utm.xml');
      writeFileSync(xml, `<?xml version="1.0"?>
<scan>
  <filename> tiny_utm.xyz </filename>
  <origin> ${ORIGIN.join(' ')} </origin>
  <size> 30 60 </size>
  <thetaMin> 0 </thetaMin>
  <thetaMax> 1.570796 </thetaMax>
</scan>
`);
      await stubOpenDialog(app, xml);
      await page.getByTestId('tool-add-scan').click();
      const popup = page.getByTestId('scan-parameters-popup');
      await expect(popup).toBeVisible();
      await page.getByTestId('scan-import-xml').click();
      await expect(popup).not.toBeVisible({ timeout: 15_000 });
      await completeImportWizard(page);

      const row = page.locator('[data-testid="scan-row"][data-has-params="true"]').first();
      await expect(row).toHaveAttribute('data-scan-origin', ORIGIN.map(v => v.toFixed(3)).join(','), { timeout: 20_000 });

      const center = (raw: string | null) => {
        const n = raw!.split(',').map(Number);
        return [0, 1, 2].map(i => (n[i] + n[i + 3]) / 2);
      };
      const worldCenter = [0, 1, 2].map(i => {
        const vals = rows.map(r => r[i]);
        return (Math.min(...vals) + Math.max(...vals)) / 2;
      });
      const storedBefore = center(await row.getAttribute('data-scan-bounds'));
      const shift = worldCenter.map((v, i) => v - storedBefore[i]);
      // Otherwise this test proves nothing: with no shift the two matrices agree.
      expect(Math.hypot(...shift)).toBeGreaterThan(1e6);
      const before = ORIGIN.map((v, i) => v - worldCenter[i]);

      await openTranslateTool();
      await typeRotate('z', '90');
      await clickOK();

      await expect.poll(async () => {
        const origin = (await row.getAttribute('data-scan-origin'))!.split(',').map(Number);
        const c = center(await row.getAttribute('data-scan-bounds'));
        // The scanner-to-cloud vector, in world coordinates, rotated 90° about z.
        const after = origin.map((v, i) => v - (c[i] + shift[i]));
        return Math.hypot(after[0] + before[1], after[1] - before[0], after[2] - before[2]);
      }, { timeout: 60_000, message: 'the scanner must keep its place relative to the rotated cloud' }).toBeLessThan(0.01);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  // The scanner ORIGIN must travel WITH the cloud when a translate is baked —
  // otherwise the recorded scanner position no longer matches the points and
  // every origin-dependent op (LAD, triangulation crop, the panel readout) is
  // wrong. Translate +5 in X and assert the origin moves 0.5 → 5.5.
  test('a baked translate moves the scan origin with the cloud', async () => {
    const row = await importScanWithOrigin();

    // Capture the octree's pre-bake cacheId so we can prove the geometry bake
    // actually ran (a fresh cacheId) — not just that the origin metadata changed.
    const cacheBefore = await row.getAttribute('data-octree-cache-id');
    const boundsBefore = (await row.getAttribute('data-scan-bounds'))!.split(',').map(Number);

    await openTranslateTool();
    await typeTranslate('x', '5');
    await clickOK();

    // The origin must shift by +5 in X: 0.5 → 5.5, Y/Z unchanged.
    await expect(row).toHaveAttribute('data-scan-origin', '5.500,-1.000,0.250', { timeout: 60_000 });

    // Sanity: the geometry really moved, so the origin moved WITH it rather than
    // drifting on its own.
    //
    // Asserted on the BOUNDS, not on a changed cacheId. A translate no longer
    // re-tiles the octree (that is O(file); the existing octree is posed
    // instead), so the cacheId legitimately stays put — using it as the proxy
    // for "the geometry moved" would now pin the mechanism, not the result.
    await expect(async () => {
      const raw = await row.getAttribute('data-scan-bounds');
      expect(raw).toBeTruthy();
      const n = raw!.split(',').map(Number);
      expect(Math.round((n[0] - boundsBefore[0]) * 1000) / 1000).toBe(5);
      expect(Math.round((n[3] - boundsBefore[3]) * 1000) / 1000).toBe(5);
    }).toPass({ timeout: 60_000 });
  });

  // Cloud-to-cloud ICP moves the whole source cloud by a rigid transform, so the
  // scanner origin must ride the SAME transform (not just a translation — ICP can
  // rotate). Setup: import the origin-bearing scan (source) AND a plain copy
  // (target) at the SAME place, then translate+bake the SOURCE +5 in X so it is
  // genuinely misaligned (origin now at 5.5). ICP should pull it back onto the
  // target (~ -5), returning the origin to ~0.5. Asserting the origin tracked the
  // recovered transform is what proves the ICP origin fix.
  test('cloud-to-cloud ICP moves the scan origin with the source cloud', async () => {
    const { app, page } = session;

    // Target: a plain copy of tiny.xyz (no origin needed), imported first.
    await importFiles(app, page, 'import-auto', FIXTURE);
    await completeImportWizard(page);
    // Source: the origin-bearing scan XML (origin 0.5,-1.0,0.25 + tiny.xyz data).
    const sourceRow = await importScanWithOrigin();

    // Misalign the SOURCE: translate +5 in X and bake. Origin → 5.5.
    await openTranslateTool();
    await typeTranslate('x', '5');
    await clickOK();
    await expect(sourceRow).toHaveAttribute('data-scan-origin', '5.500,-1.000,0.250', { timeout: 60_000 });

    // Deselect so the multi-input Align dialog opens cleanly, then run ICP.
    await page.evaluate(() => (window as any).__runToolCommand?.('deselect-all'));
    await page.evaluate(() => (window as any).__runToolCommand?.('cloud-align'));
    const dialog = page.getByTestId('align-dialog');
    await expect(dialog).toBeVisible();

    // target = the plain copy (row 0), source = the origin-bearing scan (row 1).
    await dialog.getByTestId('align-target-picker').getByTestId('picker-row').nth(0).click();
    await dialog.getByTestId('align-source-picker').getByTestId('picker-row').nth(1).click();
    await dialog.getByTestId('align-run').click();
    await expect(dialog).toBeHidden();

    // Alignment completes. ICP starts from where the clouds are, and 5 m puts this
    // small cloud clear of its copy, so it falls back to matching the centers and
    // says so: right here, usually wrong for scans from two tripod positions.
    const toast = page.locator('[data-testid="toast-warning"]').last();
    await expect(toast.getByTestId('toast-title')).toContainText(/Cloud Alignment/i, { timeout: 60_000 });
    await expect(toast).toContainText('did not overlap where they were');

    // The origin rode the recovered transform back toward its original
    // (0.5, -1.0, 0.25). ICP on identical (offset) geometry recovers ~exactly
    // -5, so assert with a tolerance. The KEY assertion vs. the bug: the origin
    // is NOT still stranded at 5.5 — it followed the cloud.
    await expect.poll(async () => {
      const attr = await sourceRow.getAttribute('data-scan-origin');
      if (!attr) return null;
      const [x, y, z] = attr.split(',').map(Number);
      // "close to original AND far from the stranded 5.5" as a single boolean.
      return Math.abs(x - 0.5) < 0.5 && Math.abs(y + 1.0) < 0.5 && Math.abs(z - 0.25) < 0.5;
    }, { timeout: 60_000, intervals: [500, 1000] }).toBe(true);
  });
});
