import { useState, useCallback, useMemo, useEffect } from 'react';
import { X } from 'lucide-react';
import type { Scan } from '../lib/scan';
import { hasData } from '../lib/scan';
import { QsmIcon } from './icons/QsmIcon';
import { SelectAllHeader } from './SelectAllHeader';
import {
  DEFAULT_TWIG_RADIUS_MM, TWIG_RADIUS_MAX_MM, TWIG_RADIUS_MIN_MM, TWIG_RADIUS_PRESETS, twigRadiusPreset,
} from '../lib/twigRadius';

export interface QSMStartOptions {
  // Fuse all selected scans into ONE QSM (multi-view of a single, pre-aligned
  // tree) vs build one QSM per scan. Only meaningful for >1 scan.
  aggregate: boolean;
  twigRadiusMm: number;
  // aRchi sibling-radius fork test (r2/r1). Below this the axis continues through
  // the fork; at or above it the fork is codominant and the shoot ENDS there.
  forkSymmetry: number;
}

interface QSMPopupProps {
  isOpen: boolean;
  onClose: () => void;
  // Fires when the user clicks Build. `opts` carries the multi-scan mode and the
  // twig-radius anchor.
  onStart: (scanIds: string[], opts: QSMStartOptions) => void;
  scans: Scan[];
  initialSelectedIds?: Set<string>;
  // True while a QSM build is running — disables Build so a second can't be fired.
  inProgress?: boolean;
  error?: string | null;
}

// Decide which eligible-scan ids to check when the modal opens. Mirrors
// seedBackfillSelection / TriangulationPopup:
//   - no incoming    → opened with nothing selected, so default to all eligible.
//   - incoming given → honor it, intersected with eligibility (may be EMPTY when
//     the selected scans aren't eligible — intentional, so we never silently
//     check a different, unselected scan).
// Computed FRESH from `incoming` on every open, so reopening with a different
// Scans-panel selection picks it up.
export function seedQSMSelection(
  eligibleIds: string[],
  incoming: Set<string>,
): Set<string> {
  const eligibleSet = new Set(eligibleIds);
  if (incoming.size === 0) {
    return new Set(eligibleIds);
  }
  return new Set([...incoming].filter(id => eligibleSet.has(id)));
}

type Box3Tuple = { min: [number, number, number]; max: [number, number, number] };

// The multi-scan mode a selection starts in. "One QSM from all scans" is for
// several views of ONE tree, which must overlap; scans whose boxes do not touch
// are separate trees, and fusing them used to model only the largest one and
// drop the rest. So: fuse only when every scan's box is linked to the others
// through overlaps. The boxes are the hits-only percentile boxes the backend
// measures at import (`robustBounds`): the raw `bounds` hold sky/miss points
// ~1 km out and would make every scan "overlap". A scan without one (a cloud
// built in the renderer) leaves the old default, fusing; the backend still
// refuses a fused build that cannot reach one of its scans (renderer-built
// clouds included: each travels as its own `point_part_sizes` entry).
export function defaultQSMMultiMode(
  boxes: Array<Box3Tuple | undefined>,
): 'aggregate' | 'per-scan' {
  if (boxes.length < 2 || boxes.some(b => !b)) return 'aggregate';
  const bs = boxes as Box3Tuple[];
  const touch = (a: Box3Tuple, b: Box3Tuple) =>
    [0, 1, 2].every(k => a.min[k] <= b.max[k] && b.min[k] <= a.max[k]);
  const reached = new Set([0]);
  const frontier = [0];
  while (frontier.length) {
    const i = frontier.pop()!;
    bs.forEach((b, j) => {
      if (!reached.has(j) && touch(bs[i], b)) { reached.add(j); frontier.push(j); }
    });
  }
  return reached.size === bs.length ? 'aggregate' : 'per-scan';
}

// QSM build setup. Models BackfillMissesPopup / TriangulationPopup: a scan picker
// that auto-selects from the current Scans-panel selection, plus the QSM-specific
// controls (multi-scan mode + twig radius). QSM needs point data, so every scan
// with data is eligible.
export function QSMPopup({
  isOpen,
  onClose,
  onStart,
  scans,
  initialSelectedIds,
  inProgress = false,
  error = null,
}: QSMPopupProps) {
  const eligible = useMemo(() => scans.filter(s => hasData(s)), [scans]);

  const [selectedScanIds, setSelectedScanIds] = useState<Set<string>>(new Set());
  // Multi-scan mode: fuse multi-view scans of one tree, or one QSM per scan. Only
  // surfaced when >1 scan is selected (a single selection always builds one QSM).
  // Follows the selection (defaultQSMMultiMode) until the user picks one.
  const [modeChoice, setModeChoice] = useState<'aggregate' | 'per-scan' | null>(null);
  const [twigRadiusMm, setTwigRadiusMm] = useState(DEFAULT_TWIG_RADIUS_MM);
  // The genus whose measured average the twig radius was set from; '' once the
  // user moves the slider, since the value is then theirs.
  const [twigGenus, setTwigGenus] = useState('');
  const twigPreset = twigRadiusPreset(twigGenus);
  // Axis continuation strictness = the aRchi fork test threshold. 0.75 is the
  // published default and is what terminates the redbud 'Y' and the almond head.
  const [forkSymmetry, setForkSymmetry] = useState(0.75);

  // Re-seed from the live Scans-panel selection every time the modal opens (like
  // LADPopup / BackfillMissesPopup). Depending only on `isOpen` — not `eligible` —
  // means a previous session's selection is never carried over.
  useEffect(() => {
    if (!isOpen) return;
    setSelectedScanIds(seedQSMSelection(
      eligible.map(s => s.id), initialSelectedIds ?? new Set<string>()));
    setModeChoice(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isOpen]);

  const selectedScans = useMemo(
    () => eligible.filter(s => selectedScanIds.has(s.id)),
    [eligible, selectedScanIds],
  );

  const totalPoints = useMemo(
    () => selectedScans.reduce((sum, s) => sum + (s.data?.pointCount ?? 0), 0),
    [selectedScans],
  );

  const toggleScan = useCallback((id: string) => {
    setSelectedScanIds(prev => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);
  const selectAll = useCallback(() => setSelectedScanIds(new Set(eligible.map(s => s.id))), [eligible]);
  const deselectAll = useCallback(() => setSelectedScanIds(new Set()), []);

  const suggestedMode = useMemo(
    () => defaultQSMMultiMode(selectedScans.map(s => s.data?.robustBounds)),
    [selectedScans],
  );
  const multiMode = modeChoice ?? suggestedMode;
  const setMultiMode = setModeChoice;

  const multi = selectedScans.length > 1;
  const aggregate = multi && multiMode === 'aggregate';

  const handleRun = useCallback(() => {
    if (selectedScans.length === 0) return;
    onStart(selectedScans.map(s => s.id), { aggregate, twigRadiusMm, forkSymmetry });
    onClose();
  }, [selectedScans, aggregate, twigRadiusMm, forkSymmetry, onStart, onClose]);

  if (!isOpen) return null;

  // Button label preserves the wording the inline panel used (and the E2E batch
  // test asserts): "Build 1 QSM from N scans" (aggregate) / "Build QSM (N scans)"
  // (per-scan) / "Build QSM" (single).
  const buildLabel = inProgress
    ? 'Building…'
    : multi
      ? (aggregate
          ? `Build 1 QSM from ${selectedScans.length} scans`
          : `Build ${selectedScans.length} QSMs from ${selectedScans.length} scans`)
      : 'Build QSM';

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center"
      onKeyDown={(e) => e.stopPropagation()}
    >
      <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" />

      <div data-testid="qsm-panel" className="relative bg-neutral-800 rounded-xl shadow-2xl border border-neutral-700 w-full max-w-2xl mx-4 overflow-hidden">
        <div className="flex items-center justify-between px-4 py-3 border-b border-neutral-700 bg-neutral-800/90">
          <div className="flex items-center gap-2">
            <QsmIcon className="w-4 h-4 text-neutral-400" />
            <h2 className="text-sm font-semibold text-white">Build QSM</h2>
          </div>
          <button onClick={onClose} className="p-1 rounded hover:bg-neutral-700 transition-colors">
            <X className="w-4 h-4 text-neutral-400" />
          </button>
        </div>

        <div className="p-4 space-y-4 max-h-[70vh] overflow-y-auto">
          <p className="text-[10px] text-neutral-500">
            Reconstruct the tree as connected cylinders with radii, segment continuous
            shoots, and classify them by shoot rank (trunk = 0, scaffolds = 1, …).
            Best on dormant (leaf-off) scans.
          </p>

          {/* Select controls + count */}
          <SelectAllHeader
            data-testid="qsm-select-all"
            label="Scans"
            selectedCount={selectedScanIds.size}
            totalCount={eligible.length}
            onSelectAll={selectAll}
            onDeselectAll={deselectAll}
          />

          {eligible.length === 0 ? (
            <div className="p-4 text-center text-xs text-neutral-500" data-testid="qsm-none-eligible">
              No scan has point data to build a QSM from. Import a point cloud first.
            </div>
          ) : (
            <div className="border border-neutral-700 rounded-lg overflow-hidden">
              <div className="grid grid-cols-[auto_1fr] gap-2 px-3 py-2 bg-neutral-900/80 border-b border-neutral-700 items-center">
                <div className="w-4" />
                <span className="text-[10px] font-medium text-neutral-500 uppercase tracking-wider">Scan</span>
              </div>
              <div className="max-h-[35vh] overflow-y-auto">
                {eligible.map(scan => {
                  const isSelected = selectedScanIds.has(scan.id);
                  const fileName = scan.label || scan.data!.fileName || 'Unnamed';
                  return (
                    <div
                      key={scan.id}
                      data-testid="qsm-scan-row"
                      data-scan-id={scan.id}
                      data-selected={isSelected}
                      className={`grid grid-cols-[auto_1fr] gap-2 px-3 py-2 items-center border-b border-neutral-700/50 transition-colors ${
                        isSelected ? 'bg-neutral-700/30' : 'bg-neutral-800/50 opacity-60'
                      }`}
                    >
                      <input
                        type="checkbox"
                        checked={isSelected}
                        onChange={() => toggleScan(scan.id)}
                        className="w-3.5 h-3.5 rounded border-neutral-600 bg-neutral-700 text-amber-500 focus:ring-0 focus:ring-offset-0 cursor-pointer"
                      />
                      <div className="flex items-center gap-2 min-w-0">
                        <div className="w-2 h-2 rounded-full flex-shrink-0" style={{ backgroundColor: scan.color }} />
                        <span className="text-xs text-white truncate" title={fileName}>{fileName}</span>
                        <span className="text-[9px] text-neutral-500 flex-shrink-0">
                          {scan.data!.pointCount.toLocaleString()} pts
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* Multi-scan mode: fuse multi-view scans of one tree, or one QSM per
              scan. Only shown when >1 scan is selected. */}
          {multi && (
            <div data-testid="qsm-multi-mode" className="border-t border-neutral-700 pt-4">
              <div className="text-[10px] text-neutral-400 mb-2">
                {selectedScans.length} scans selected
                {suggestedMode === 'per-scan' && (
                  <span data-testid="qsm-separate-trees" className="block text-neutral-500">
                    These scans do not overlap, so they look like separate trees.
                  </span>
                )}
              </div>
              <label className="flex items-start gap-2 mb-1.5 cursor-pointer">
                <input
                  data-testid="qsm-mode-aggregate"
                  type="radio"
                  name="qsm-multi-mode"
                  checked={multiMode === 'aggregate'}
                  onChange={() => setMultiMode('aggregate')}
                  disabled={inProgress}
                  className="mt-0.5 accent-amber-500"
                />
                <span className="text-[10px] text-neutral-300 leading-snug">
                  One QSM from all scans
                  <span className="block text-neutral-500">
                    Fuse multiple views of a single tree (must be pre-aligned).
                  </span>
                </span>
              </label>
              <label className="flex items-start gap-2 cursor-pointer">
                <input
                  data-testid="qsm-mode-per-scan"
                  type="radio"
                  name="qsm-multi-mode"
                  checked={multiMode === 'per-scan'}
                  onChange={() => setMultiMode('per-scan')}
                  disabled={inProgress}
                  className="mt-0.5 accent-amber-500"
                />
                <span className="text-[10px] text-neutral-300 leading-snug">
                  One QSM per scan
                  <span className="block text-neutral-500">
                    Build a separate QSM for each scan, in sequence.
                  </span>
                </span>
              </label>
            </div>
          )}

          {/* Twig radius anchor */}
          <div className="border-t border-neutral-700 pt-4">
            <label className="block text-[10px] text-neutral-400 mb-1">
              Twig radius: {twigRadiusMm.toFixed(2)} mm
            </label>
            <select
              data-testid="qsm-twig-genus"
              aria-label="Set twig radius from a genus"
              value={twigGenus}
              onChange={(e) => {
                setTwigGenus(e.target.value);
                const p = twigRadiusPreset(e.target.value);
                if (p) setTwigRadiusMm(p.radiusMm);
              }}
              disabled={inProgress}
              className="w-full mb-2 px-2 py-1.5 bg-neutral-700 border border-neutral-600 rounded text-xs text-white focus:outline-none focus:ring-1 focus:ring-amber-500/50"
            >
              <option value="">Set from a genus…</option>
              {TWIG_RADIUS_PRESETS.map(p => (
                <option key={p.genus} value={p.genus}>
                  {p.genus} ({p.common}): {p.radiusMm.toFixed(2)} mm
                </option>
              ))}
            </select>
            <input
              data-testid="qsm-twig-radius"
              type="range"
              min={TWIG_RADIUS_MIN_MM}
              max={TWIG_RADIUS_MAX_MM}
              step={0.01}
              value={twigRadiusMm}
              onChange={(e) => {
                setTwigGenus('');
                setTwigRadiusMm(parseFloat(e.target.value));
              }}
              disabled={inProgress}
              className="w-full accent-amber-500"
            />
            <div className="text-[9px] text-neutral-500 mt-1">
              Per-species radius the taper ends at in the twigs. It sets most of the fine-wood volume, so use your species' value.
              {!twigPreset && twigRadiusMm === DEFAULT_TWIG_RADIUS_MM && (
                <span data-testid="qsm-twig-default-note" className="block text-amber-400/80">
                  {DEFAULT_TWIG_RADIUS_MM.toFixed(2)} mm is only an average over tree genera. Pick yours above.
                </span>
              )}
              {twigPreset && (
                <span data-testid="qsm-twig-source" className="block">
                  {twigPreset.genus} average of {twigPreset.n} measured twigs, {twigPreset.minMm.toFixed(2)} to{' '}
                  {twigPreset.maxMm.toFixed(2)} mm (rTwig). Measure your own tree&apos;s twigs if you can.
                </span>
              )}
            </div>
          </div>

          {/* Axis continuation strictness (Stage F axis termination) */}
          <div className="border-t border-neutral-700 pt-4">
            <label className="block text-[10px] text-neutral-400 mb-1">
              Axis continuation: {forkSymmetry.toFixed(2)}
            </label>
            <input
              data-testid="qsm-fork-symmetry"
              type="range"
              min={0.6}
              max={0.95}
              step={0.01}
              value={forkSymmetry}
              onChange={(e) => setForkSymmetry(parseFloat(e.target.value))}
              disabled={inProgress}
              className="w-full accent-amber-500"
            />
            <div className="text-[9px] text-neutral-500 mt-1">
              How evenly two branches must match in thickness before a shoot is
              treated as ENDING at that fork. Lower ends the trunk more readily
              (headed / open-center trees); higher traces it through more forks
              (central leader).
            </div>
          </div>

          {error && (
            <div data-testid="qsm-error" className="p-2 bg-red-900/30 border border-red-600/50 rounded text-[10px] text-red-300">
              {error}
            </div>
          )}
        </div>

        <div className="px-4 py-3 border-t border-neutral-700 bg-neutral-800/90 flex items-center justify-between">
          <span className="text-[10px] text-neutral-500">
            {selectedScans.length > 0
              ? `${selectedScans.length} scan${selectedScans.length > 1 ? 's' : ''}, ${totalPoints.toLocaleString()} total points`
              : 'No scans selected'}
          </span>
          <button
            data-testid="qsm-build-button"
            onClick={handleRun}
            disabled={selectedScans.length === 0 || inProgress}
            className={`px-4 py-2 text-xs rounded font-medium flex items-center gap-2 ${
              selectedScans.length === 0 || inProgress
                ? 'bg-neutral-600 text-neutral-400 cursor-not-allowed'
                : 'bg-amber-600 hover:bg-amber-500 text-white'
            }`}
          >
            <QsmIcon className="w-3.5 h-3.5" />
            {buildLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
