// The single source of truth for every UNDOABLE scene collection, plus the
// unified undo/redo history. A React Context wraps the app; the reducer is the
// ONE chokepoint through which undoable mutations flow, so every mutation can
// record its own inverse. (The old ad-hoc history in PointCloudViewer only
// covered transforms + mask edits precisely because there was no such chokepoint.)
//
// View/display state (selection, visibility, point size, colormap, panel layout)
// is deliberately NOT here — it stays as local component state, out of undo scope.
//
// Phased migration (see plan): collections move into `SceneState` one at a time.
// A collection that isn't migrated yet simply has an empty map/array here and is
// still owned by its component; once migrated, its add/remove become undoable for
// free because the reducer is the only writer.

import React, { createContext, useContext, useMemo, useReducer, useRef } from 'react';
import type {
  CloudEditState,
  CloudFilters,
  LabelEditState,
  MeshColorMode,
  MeshEntry,
  QSMEntry,
  LADResultEntry,
  SkeletonEntry,
} from '../lib/pointCloudTypes';
import type { Scan } from '../lib/scan';
import {
  cloneCloudEditState,
  cloneLabelEditState,
  cloneTransform,
  invertTransaction,
  type HistoryTransaction,
  type ObjectKind,
  type SceneAction,
  type Vec3,
} from './sceneActions';

// Cap mirrors the original history (100 entries). Beyond this the oldest
// transactions are evicted; an evicted `remove` of an octree cloud frees its
// backend session (the only place a removed cloud's session is freed — see plan).
export const MAX_HISTORY = 100;

export interface SceneState {
  // Object collections (migrated in per phase).
  scans: Scan[];
  meshes: MeshEntry[];
  skeletons: SkeletonEntry[];
  qsms: QSMEntry[];
  ladResults: LADResultEntry[];
  // Transform maps, keyed by object id.
  meshPositions: Map<string, Vec3>;
  meshRotations: Map<string, Vec3>;
  meshScales: Map<string, Vec3>;
  skeletonPositions: Map<string, Vec3>;
  // Cloud edit state (translation + erased indices + pending deletes), keyed by scan id.
  editStates: Map<string, CloudEditState>;
  // Manual-labeling state (the ordered stroke stack + palette binding), keyed by
  // scan id. Separate from editStates because that map is deep-cloned on every
  // transform drag and a labeling session's stroke list would ride along.
  labelStates: Map<string, LabelEditState>;
  // Undoable per-object display props.
  meshOpacities: Map<string, number>;
  meshColorModes: Map<string, MeshColorMode>;
  cloudFilters: Map<string, CloudFilters>;
  // History: past (undoable) and future (redoable) transactions.
  past: HistoryTransaction[];
  future: HistoryTransaction[];
}

export function makeInitialSceneState(): SceneState {
  return {
    scans: [],
    meshes: [],
    skeletons: [],
    qsms: [],
    ladResults: [],
    meshPositions: new Map(),
    meshRotations: new Map(),
    meshScales: new Map(),
    skeletonPositions: new Map(),
    editStates: new Map(),
    labelStates: new Map(),
    meshOpacities: new Map(),
    meshColorModes: new Map(),
    cloudFilters: new Map(),
    past: [],
    future: [],
  };
}

// Callback invoked when a `remove` action is EVICTED off the history tail (or
// purged by a boundary). Used to free octree backend sessions exactly when the
// removed cloud is no longer undoable. Registered by the provider; defaults to a
// no-op so the reducer is pure/testable without it.
export type SessionFreeFn = (sessionId: string) => void;

// ── Store commands ──────────────────────────────────────────────────────────
// `commit` records a transaction (one user gesture); undo/redo replay; boundary
// clears history for the given ids (the destructive-op tombstone). `replace`
// directly sets a collection WITHOUT recording history — used during migration
// and for non-undoable bookkeeping the component still owns.
export type SceneCommand =
  | { c: 'commit'; tx: HistoryTransaction }
  | { c: 'undo' }
  | { c: 'redo' }
  | { c: 'boundary'; ids: string[] }
  | { c: 'labelBoundary'; id: string; slug: string }
  // Drop erase steps from history: the newest one per cloud (undone some other way),
  // or all of them (their points are no longer there to bring back).
  | { c: 'forgetErases'; ids: string[]; which: 'last' | 'all' }
  | { c: 'replaceCollection'; apply: (s: SceneState) => Partial<SceneState> };

// Apply ONE action to the collections (no history bookkeeping). Used by `commit`
// (forward) and by undo/redo (which feed inverted/original actions through here).
function applyAction(state: SceneState, action: SceneAction): SceneState {
  switch (action.t) {
    case 'add':
      return applyAdd(state, action);
    case 'remove':
      return applyRemove(state, action);
    case 'transform':
      return applyTransform(state, action.kind, action.id, action.after);
    case 'property':
      return applyProperty(state, action.kind, action.id, action.key, action.after);
    case 'maskEdit': {
      const editStates = new Map(state.editStates);
      editStates.set(action.id, cloneCloudEditState(action.after));
      return { ...state, editStates };
    }
    case 'labelEdit': {
      const labelStates = new Map(state.labelStates);
      labelStates.set(action.id, cloneLabelEditState(action.after));
      return { ...state, labelStates };
    }
    case 'replaceObject':
      return applyReplaceObject(state, action.kind, action.id, action.after);
  }
}

// Insert `obj` at `index` (clamped) when provided, else append. Used so undo of a
// delete restores the object at its original list position.
function insertAt<T>(arr: T[], obj: T, index?: number): T[] {
  if (index == null || index < 0 || index >= arr.length) return [...arr, obj];
  return [...arr.slice(0, index), obj, ...arr.slice(index)];
}

function applyAdd(state: SceneState, action: Extract<SceneAction, { t: 'add' }>): SceneState {
  const next = { ...state };
  switch (action.kind) {
    case 'scan':
      next.scans = insertAt(state.scans, action.object as Scan, action.index);
      break;
    case 'mesh':
      next.meshes = insertAt(state.meshes, action.object as MeshEntry, action.index);
      break;
    case 'skeleton':
      next.skeletons = insertAt(state.skeletons, action.object as SkeletonEntry, action.index);
      break;
    case 'qsm':
      next.qsms = insertAt(state.qsms, action.object as QSMEntry, action.index);
      break;
    case 'lad':
      next.ladResults = insertAt(state.ladResults, action.object as LADResultEntry, action.index);
      break;
  }
  if (action.transform) {
    return seedTransform(next, action.kind, action.id, action.transform);
  }
  return next;
}

function applyRemove(state: SceneState, action: Extract<SceneAction, { t: 'remove' }>): SceneState {
  const next = { ...state };
  switch (action.kind) {
    case 'scan':
      next.scans = state.scans.filter((s) => s.id !== action.id);
      break;
    case 'mesh':
      next.meshes = state.meshes.filter((m) => m.id !== action.id);
      break;
    case 'skeleton':
      next.skeletons = state.skeletons.filter((s) => s.id !== action.id);
      break;
    case 'qsm':
      next.qsms = state.qsms.filter((q) => q.id !== action.id);
      break;
    case 'lad':
      next.ladResults = state.ladResults.filter((r) => r.id !== action.id);
      break;
  }
  return next;
}

// Insert a removed object's transform/editState/filters back. Called when an
// 'add' that originated as the inverse of a 'remove' is applied (undo of a
// delete). The 'add' carries `transform`; editState/filters live on the original
// 'remove' action, so undo of a remove must restore them. We thread them via the
// add's payload object where possible; editState/filters are re-applied here when
// present on the action.
function seedTransform(
  state: SceneState,
  kind: ObjectKind,
  id: string,
  transform: { position: Vec3; rotation?: Vec3; scale?: Vec3 },
): SceneState {
  if (kind === 'mesh') {
    const meshPositions = new Map(state.meshPositions);
    meshPositions.set(id, { ...transform.position });
    const next: SceneState = { ...state, meshPositions };
    if (transform.rotation) {
      const meshRotations = new Map(state.meshRotations);
      meshRotations.set(id, { ...transform.rotation });
      next.meshRotations = meshRotations;
    }
    if (transform.scale) {
      const meshScales = new Map(state.meshScales);
      meshScales.set(id, { ...transform.scale });
      next.meshScales = meshScales;
    }
    return next;
  }
  if (kind === 'skeleton') {
    const skeletonPositions = new Map(state.skeletonPositions);
    skeletonPositions.set(id, { ...transform.position });
    return { ...state, skeletonPositions };
  }
  return state;
}

function applyTransform(
  state: SceneState,
  kind: 'mesh' | 'skeleton' | 'cloud',
  id: string,
  t: { position: Vec3; rotation?: Vec3; scale?: Vec3 },
): SceneState {
  if (kind === 'mesh') {
    const meshPositions = new Map(state.meshPositions);
    meshPositions.set(id, { ...t.position });
    const next: SceneState = { ...state, meshPositions };
    if (t.rotation) {
      const meshRotations = new Map(state.meshRotations);
      meshRotations.set(id, { ...t.rotation });
      next.meshRotations = meshRotations;
    }
    if (t.scale) {
      const meshScales = new Map(state.meshScales);
      meshScales.set(id, { ...t.scale });
      next.meshScales = meshScales;
    }
    return next;
  }
  if (kind === 'skeleton') {
    const skeletonPositions = new Map(state.skeletonPositions);
    skeletonPositions.set(id, { ...t.position });
    return { ...state, skeletonPositions };
  }
  // cloud: translation lives on editStates
  const editStates = new Map(state.editStates);
  const cur = editStates.get(id) ?? { translation: { x: 0, y: 0, z: 0 }, erasedIndices: new Set<number>() };
  editStates.set(id, { ...cloneCloudEditState(cur), translation: { ...t.position } });
  return { ...state, editStates };
}

function applyProperty(
  state: SceneState,
  kind: ObjectKind,
  id: string,
  key: 'label' | 'color' | 'opacity' | 'colorMode',
  value: unknown,
): SceneState {
  // opacity / colorMode live in side maps; label/color live on the entry object.
  if (key === 'opacity') {
    const meshOpacities = new Map(state.meshOpacities);
    meshOpacities.set(id, value as number);
    return { ...state, meshOpacities };
  }
  if (key === 'colorMode') {
    const meshColorModes = new Map(state.meshColorModes);
    meshColorModes.set(id, value as MeshColorMode);
    return { ...state, meshColorModes };
  }
  // label/color live on the entry object. The display-name field differs by
  // kind: scans use `label`, mesh/skeleton/qsm use `name`. Map the logical
  // 'label' key to the concrete field; 'color' is uniform.
  const field = key === 'label' ? (kind === 'scan' ? 'label' : 'name') : key;
  const setField = <T extends { id: string }>(arr: T[]): T[] =>
    arr.map((o) => (o.id === id ? { ...o, [field]: value } : o));
  switch (kind) {
    case 'scan':
      return { ...state, scans: setField(state.scans) };
    case 'mesh':
      return { ...state, meshes: setField(state.meshes) };
    case 'skeleton':
      return { ...state, skeletons: setField(state.skeletons) };
    case 'qsm':
      return { ...state, qsms: setField(state.qsms) };
    case 'lad':
      return { ...state, ladResults: setField(state.ladResults) };
  }
  return state;
}

function applyReplaceObject(
  state: SceneState,
  kind: 'mesh' | 'qsm',
  id: string,
  obj: MeshEntry | QSMEntry,
): SceneState {
  if (kind === 'mesh') {
    return { ...state, meshes: state.meshes.map((m) => (m.id === id ? (obj as MeshEntry) : m)) };
  }
  return { ...state, qsms: state.qsms.map((q) => (q.id === id ? (obj as QSMEntry) : q)) };
}

// Undo of a delete must also restore editState/filters that the original
// `remove` captured. We apply the inverse 'add' (object + transform) then layer
// any editState/filters from the matching past action. To keep this localized,
// undo/redo re-apply the WHOLE transaction's actions; for a 'remove' inverse we
// detect editState/filters on the source action and restore them here.
function restoreSidecarsForUndo(state: SceneState, action: SceneAction): SceneState {
  if (action.t !== 'remove' && action.t !== 'add') return state;
  let next = state;
  if (action.t === 'add' && action.labelState) {
    const labelStates = new Map(next.labelStates);
    labelStates.set(action.id, cloneLabelEditState(action.labelState));
    next = { ...next, labelStates };
  }
  if (action.editState) {
    const editStates = new Map(next.editStates);
    editStates.set(action.id, cloneCloudEditState(action.editState));
    next = { ...next, editStates };
  }
  if (action.filters) {
    const cloudFilters = new Map(next.cloudFilters);
    cloudFilters.set(action.id, action.filters);
    next = { ...next, cloudFilters };
  }
  return next;
}

// A transaction about to be undone, with each `add` carrying its object as it is NOW.
//
// An add records the object as created, and plenty happens to it that no later
// transaction records: a segmentation, a baked label column, computed normals. Redo
// used to put back the creation-time object: a cloud came back drawn from its import
// octree, its erased points on screen again although the session still had them
// deleted, and its new columns gone from the UI.
function captureUndoneAdds(state: SceneState, tx: HistoryTransaction): HistoryTransaction {
  const lists: Record<ObjectKind, { id: string }[]> = {
    scan: state.scans, mesh: state.meshes, skeleton: state.skeletons,
    qsm: state.qsms, lad: state.ladResults,
  };
  const actions = tx.actions.map((a): SceneAction => {
    const live = a.t === 'add' ? lists[a.kind].find((o) => o.id === a.id) : undefined;
    if (a.t !== 'add' || !live) return a;
    const next = { ...a, object: live as typeof a.object };
    if (a.kind === 'scan') {
      const edit = state.editStates.get(a.id);
      const labels = state.labelStates.get(a.id);
      next.editState = edit && cloneCloudEditState(edit);
      next.labelState = labels && cloneLabelEditState(labels);
      next.filters = state.cloudFilters.get(a.id);
      next.sessionId = (live as Scan).data?.octree?.sessionId ?? a.sessionId;
    } else if (a.kind === 'mesh' || a.kind === 'skeleton') {
      const position = (a.kind === 'mesh' ? state.meshPositions : state.skeletonPositions).get(a.id);
      if (position) {
        next.transform = cloneTransform({
          position,
          ...(a.kind === 'mesh' ? {
            rotation: state.meshRotations.get(a.id), scale: state.meshScales.get(a.id),
          } : {}),
        });
      }
    }
    return next;
  });
  return { ...tx, actions };
}

const isErase = (a: SceneAction): boolean => a.t === 'maskEdit'
  && (a.after.pendingDeletes?.length ?? 0) !== (a.before.pendingDeletes?.length ?? 0);

function forgetErases(history: HistoryTransaction[], ids: string[], which: 'last' | 'all'): HistoryTransaction[] {
  const wanted = new Set(ids);
  const out: HistoryTransaction[] = [];
  // Newest first, so 'last' takes the newest one per cloud.
  for (const tx of [...history].reverse()) {
    const actions = tx.actions.filter((a) => {
      if (!isErase(a) || !wanted.has(a.id)) return true;
      if (which === 'last') wanted.delete(a.id);
      return false;
    });
    if (actions.length === tx.actions.length) out.push(tx);
    else if (actions.length > 0) out.push({ ...tx, actions });
  }
  return out.reverse();
}

// Free backend sessions owned by evicted/purged transactions — but ONLY for
// scans that are no longer in the scene.
//
// Both directions leak without this. A `remove` that is evicted means the delete
// can no longer be undone, so its session is unreachable. An `add` that is
// evicted while its scan is ABSENT means the user undid an import and the undo
// can no longer be redone — equally unreachable, and previously never freed
// (the check matched `remove` only), so a multi-GB cloud stayed resident in the
// Python sidecar until the app quit.
//
// The liveness check is what makes handling `add` safe: an add is normally
// evicted while its scan is still on screen (history simply scrolled past the
// import), and freeing then would pull the session out from under a live cloud.
// Keying on "is this id still in state.scans" collapses both cases to the real
// question — can anything still reach this session?
//
// "On screen" is not the whole answer, though: the history that REMAINS can
// reach it too. Import a cloud, work past the history cap, then delete it: the
// import's `add` is evicted while the scan is off screen, but the delete is
// still in `past`, and undoing it restores the cloud. Freeing on the add's
// eviction handed that undo a cloud with no session, and every tool on it
// failed. So a session is freed only when no live scan holds it AND no retained
// transaction (past or future) names it.
function sessionIdsOf(action: SceneAction): string[] {
  if (action.t !== 'add' && action.t !== 'remove') return [];
  if (action.kind !== 'scan') return [];
  const ids: string[] = [];
  if (action.sessionId) ids.push(action.sessionId);
  const own = (action.object as Scan | undefined)?.data?.octree?.sessionId;
  if (own && own !== action.sessionId) ids.push(own);
  return ids;
}

/**
 * Every backend session the scene still holds: on screen, or reachable by an
 * undo or redo. File → New used to free only the clouds on screen, so a deleted
 * cloud whose delete could still be undone, or an undone import waiting in
 * redo, kept a session nothing could reach after the reset.
 */
export function sessionsHeldByScene(state: SceneState): { clouds: Set<string>; plants: Set<string> } {
  const clouds = new Set<string>();
  const plants = new Set<string>();
  const plantOf = (o: unknown) => (o as MeshEntry | undefined)?.plantSessionId;
  for (const s of state.scans) {
    const sid = s.data?.octree?.sessionId;
    if (sid) clouds.add(sid);
  }
  for (const m of state.meshes) if (m.plantSessionId) plants.add(m.plantSessionId);
  for (const tx of [...state.past, ...state.future]) {
    for (const a of tx.actions) {
      for (const sid of sessionIdsOf(a)) clouds.add(sid);
      if ((a.t === 'add' || a.t === 'remove') && a.kind === 'mesh') {
        const p = plantOf(a.object);
        if (p) plants.add(p);
      } else if (a.t === 'replaceObject' && a.kind === 'mesh') {
        for (const o of [a.before, a.after]) {
          const p = plantOf(o);
          if (p) plants.add(p);
        }
      }
    }
  }
  return { clouds, plants };
}

function freeEvictedSessions(
  evicted: HistoryTransaction[],
  freeSession: SessionFreeFn | undefined,
  liveScans: Scan[],
  retained: HistoryTransaction[],
) {
  if (!freeSession) return;
  const liveScanIds = new Set(liveScans.map((s) => s.id));
  const reachable = new Set<string>();
  for (const s of liveScans) {
    const sid = s.data?.octree?.sessionId;
    if (sid) reachable.add(sid);
  }
  for (const tx of retained) {
    for (const action of tx.actions) for (const sid of sessionIdsOf(action)) reachable.add(sid);
  }
  const freed = new Set<string>();
  for (const tx of evicted) {
    for (const action of tx.actions) {
      // Still on screen → the live cloud owns it; never free.
      if (action.t !== 'add' && action.t !== 'remove') continue;
      if (liveScanIds.has(action.id)) continue;
      for (const sessionId of sessionIdsOf(action)) {
        // Reachable by a live cloud or an undo/redo still in history; or
        // already freed (an id can appear in several evicted transactions).
        if (reachable.has(sessionId) || freed.has(sessionId)) continue;
        freed.add(sessionId);
        freeSession(sessionId);
      }
    }
  }
}

export interface SceneReducerContext {
  freeSession?: SessionFreeFn;
}

export function sceneReducer(
  state: SceneState,
  command: SceneCommand,
  ctx?: SceneReducerContext,
): SceneState {
  switch (command.c) {
    case 'replaceCollection': {
      const patch = command.apply(state);
      return { ...state, ...patch };
    }
    case 'commit': {
      // Apply the transaction forward, push to past, clear future, enforce cap.
      let next = state;
      for (const action of command.tx.actions) {
        next = applyAction(next, action);
      }
      const past = [...state.past, command.tx];
      let evicted: HistoryTransaction[] = [];
      if (past.length > MAX_HISTORY) {
        evicted = past.splice(0, past.length - MAX_HISTORY);
      }
      // A new commit also DISCARDS the redo stack, so anything sitting in
      // `future` becomes just as unreachable as a tail eviction — e.g. undo an
      // import, then do anything else, and that add can never be redone. Treat
      // the dropped future as evicted too or its session leaks.
      //
      // Liveness is judged against the POST-commit scene (`next`): this very
      // transaction may have just added or removed the scan in question.
      freeEvictedSessions(
        [...evicted, ...state.future],
        ctx?.freeSession,
        next.scans,
        past,
      );
      return { ...next, past, future: [] };
    }
    case 'undo': {
      if (state.past.length === 0) return state;
      const tx = state.past[state.past.length - 1];
      const inverse = invertTransaction(tx);
      let next = state;
      for (const action of inverse.actions) {
        next = applyAction(next, action);
        // The inverse of a 'remove' is an 'add'; the sidecar editState/filters
        // captured on the original 'remove' must also be restored. Find the
        // original action by id to recover them.
        if (action.t === 'add') {
          const orig = tx.actions.find((a) => a.t === 'remove' && a.id === action.id);
          if (orig) next = restoreSidecarsForUndo(next, orig);
        }
      }
      return {
        ...next,
        past: state.past.slice(0, -1),
        future: [captureUndoneAdds(state, tx), ...state.future],
      };
    }
    case 'redo': {
      if (state.future.length === 0) return state;
      const tx = state.future[0];
      let next = state;
      for (const action of tx.actions) {
        next = applyAction(next, action);
        if (action.t === 'add') next = restoreSidecarsForUndo(next, action);
      }
      return {
        ...next,
        past: [...state.past, tx],
        future: state.future.slice(1),
      };
    }
    case 'boundary': {
      // Destructive-op tombstone: drop any history (past + future) that touches
      // the given ids, freeing evicted cloud sessions. Centralizes the four old
      // post-bake `setHistory(prev => prev.filter(...))` purges.
      const idset = new Set(command.ids);
      const touches = (tx: HistoryTransaction) => tx.actions.some((a) => idset.has(a.id));
      const evicted = [...state.past.filter(touches), ...state.future.filter(touches)];
      const past = state.past.filter((tx) => !touches(tx));
      const future = state.future.filter((tx) => !touches(tx));
      freeEvictedSessions(evicted, ctx?.freeSession, state.scans, [...past, ...future]);
      return { ...state, past, future };
    }
    case 'forgetErases': {
      const past = forgetErases(state.past, command.ids, command.which);
      // A redo re-applies its strokes on top of the stack it recorded, which is no
      // longer the stack there is, so none of the cloud's erases can be redone.
      const future = forgetErases(state.future, command.ids, 'all');
      return past.length === state.past.length && future.length === state.future.length
        && past.every((tx, i) => tx === state.past[i]) && future.every((tx, i) => tx === state.future[i])
        ? state : { ...state, past, future };
    }
    case 'labelBoundary': {
      // A label Commit ends the undo history of ONE column on ONE cloud: the
      // backend drops that column's `label_history` when the commit arrives,
      // so a `labelEdit` from before it has no delta left to reverse. Leaving it
      // reachable made Cmd+Z after a commit resolve to "keep nothing" and roll
      // the committed labels back. Narrower than `boundary`, which would also
      // take the cloud's crop and transform history with it.
      const hits = (tx: HistoryTransaction) => tx.actions.some(
        (a) => a.t === 'labelEdit' && a.id === command.id && a.slug === command.slug);
      return {
        ...state,
        past: state.past.filter((tx) => !hits(tx)),
        future: state.future.filter((tx) => !hits(tx)),
      };
    }
  }
}

// ── React wiring ─────────────────────────────────────────────────────────────

export interface SceneContextValue {
  state: SceneState;
  dispatch: (command: SceneCommand) => void;
  commit: (tx: HistoryTransaction) => void;
  undo: () => void;
  redo: () => void;
  boundary: (ids: string[]) => void;
  labelBoundary: (id: string, slug: string) => void;
  canUndo: boolean;
  canRedo: boolean;
}

const SceneContext = createContext<SceneContextValue | null>(null);

export function SceneProvider({
  children,
  freeSession,
}: {
  children: React.ReactNode;
  freeSession?: SessionFreeFn;
}) {
  // Keep freeSession current without re-creating the reducer.
  const freeSessionRef = useRef(freeSession);
  freeSessionRef.current = freeSession;

  const [state, rawDispatch] = useReducer(
    (s: SceneState, c: SceneCommand) => sceneReducer(s, c, { freeSession: freeSessionRef.current }),
    undefined,
    makeInitialSceneState,
  );

  const value = useMemo<SceneContextValue>(
    () => ({
      state,
      dispatch: rawDispatch,
      commit: (tx) => rawDispatch({ c: 'commit', tx }),
      undo: () => rawDispatch({ c: 'undo' }),
      redo: () => rawDispatch({ c: 'redo' }),
      boundary: (ids) => rawDispatch({ c: 'boundary', ids }),
      labelBoundary: (id, slug) => rawDispatch({ c: 'labelBoundary', id, slug }),
      canUndo: state.past.length > 0,
      canRedo: state.future.length > 0,
    }),
    [state],
  );

  return <SceneContext.Provider value={value}>{children}</SceneContext.Provider>;
}

export function useScene(): SceneContextValue {
  const ctx = useContext(SceneContext);
  if (!ctx) throw new Error('useScene must be used within a SceneProvider');
  return ctx;
}

// Re-export the transaction helpers callers need to build commits.
export { cloneCloudEditState, cloneTransform };
