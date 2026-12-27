import { describe, it, expect, vi } from 'vitest';
import {
  sceneReducer,
  makeInitialSceneState,
  MAX_HISTORY,
  sessionsHeldByScene,
  type SceneState,
} from './sceneStore';
import type { HistoryTransaction, SceneAction } from './sceneActions';
import { orderRemovesForUndo } from './sceneActions';
import type {
  CloudEditState, LabelEditState, LabelStroke, MeshEntry,
} from '../lib/pointCloudTypes';
import type { Scan } from '../lib/scan';

// ── fixtures ─────────────────────────────────────────────────────────────────

function makeScan(id: string, overrides: Partial<Scan> = {}): Scan {
  return { id, label: id, visible: true, color: '#fff', ...overrides };
}

function makeMesh(id: string, overrides: Partial<MeshEntry> = {}): MeshEntry {
  return {
    id,
    sourceCloudId: 'c1',
    data: {
      vertices: new Float32Array(),
      indices: new Uint32Array(),
      vertexCount: 0,
      triangleCount: 0,
    },
    visible: true,
    color: '#0f0',
    method: 'delaunay' as MeshEntry['method'],
    ...overrides,
  };
}

function editState(indices: number[], translation = { x: 0, y: 0, z: 0 }): CloudEditState {
  return { translation, erasedIndices: new Set(indices) };
}

function tx(label: string, actions: SceneAction[]): HistoryTransaction {
  return { label, actions };
}

// Convenience: apply a sequence of commands.
function run(state: SceneState, ...commands: Parameters<typeof sceneReducer>[1][]): SceneState {
  return commands.reduce((s, c) => sceneReducer(s, c), state);
}

// ── add / remove round-trips ─────────────────────────────────────────────────

describe('add action', () => {
  it('adds an object; undo removes it; redo re-adds with same id', () => {
    const s0 = makeInitialSceneState();
    const scan = makeScan('s1');
    const s1 = run(s0, { c: 'commit', tx: tx('add', [{ t: 'add', kind: 'scan', id: 's1', object: scan }]) });
    expect(s1.scans).toHaveLength(1);
    expect(s1.scans[0].id).toBe('s1');

    const s2 = run(s1, { c: 'undo' });
    expect(s2.scans).toHaveLength(0);
    expect(s2.future).toHaveLength(1);

    const s3 = run(s2, { c: 'redo' });
    expect(s3.scans).toHaveLength(1);
    expect(s3.scans[0].id).toBe('s1');
    expect(s3.future).toHaveLength(0);
  });

  it('seeds a transform alongside an added mesh', () => {
    const s0 = makeInitialSceneState();
    const mesh = makeMesh('m1');
    const transform = { position: { x: 1, y: 2, z: 3 }, rotation: { x: 0, y: 0, z: 0 }, scale: { x: 1, y: 1, z: 1 } };
    const s1 = run(s0, { c: 'commit', tx: tx('add mesh', [{ t: 'add', kind: 'mesh', id: 'm1', object: mesh, transform }]) });
    expect(s1.meshPositions.get('m1')).toEqual({ x: 1, y: 2, z: 3 });

    const s2 = run(s1, { c: 'undo' });
    expect(s2.meshes).toHaveLength(0);
  });
});

describe('index preservation', () => {
  it('undo of a delete re-inserts the object at its original list position', () => {
    const meshes = [makeMesh('a'), makeMesh('b'), makeMesh('c')];
    let s = makeInitialSceneState();
    s = { ...s, meshes };
    // remove the MIDDLE mesh (index 1)
    const removeAction: SceneAction = { t: 'remove', kind: 'mesh', id: 'b', index: 1, object: meshes[1] };
    s = run(s, { c: 'commit', tx: tx('del b', [removeAction]) });
    expect(s.meshes.map((m) => m.id)).toEqual(['a', 'c']);

    s = run(s, { c: 'undo' });
    // 'b' restored between 'a' and 'c', not appended at the end
    expect(s.meshes.map((m) => m.id)).toEqual(['a', 'b', 'c']);

    // redo removes it again at the right spot
    s = run(s, { c: 'redo' });
    expect(s.meshes.map((m) => m.id)).toEqual(['a', 'c']);
  });

  it('a normal add (no index) appends', () => {
    let s = makeInitialSceneState();
    s = { ...s, meshes: [makeMesh('a')] };
    s = run(s, { c: 'commit', tx: tx('add b', [{ t: 'add', kind: 'mesh', id: 'b', object: makeMesh('b') }]) });
    expect(s.meshes.map((m) => m.id)).toEqual(['a', 'b']);
  });
});

describe('remove action', () => {
  it('removes; undo restores object with editState + filters intact', () => {
    const scan = makeScan('s1');
    const es = editState([4, 5, 6], { x: 7, y: 0, z: 0 });
    let s = makeInitialSceneState();
    s = { ...s, scans: [scan], editStates: new Map([['s1', es]]) };

    const removeAction: SceneAction = {
      t: 'remove',
      kind: 'scan',
      id: 's1',
      index: 0,
      object: scan,
      editState: es,
    };
    const s1 = run(s, { c: 'commit', tx: tx('remove', [removeAction]) });
    expect(s1.scans).toHaveLength(0);

    const s2 = run(s1, { c: 'undo' });
    expect(s2.scans).toHaveLength(1);
    expect(s2.scans[0].id).toBe('s1');
    // editState restored AND is a distinct Set (deep-clone guard)
    const restored = s2.editStates.get('s1')!;
    expect([...restored.erasedIndices].sort()).toEqual([4, 5, 6]);
    expect(restored.erasedIndices).not.toBe(es.erasedIndices);
    expect(restored.translation).toEqual({ x: 7, y: 0, z: 0 });
  });
});

// ── transform / property / maskEdit / replaceObject round-trips ──────────────

describe('transform action', () => {
  it('round-trips mesh position/rotation/scale', () => {
    const before = { position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, scale: { x: 1, y: 1, z: 1 } };
    const after = { position: { x: 5, y: 6, z: 7 }, rotation: { x: 0.1, y: 0, z: 0 }, scale: { x: 2, y: 2, z: 2 } };
    let s = makeInitialSceneState();
    s = run(s, { c: 'commit', tx: tx('move', [{ t: 'transform', kind: 'mesh', id: 'm1', before, after }]) });
    expect(s.meshPositions.get('m1')).toEqual({ x: 5, y: 6, z: 7 });
    expect(s.meshScales.get('m1')).toEqual({ x: 2, y: 2, z: 2 });

    s = run(s, { c: 'undo' });
    expect(s.meshPositions.get('m1')).toEqual({ x: 0, y: 0, z: 0 });
    expect(s.meshRotations.get('m1')).toEqual({ x: 0, y: 0, z: 0 });

    s = run(s, { c: 'redo' });
    expect(s.meshPositions.get('m1')).toEqual({ x: 5, y: 6, z: 7 });
  });

  it('cloud transform writes translation into editStates', () => {
    let s = makeInitialSceneState();
    const before = { position: { x: 0, y: 0, z: 0 } };
    const after = { position: { x: 3, y: 0, z: 0 } };
    s = run(s, { c: 'commit', tx: tx('cloud move', [{ t: 'transform', kind: 'cloud', id: 'c1', before, after }]) });
    expect(s.editStates.get('c1')!.translation).toEqual({ x: 3, y: 0, z: 0 });
    s = run(s, { c: 'undo' });
    expect(s.editStates.get('c1')!.translation).toEqual({ x: 0, y: 0, z: 0 });
  });
});

describe('property action', () => {
  it('round-trips each key', () => {
    let s = makeInitialSceneState();
    s = { ...s, meshes: [makeMesh('m1', { color: '#000', name: 'old' })] };

    // color (on entry)
    s = run(s, { c: 'commit', tx: tx('color', [{ t: 'property', kind: 'mesh', id: 'm1', key: 'color', before: '#000', after: '#f00' }]) });
    expect(s.meshes[0].color).toBe('#f00');
    s = run(s, { c: 'undo' });
    expect(s.meshes[0].color).toBe('#000');

    // opacity (side map)
    s = run(s, { c: 'commit', tx: tx('opacity', [{ t: 'property', kind: 'mesh', id: 'm1', key: 'opacity', before: 1, after: 0.5 }]) });
    expect(s.meshOpacities.get('m1')).toBe(0.5);
    s = run(s, { c: 'undo' });
    expect(s.meshOpacities.get('m1')).toBe(1);

    // colorMode (side map)
    s = run(s, { c: 'commit', tx: tx('cm', [{ t: 'property', kind: 'mesh', id: 'm1', key: 'colorMode', before: 'solid', after: 'inclination' }]) });
    expect(s.meshColorModes.get('m1')).toBe('inclination');
    s = run(s, { c: 'undo' });
    expect(s.meshColorModes.get('m1')).toBe('solid');
  });

  it("maps the 'label' key to the entry's display-name field per kind", () => {
    // mesh uses `name`
    let s = makeInitialSceneState();
    s = { ...s, meshes: [makeMesh('m1', { name: 'old' })] };
    s = run(s, { c: 'commit', tx: tx('rename', [{ t: 'property', kind: 'mesh', id: 'm1', key: 'label', before: 'old', after: 'new' }]) });
    expect(s.meshes[0].name).toBe('new');
    s = run(s, { c: 'undo' });
    expect(s.meshes[0].name).toBe('old');

    // scan uses `label`
    s = { ...s, scans: [makeScan('sc1', { label: 'A' })] };
    s = run(s, { c: 'commit', tx: tx('rename scan', [{ t: 'property', kind: 'scan', id: 'sc1', key: 'label', before: 'A', after: 'B' }]) });
    expect(s.scans[0].label).toBe('B');
    s = run(s, { c: 'undo' });
    expect(s.scans[0].label).toBe('A');
  });
});

describe('maskEdit action', () => {
  it('round-trips CloudEditState and preserves pendingDeletes order', () => {
    let s = makeInitialSceneState();
    const before = editState([1]);
    const after: CloudEditState = {
      translation: { x: 0, y: 0, z: 0 },
      erasedIndices: new Set([1, 2, 3]),
      pendingDeletes: [
        { kind: 'box', min: [0, 0, 0], max: [1, 1, 1] },
        { kind: 'box', min: [2, 2, 2], max: [3, 3, 3] },
      ],
    };
    s = run(s, { c: 'commit', tx: tx('erase', [{ t: 'maskEdit', id: 'c1', before, after }]) });
    const got = s.editStates.get('c1')!;
    expect([...got.erasedIndices].sort()).toEqual([1, 2, 3]);
    expect(got.pendingDeletes).toHaveLength(2);
    expect((got.pendingDeletes![0] as { min: number[] }).min).toEqual([0, 0, 0]);
    expect((got.pendingDeletes![1] as { min: number[] }).min).toEqual([2, 2, 2]);

    s = run(s, { c: 'undo' });
    expect([...s.editStates.get('c1')!.erasedIndices]).toEqual([1]);
  });
});

describe('labelEdit action', () => {
  const stroke = (id: string, toClass: number): LabelStroke => ({
    strokeId: id,
    region: { kind: 'box', min: [0, 0, 0], max: [1, 1, 1] },
    toClass,
  });

  const labelState = (strokes: LabelStroke[], activeClass = 0): LabelEditState => ({
    strokes, activeClass,
  });

  it('round-trips the stroke stack and preserves order', () => {
    // Order is load-bearing: labeling is not commutative, so undo must restore
    // the exact sequence rather than a set.
    let s = makeInitialSceneState();
    const before = labelState([stroke('s1', 1)]);
    const after = labelState([stroke('s1', 1), stroke('s2', 2), stroke('s3', 3)], 3);

    s = run(s, { c: 'commit', tx: tx('paint', [{ t: 'labelEdit', id: 'c1', slug: 'manual_class', before, after }]) });
    const got = s.labelStates.get('c1')!;
    expect(got.strokes.map((x) => x.strokeId)).toEqual(['s1', 's2', 's3']);
    expect(got.activeClass).toBe(3);

    s = run(s, { c: 'undo' });
    expect(s.labelStates.get('c1')!.strokes.map((x) => x.strokeId)).toEqual(['s1']);

    s = run(s, { c: 'redo' });
    expect(s.labelStates.get('c1')!.strokes).toHaveLength(3);
  });

  it('deep-clones strokes so a snapshot cannot mutate with the live list', () => {
    // The same trap cloneCloudEditState guards against for its Set: sharing the
    // array reference would make undo restore the mutated state.
    let s = makeInitialSceneState();
    const live = labelState([stroke('s1', 1)]);
    s = run(s, { c: 'commit', tx: tx('paint', [{ t: 'labelEdit', id: 'c1', slug: 'manual_class', before: labelState([]), after: live }]) });

    live.strokes.push(stroke('sneaky', 9));
    (live.strokes[0].region as { min: number[] }).min[0] = 99;

    const got = s.labelStates.get('c1')!;
    expect(got.strokes).toHaveLength(1);
    expect((got.strokes[0].region as { min: number[] }).min[0]).toBe(0);
  });

  it('does NOT ride on editStates (a transform drag must not copy the session)', () => {
    let s = makeInitialSceneState();
    s = run(s, { c: 'commit', tx: tx('paint', [{ t: 'labelEdit', id: 'c1', slug: 'manual_class', before: labelState([]), after: labelState([stroke('s1', 1)]) }]) });
    expect(s.editStates.get('c1')).toBeUndefined();
    expect(s.labelStates.get('c1')!.strokes).toHaveLength(1);
  });

  it('keeps label and mask edits independent on the same cloud', () => {
    let s = makeInitialSceneState();
    s = run(s, { c: 'commit', tx: tx('paint', [{ t: 'labelEdit', id: 'c1', slug: 'manual_class', before: labelState([]), after: labelState([stroke('s1', 1)]) }]) });
    s = run(s, { c: 'commit', tx: tx('erase', [{ t: 'maskEdit', id: 'c1', before: editState([]), after: editState([7]) }]) });

    // Undoing the erase must leave the labeling alone.
    s = run(s, { c: 'undo' });
    expect([...s.editStates.get('c1')!.erasedIndices]).toEqual([]);
    expect(s.labelStates.get('c1')!.strokes).toHaveLength(1);
  });

  it('carries fromClasses (the From-class gate) through undo', () => {
    let s = makeInitialSceneState();
    const gated: LabelStroke = { ...stroke('s1', 2), fromClasses: [1] };
    s = run(s, { c: 'commit', tx: tx('paint', [{ t: 'labelEdit', id: 'c1', slug: 'manual_class', before: labelState([]), after: labelState([gated]) }]) });
    expect(s.labelStates.get('c1')!.strokes[0].fromClasses).toEqual([1]);
    s = run(s, { c: 'undo' });
    expect(s.labelStates.get('c1')!.strokes).toHaveLength(0);
  });
});

describe('replaceObject action', () => {
  it('round-trips a mesh replacement (morph)', () => {
    let s = makeInitialSceneState();
    const before = makeMesh('m1', { name: 'young' });
    const after = makeMesh('m1', { name: 'old' });
    s = { ...s, meshes: [before] };
    s = run(s, { c: 'commit', tx: tx('morph', [{ t: 'replaceObject', kind: 'mesh', id: 'm1', before, after }]) });
    expect(s.meshes[0].name).toBe('old');
    s = run(s, { c: 'undo' });
    expect(s.meshes[0].name).toBe('young');
  });

  it('round-trips a voxel-grid subdivision edit (Transform panel)', () => {
    // Grid subdivisions live on the MeshEntry, so a panel edit rides a
    // replaceObject action — matching commitMeshGridEdit in PointCloudViewer.
    let s = makeInitialSceneState();
    const grid = makeMesh('g1', { gridSubdivisions: { x: 1, y: 1, z: 1 } });
    s = run(s, { c: 'commit', tx: tx('add grid', [{ t: 'add', kind: 'mesh', id: 'g1', object: grid }]) });
    const after = { ...grid, gridSubdivisions: { x: 4, y: 3, z: 2 } };
    s = run(s, { c: 'commit', tx: tx('edit grid', [{ t: 'replaceObject', kind: 'mesh', id: 'g1', before: grid, after }]) });
    expect(s.meshes[0].gridSubdivisions).toEqual({ x: 4, y: 3, z: 2 });

    s = run(s, { c: 'undo' });
    expect(s.meshes[0].gridSubdivisions).toEqual({ x: 1, y: 1, z: 1 });
    s = run(s, { c: 'redo' });
    expect(s.meshes[0].gridSubdivisions).toEqual({ x: 4, y: 3, z: 2 });
  });
});

// Regression: the voxel-grid undo/redo bug. A grid is created (its `add`
// action seeds identity transforms), then resized/moved/rotated via the
// Transform panel. Earlier those panel edits bypassed history entirely, so a
// single undo jumped past them and the following redo replayed only the `add` —
// whose seeded identity transform clobbered the live values, snapping the grid
// back to defaults. The fix records each panel edit as its own transform/
// replaceObject transaction; this test pins the resulting invariant: editing
// after a create, then undo→redo, preserves the edited transform.
describe('create-then-edit-then-undo-redo (grid bug)', () => {
  it('a transform edit after an add survives one undo + one redo', () => {
    let s = makeInitialSceneState();
    // 1. Create grid — add seeds identity transforms (origin / no-rot / unit).
    const grid = makeMesh('g1', { gridSubdivisions: { x: 1, y: 1, z: 1 } });
    const identity = { position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, scale: { x: 1, y: 1, z: 1 } };
    s = run(s, { c: 'commit', tx: tx('Create shape', [{ t: 'add', kind: 'mesh', id: 'g1', object: grid, transform: identity }]) });

    // 2. Resize + move + rotate via the panel — each a transform transaction.
    const moved = { position: { x: 10, y: 20, z: 30 }, rotation: { x: 0.5, y: 0, z: 0 }, scale: { x: 3, y: 3, z: 3 } };
    s = run(s, { c: 'commit', tx: tx('move mesh', [{ t: 'transform', kind: 'mesh', id: 'g1', before: identity, after: moved }]) });
    expect(s.meshPositions.get('g1')).toEqual({ x: 10, y: 20, z: 30 });
    expect(s.meshScales.get('g1')).toEqual({ x: 3, y: 3, z: 3 });

    // 3. One undo reverts only the LAST edit (not the create); the grid stays.
    s = run(s, { c: 'undo' });
    expect(s.meshes).toHaveLength(1); // grid not removed
    expect(s.meshPositions.get('g1')).toEqual({ x: 0, y: 0, z: 0 });
    expect(s.meshScales.get('g1')).toEqual({ x: 1, y: 1, z: 1 });

    // 4. Redo restores the edited transform — NOT the add's identity defaults.
    s = run(s, { c: 'redo' });
    expect(s.meshes).toHaveLength(1);
    expect(s.meshPositions.get('g1')).toEqual({ x: 10, y: 20, z: 30 });
    expect(s.meshRotations.get('g1')).toEqual({ x: 0.5, y: 0, z: 0 });
    expect(s.meshScales.get('g1')).toEqual({ x: 3, y: 3, z: 3 });
  });
});

// ── batching ─────────────────────────────────────────────────────────────────

describe('redo of an undone add', () => {
  it('brings back the object as it was when undone, not as it was created', () => {
    // A segmentation, a baked column or computed normals replaces a cloud's data with
    // no transaction. Redo re-inserted the object captured at import: its old octree,
    // with erased points on screen that the session still had deleted.
    const created = { ...makeScan('s1'), data: { octree: { cacheId: 'import', sessionId: 'a' } } } as unknown as Scan;
    const worked = { ...created, data: { octree: { cacheId: 'segmented', sessionId: 'b' } } } as unknown as Scan;
    const edit = { ...editState([]), pendingDeletes: [{ kind: 'box' as const, min: [0, 0, 0] as [number, number, number], max: [1, 1, 1] as [number, number, number] }], pendingDeletedCount: 9 };
    let s = run(makeInitialSceneState(),
      { c: 'commit', tx: tx('add', [{ t: 'add', kind: 'scan', id: 's1', object: created, sessionId: 'a' }]) },
      { c: 'replaceCollection', apply: () => ({ scans: [worked], editStates: new Map([['s1', edit]]) }) },
      { c: 'undo' });
    expect(s.scans).toHaveLength(0);
    expect(sessionsHeldByScene(s).clouds).toEqual(new Set(['b']));
    s = run(s, { c: 'replaceCollection', apply: () => ({ editStates: new Map() }) }, { c: 'redo' });
    expect(s.scans[0]).toBe(worked);
    expect(s.editStates.get('s1')).toEqual(expect.objectContaining({ pendingDeletedCount: 9, pendingDeletes: edit.pendingDeletes }));
  });
});

describe('forgetErases command', () => {
  const REGION = { kind: 'box' as const, min: [0, 0, 0] as [number, number, number], max: [1, 1, 1] as [number, number, number] };
  const erase = (id: string, had: number): SceneAction => ({
    t: 'maskEdit', id,
    before: { ...editState([]), pendingDeletes: Array(had).fill(REGION) },
    after: { ...editState([]), pendingDeletes: Array(had + 1).fill(REGION) },
  });
  const history = () => run(makeInitialSceneState(),
    { c: 'commit', tx: tx('first', [erase('a', 0), erase('b', 0)]) },
    { c: 'commit', tx: tx('move', [{ t: 'maskEdit', id: 'a', before: editState([]), after: editState([], { x: 1, y: 0, z: 0 }) }]) },
    { c: 'commit', tx: tx('second', [erase('a', 1)]) });

  it('drops the newest stroke of a cloud, and only strokes', () => {
    const s = run(history(), { c: 'forgetErases', ids: ['a'], which: 'last' });
    expect(s.past.map((t) => t.label)).toEqual(['first', 'move']);
    expect(s.past[0].actions).toHaveLength(2);
  });

  it('drops every stroke of a cloud, leaving the other clouds of a shared one', () => {
    const s = run(history(), { c: 'forgetErases', ids: ['a'], which: 'all' });
    expect(s.past.map((t) => [t.label, t.actions.map((a) => a.id)])).toEqual([['first', ['b']], ['move', ['a']]]);
  });

  it('never leaves a stroke to redo onto a stack that has changed', () => {
    const s = run(history(), { c: 'undo' }, { c: 'forgetErases', ids: ['a'], which: 'last' });
    expect(s.future).toEqual([]);
    expect(s.past.map((t) => [t.label, t.actions.map((a) => a.id)])).toEqual([['first', ['b']], ['move', ['a']]]);
  });

  it('changes nothing, and re-renders nothing, when there is nothing to forget', () => {
    const s = history();
    expect(run(s, { c: 'forgetErases', ids: ['zzz'], which: 'all' })).toBe(s);
  });
});

describe('batched transaction', () => {
  it('one transaction with N removes is a single undo', () => {
    const scans = [makeScan('a'), makeScan('b'), makeScan('c')];
    let s = makeInitialSceneState();
    s = { ...s, scans };
    const actions: SceneAction[] = scans.map((sc, i) => ({
      t: 'remove' as const,
      kind: 'scan' as const,
      id: sc.id,
      index: i,
      object: sc,
    }));
    s = run(s, { c: 'commit', tx: tx('Delete 3 scans', actions) });
    expect(s.scans).toHaveLength(0);
    expect(s.past).toHaveLength(1);

    s = run(s, { c: 'undo' });
    expect(s.scans).toHaveLength(3);
    expect(s.scans.map((x) => x.id).sort()).toEqual(['a', 'b', 'c']);
  });
});

// ── boundary ─────────────────────────────────────────────────────────────────

describe('boundary command', () => {
  it('clears past + future entries that touch the given ids', () => {
    let s = makeInitialSceneState();
    s = { ...s, meshes: [makeMesh('m1')] };
    // a transform on m1 (will be purged), and one on m2 (must survive)
    s = run(
      s,
      { c: 'commit', tx: tx('move m1', [{ t: 'transform', kind: 'mesh', id: 'm1', before: { position: { x: 0, y: 0, z: 0 } }, after: { position: { x: 1, y: 0, z: 0 } } }]) },
      { c: 'commit', tx: tx('move m2', [{ t: 'transform', kind: 'mesh', id: 'm2', before: { position: { x: 0, y: 0, z: 0 } }, after: { position: { x: 9, y: 0, z: 0 } } }]) },
    );
    expect(s.past).toHaveLength(2);

    s = run(s, { c: 'boundary', ids: ['m1'] });
    expect(s.past).toHaveLength(1);
    expect(s.past[0].label).toBe('move m2');

    // a subsequent undo must NOT resurrect m1's pre-boundary state
    s = run(s, { c: 'undo' });
    expect(s.meshPositions.get('m2')).toEqual({ x: 0, y: 0, z: 0 });
    expect(s.past).toHaveLength(0);
  });
});

describe('labelBoundary command', () => {
  const label = (id: string, slug: string, strokeIds: string[]): SceneAction => ({
    t: 'labelEdit', id, slug,
    before: { strokes: [], activeClass: 64, visibleClasses: [], paletteId: 'p' },
    after: {
      strokes: strokeIds.map((strokeId) => ({ strokeId, region: {} as never, toClass: 64 })),
      activeClass: 64, visibleClasses: [], paletteId: 'p',
    },
  });

  it('drops only that cloud+column label history, keeping crops and other columns', () => {
    let s = makeInitialSceneState();
    s = run(
      s,
      { c: 'commit', tx: tx('crop s1', [{ t: 'maskEdit', id: 's1', before: {} as never, after: {} as never }]) },
      { c: 'commit', tx: tx('paint s1', [label('s1', 'manual_class', ['a'])]) },
      { c: 'commit', tx: tx('paint s1 wood', [label('s1', 'wood_class', ['b'])]) },
      { c: 'commit', tx: tx('paint s2', [label('s2', 'manual_class', ['c'])]) },
    );
    s = run(s, { c: 'labelBoundary', id: 's1', slug: 'manual_class' });
    expect(s.past.map((t) => t.label)).toEqual(['crop s1', 'paint s1 wood', 'paint s2']);
  });

  it('a stroke painted after the boundary undoes back to the boundary, not past it', () => {
    let s = makeInitialSceneState();
    s = run(
      s,
      { c: 'commit', tx: tx('s1', [label('c', 'manual_class', ['s1'])]) },
      { c: 'commit', tx: tx('s2', [label('c', 'manual_class', ['s1', 's2'])]) },
      { c: 'labelBoundary', id: 'c', slug: 'manual_class' },
      { c: 'commit', tx: tx('s3', [label('c', 'manual_class', ['s3'])]) },
      { c: 'undo' },
    );
    expect(s.labelStates.get('c')?.strokes).toEqual([]);
    // Nothing left: a second undo cannot reach the committed strokes.
    expect(s.past).toHaveLength(0);
  });
});

// ── cap + eviction ───────────────────────────────────────────────────────────

describe('history cap + session eviction', () => {
  it('caps past at MAX_HISTORY and frees the evicted remove-scan session exactly once', () => {
    const freeSession = vi.fn();
    let s = makeInitialSceneState();

    // First transaction is a scan removal carrying a sessionId; it should be the
    // one evicted once we push MAX_HISTORY more transactions on top.
    const removeTx = tx('remove s1', [
      { t: 'remove', kind: 'scan', id: 's1', index: 0, object: makeScan('s1'), sessionId: 'sess-1' },
    ]);
    s = sceneReducer(s, { c: 'commit', tx: removeTx }, { freeSession });

    for (let i = 0; i < MAX_HISTORY; i++) {
      const id = `n${i}`;
      s = sceneReducer(
        s,
        { c: 'commit', tx: tx(id, [{ t: 'add', kind: 'mesh', id, object: makeMesh(id) }]) },
        { freeSession },
      );
    }

    expect(s.past).toHaveLength(MAX_HISTORY);
    expect(freeSession).toHaveBeenCalledTimes(1);
    expect(freeSession).toHaveBeenCalledWith('sess-1');
  });

  it('boundary frees the session of a purged remove', () => {
    const freeSession = vi.fn();
    let s = makeInitialSceneState();
    const removeTx = tx('remove s1', [
      { t: 'remove', kind: 'scan', id: 's1', index: 0, object: makeScan('s1'), sessionId: 'sess-x' },
    ]);
    s = sceneReducer(s, { c: 'commit', tx: removeTx }, { freeSession });
    s = sceneReducer(s, { c: 'boundary', ids: ['s1'] }, { freeSession });
    expect(freeSession).toHaveBeenCalledWith('sess-x');
  });

  // ── undone imports ────────────────────────────────────────────────────────
  // An UNDONE add still owns a live backend session, but undo pushes the
  // original `add` onto `future` — so the transaction that eventually becomes
  // unreachable is an add, not a remove. The free check used to match `remove`
  // only, so importing a multi-GB cloud and pressing Cmd+Z leaked that cloud in
  // the Python sidecar for the life of the process.
  //
  // The guard that makes freeing an `add` safe is the liveness check: an add is
  // normally evicted while its scan is still on screen, and freeing then would
  // yank the session out from under a rendered cloud.

  const scanWithSession = (id: string, sessionId: string): Scan =>
    makeScan(id, { data: { octree: { sessionId } } } as unknown as Partial<Scan>);

  const importTx = (id: string, sessionId: string) =>
    tx(`import ${id}`, [
      { t: 'add', kind: 'scan', id, object: scanWithSession(id, sessionId), sessionId },
    ]);

  it('frees the session of an undone import once a boundary purges it', () => {
    const freeSession = vi.fn();
    let s = makeInitialSceneState();
    s = sceneReducer(s, { c: 'commit', tx: importTx('s1', 'sess-1') }, { freeSession });
    s = sceneReducer(s, { c: 'undo' }, { freeSession });
    expect(s.scans).toHaveLength(0);

    s = sceneReducer(s, { c: 'boundary', ids: ['s1'] }, { freeSession });
    expect(freeSession).toHaveBeenCalledWith('sess-1');
  });

  it('frees the session of an undone import dropped with the redo stack', () => {
    const freeSession = vi.fn();
    let s = makeInitialSceneState();
    s = sceneReducer(s, { c: 'commit', tx: importTx('s1', 'sess-9') }, { freeSession });
    s = sceneReducer(s, { c: 'undo' }, { freeSession });
    // Any new commit discards `future`, so the add can never be redone.
    s = sceneReducer(
      s,
      { c: 'commit', tx: tx('other', [{ t: 'add', kind: 'mesh', id: 'm1', object: makeMesh('m1') }]) },
      { freeSession },
    );
    expect(freeSession).toHaveBeenCalledWith('sess-9');
  });

  it('frees the session of an undone import evicted off the history tail', () => {
    const freeSession = vi.fn();
    let s = makeInitialSceneState();
    s = sceneReducer(s, { c: 'commit', tx: importTx('s1', 'sess-t') }, { freeSession });
    s = sceneReducer(s, { c: 'undo' }, { freeSession });
    // The undone add now sits in `future`; the first new commit drops it.
    s = sceneReducer(
      s,
      { c: 'commit', tx: tx('n', [{ t: 'add', kind: 'mesh', id: 'm0', object: makeMesh('m0') }]) },
      { freeSession },
    );
    expect(freeSession).toHaveBeenCalledWith('sess-t');
  });

  it('NEVER frees the session of a scan that is still in the scene', () => {
    // The add scrolls off the history tail while the cloud is still displayed —
    // freeing here would break a live cloud.
    const freeSession = vi.fn();
    let s = makeInitialSceneState();
    s = sceneReducer(s, { c: 'commit', tx: importTx('s1', 'sess-live') }, { freeSession });
    for (let i = 0; i < MAX_HISTORY + 2; i++) {
      s = sceneReducer(
        s,
        { c: 'commit', tx: tx(`n${i}`, [{ t: 'add', kind: 'mesh', id: `m${i}`, object: makeMesh(`m${i}`) }]) },
        { freeSession },
      );
    }
    expect(s.scans.map((x) => x.id)).toContain('s1');
    expect(freeSession).not.toHaveBeenCalled();
  });

  it('keeps the session alive when an undone import is redone', () => {
    const freeSession = vi.fn();
    let s = makeInitialSceneState();
    s = sceneReducer(s, { c: 'commit', tx: importTx('s1', 'sess-2') }, { freeSession });
    s = sceneReducer(s, { c: 'undo' }, { freeSession });
    s = sceneReducer(s, { c: 'redo' }, { freeSession });

    expect(s.scans.map((x) => x.id)).toContain('s1');
    expect(freeSession).not.toHaveBeenCalled();
  });

  it('keeps the session of a deleted cloud while its delete can still be undone', () => {
    // Import, work past the history cap, then delete: the import's add is
    // evicted while the scan is off screen, but the delete is still in `past`.
    // Freeing on the add's eviction handed the undo a cloud with no session.
    const freeSession = vi.fn();
    const filler = (i: number) => ({
      c: 'commit' as const,
      tx: tx(`n${i}`, [{ t: 'add', kind: 'mesh', id: `m${i}`, object: makeMesh(`m${i}`) }]),
    });
    let s = makeInitialSceneState();
    s = sceneReducer(s, { c: 'commit', tx: importTx('s1', 'sess-u') }, { freeSession });
    for (let i = 0; i < MAX_HISTORY - 2; i++) s = sceneReducer(s, filler(i), { freeSession });
    s = sceneReducer(s, { c: 'commit', tx: tx('del s1', [{
      t: 'remove', kind: 'scan', id: 's1', index: 0,
      object: scanWithSession('s1', 'sess-u'), sessionId: 'sess-u',
    }]) }, { freeSession });
    // Two more commits evict the import (and one filler); the delete stays.
    for (let i = 0; i < 2; i++) s = sceneReducer(s, filler(1000 + i), { freeSession });
    expect(s.past.some((t) => t.label === 'import s1')).toBe(false);
    expect(freeSession).not.toHaveBeenCalled();

    s = sceneReducer(s, { c: 'undo' }, { freeSession });  // undo the last filler
    s = sceneReducer(s, { c: 'undo' }, { freeSession });
    s = sceneReducer(s, { c: 'undo' }, { freeSession });  // undo the delete
    expect(s.scans.map((x) => x.id)).toContain('s1');
    expect(freeSession).not.toHaveBeenCalled();
  });

  it('frees the deleted cloud once its delete scrolls off too', () => {
    const freeSession = vi.fn();
    let s = makeInitialSceneState();
    s = sceneReducer(s, { c: 'commit', tx: importTx('s1', 'sess-v') }, { freeSession });
    s = sceneReducer(s, { c: 'commit', tx: tx('del s1', [{
      t: 'remove', kind: 'scan', id: 's1', index: 0,
      object: scanWithSession('s1', 'sess-v'), sessionId: 'sess-v',
    }]) }, { freeSession });
    for (let i = 0; i < MAX_HISTORY; i++) {
      s = sceneReducer(s, { c: 'commit', tx: tx(`n${i}`, [
        { t: 'add', kind: 'mesh', id: `m${i}`, object: makeMesh(`m${i}`) }]) }, { freeSession });
      // Nothing is freed while the delete is still undoable.
      if (s.past.some((t) => t.label === 'del s1')) expect(freeSession).not.toHaveBeenCalled();
    }
    expect(s.past.some((t) => t.label === 'del s1')).toBe(false);
    expect(freeSession).toHaveBeenCalledTimes(1);
    expect(freeSession).toHaveBeenCalledWith('sess-v');
  });

  it('sessionsHeldByScene names every session on screen or in undo/redo', () => {
    // File → New freed only the clouds on screen; these others were orphaned.
    let s = makeInitialSceneState();
    s = sceneReducer(s, { c: 'commit', tx: importTx('live', 'sess-live') });
    s = sceneReducer(s, { c: 'commit', tx: importTx('gone', 'sess-deleted') });
    s = sceneReducer(s, { c: 'commit', tx: tx('del gone', [{
      t: 'remove', kind: 'scan', id: 'gone', index: 1,
      object: scanWithSession('gone', 'sess-deleted'), sessionId: 'sess-deleted',
    }]) });
    const plant = makeMesh('p1', { plantSessionId: 'plant-1' } as Partial<MeshEntry>);
    s = sceneReducer(s, { c: 'commit', tx: tx('add plant', [{ t: 'add', kind: 'mesh', id: 'p1', object: plant }]) });
    s = sceneReducer(s, { c: 'commit', tx: tx('del plant', [{ t: 'remove', kind: 'mesh', id: 'p1', index: 0, object: plant }]) });
    s = sceneReducer(s, { c: 'commit', tx: importTx('undone', 'sess-undone') });
    s = sceneReducer(s, { c: 'undo' });          // the import now waits in redo

    expect(s.scans.map((x) => x.id)).toEqual(['live']);
    const held = sessionsHeldByScene(s);
    expect([...held.clouds].sort()).toEqual(['sess-deleted', 'sess-live', 'sess-undone']);
    expect([...held.plants]).toEqual(['plant-1']);
  });

  it('frees a session only once even when several evicted txs reference it', () => {
    const freeSession = vi.fn();
    let s = makeInitialSceneState();
    s = sceneReducer(s, { c: 'commit', tx: importTx('s1', 'sess-d') }, { freeSession });
    s = sceneReducer(
      s,
      { c: 'commit', tx: tx('del s1', [{
        t: 'remove', kind: 'scan', id: 's1', index: 0,
        object: scanWithSession('s1', 'sess-d'), sessionId: 'sess-d',
      }]) },
      { freeSession },
    );
    // Both the add and the remove touch s1 and carry the same session.
    s = sceneReducer(s, { c: 'boundary', ids: ['s1'] }, { freeSession });

    expect(freeSession).toHaveBeenCalledTimes(1);
    expect(freeSession).toHaveBeenCalledWith('sess-d');
  });
});

// ── deleting several objects ────────────────────────────────────────────────
describe('one undo restores a multi-delete in its original order', () => {
  it.each([
    [['a', 'c']],
    [['c', 'a']],
    [['d', 'a', 'c']],
  ])('deleting %j', (ids) => {
    let s = makeInitialSceneState();
    for (const id of ['a', 'b', 'c', 'd']) {
      s = sceneReducer(s, { c: 'commit', tx: tx(`add ${id}`, [{ t: 'add', kind: 'scan', id, object: makeScan(id) }]) });
    }
    const removes = ids.map((id) => ({
      t: 'remove' as const, kind: 'scan' as const, id,
      index: s.scans.findIndex((x) => x.id === id), object: s.scans.find((x) => x.id === id)!,
    }));
    s = sceneReducer(s, { c: 'commit', tx: tx('delete', orderRemovesForUndo(removes)) });
    expect(s.scans.map((x) => x.id)).toEqual(['a', 'b', 'c', 'd'].filter((x) => !ids.includes(x)));
    s = sceneReducer(s, { c: 'undo' });
    expect(s.scans.map((x) => x.id)).toEqual(['a', 'b', 'c', 'd']);
  });
});

// ── empty-stack guards ───────────────────────────────────────────────────────

describe('guards', () => {
  it('undo/redo on empty stacks are no-ops', () => {
    const s = makeInitialSceneState();
    expect(run(s, { c: 'undo' })).toEqual(s);
    expect(run(s, { c: 'redo' })).toEqual(s);
  });

  it('commit clears the future (no redo after a new branch)', () => {
    let s = makeInitialSceneState();
    s = run(
      s,
      { c: 'commit', tx: tx('a', [{ t: 'add', kind: 'mesh', id: 'm1', object: makeMesh('m1') }]) },
      { c: 'undo' },
    );
    expect(s.future).toHaveLength(1);
    s = run(s, { c: 'commit', tx: tx('b', [{ t: 'add', kind: 'mesh', id: 'm2', object: makeMesh('m2') }]) });
    expect(s.future).toHaveLength(0);
  });
});
