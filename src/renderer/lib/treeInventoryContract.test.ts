// The Tree Inventory window's stand summary and CSV exports (standSummary.ts,
// treeInventory.ts) pinned as a contract shared with the Python client's port
// (python/phytograph/_inventory.py, asserted by
// python/tests/test_tree_inventory_contract.py). The input is a real backend
// inventory and batch QSM of tests/e2e/fixtures/forest-plot.xyz, plus edits
// (a dead tree, a label needing CSV quoting) and one failed QSM record. This
// side computes the summaries (in Inventory.stand_summary()'s snake_case shape)
// and the exact CSV text.
//
// To regenerate after an intended change:
//   PHYTOGRAPH_WRITE_TREE_INVENTORY_CONTRACT=1 npx vitest run src/renderer/lib/treeInventoryContract.test.ts
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  DEFAULT_STAND_SETTINGS, buildStandCsv, standTrees, summarizeStand, treeBiomassKg,
  type StandSettings, type StandSummary,
} from './standSummary';
import { buildStemCurveCsv, buildTreeListCsv, buildTreeQsmCsv, type TreeEdits } from './treeInventory';

const CONTRACT = join(__dirname, '..', '..', 'shared', 'treeInventory.contract.json');

const SETTINGS: Record<string, StandSettings> = {
  defaults: DEFAULT_STAND_SETTINGS,
  chave_entered_area: { ...DEFAULT_STAND_SETTINGS, biomassMethod: 'chave2014', plotAreaM2: 500, minDbhCm: 10, excludeDead: false, woodDensity: 0.62 },
  jenkins_pine_fine_classes: { ...DEFAULT_STAND_SETTINGS, biomassMethod: 'jenkins2003', jenkinsGroup: 'pine', dbhClassCm: 2.5, heightClassM: 0.3 },
  qsm_volume: { ...DEFAULT_STAND_SETTINGS, biomassMethod: 'qsm', woodDensity: 0.6, minDbhCm: 0 },
};

const snake = (s: StandSummary) => ({
  plot_area_m2: s.plotAreaM2, plot_area_source: s.plotAreaSource, n_trees: s.nTrees,
  stems_per_ha: s.stemsPerHa, basal_area_m2_per_ha: s.basalAreaM2PerHa, qmd_cm: s.qmdCm,
  lorey_height_m: s.loreyHeightM, mean_height_m: s.meanHeightM, max_height_m: s.maxHeightM,
  canopy_cover: s.canopyCover, biomass_kg: s.biomassKg, biomass_mg_per_ha: s.biomassMgPerHa,
  biomass_trees_missing: s.biomassMissing, biomass_trees_beyond_equation_range: s.biomassExtrapolated,
  dbh_histogram: s.dbhHistogram, height_histogram: s.heightHistogram,
});

function outputs(inp: { trees: never[]; stem_curve: never[]; stand: Record<string, number>; qsm_records: never[]; edits: TreeEdits; scan_name: string }) {
  const vols: Record<number, number> = {};
  for (const r of inp.qsm_records as { success: boolean; metrics: { total_woody_volume_m3: number } | null; tree_id: number }[]) {
    if (r.success && r.metrics) vols[r.tree_id] = r.metrics.total_woody_volume_m3;
  }
  const measured = { plotAreaM2: inp.stand.plot_area_m2 ?? null, crownUnionAreaM2: inp.stand.crown_union_area_m2 ?? null };
  const stand: Record<string, unknown> = {};
  for (const [name, s] of Object.entries(SETTINGS)) {
    const sum = summarizeStand(inp.trees, inp.edits, s, measured, vols);
    stand[name] = { summary: snake(sum), csv: buildStandCsv(inp.scan_name, sum, s) };
  }
  // The tree list as the app exports it with a biomass method chosen.
  const s = SETTINGS.chave_entered_area;
  const inStand = new Set(standTrees(inp.trees, inp.edits, s).map((t: { tree_id: number }) => t.tree_id));
  const biomass: Record<number, number | null> = {};
  for (const t of inp.trees as { tree_id: number }[]) {
    biomass[t.tree_id] = inStand.has(t.tree_id)
      ? treeBiomassKg(t as never, s.biomassMethod, s.woodDensity, vols[t.tree_id], s.jenkinsGroup) : null;
  }
  return {
    stand,
    tree_list_csv: buildTreeListCsv(inp.scan_name, inp.trees, inp.edits,
      { qsmVolumes: vols, biomassKg: biomass, biomassMethod: s.biomassMethod }),
    tree_list_plain_csv: buildTreeListCsv(inp.scan_name, inp.trees, {}),
    stem_curve_csv: buildStemCurveCsv(inp.scan_name, inp.stem_curve),
    tree_qsm_csv: buildTreeQsmCsv(inp.scan_name, inp.qsm_records),
  };
}

describe('tree inventory contract', () => {
  it('computes exactly the contract summaries and files', () => {
    const doc = JSON.parse(readFileSync(CONTRACT, 'utf8'));
    const out = JSON.parse(JSON.stringify(outputs(doc.input)));
    if (process.env.PHYTOGRAPH_WRITE_TREE_INVENTORY_CONTRACT === '1' || !doc.outputs) {
      writeFileSync(CONTRACT, JSON.stringify({
        _comment: 'A backend tree inventory + batch QSM of forest-plot.xyz (with edits and one failed QSM record), and what the Tree Inventory window computes and exports for it (standSummary.ts, treeInventory.ts), summaries in the snake_case shape of the Python client\'s Inventory.stand_summary(). Generated and asserted by src/renderer/lib/treeInventoryContract.test.ts; asserted by python/tests/test_tree_inventory_contract.py.',
        settings: SETTINGS,
        input: doc.input,
        outputs: out,
      }, null, 1) + '\n');
    }
    expect(out).toEqual(JSON.parse(readFileSync(CONTRACT, 'utf8')).outputs);
  });
});
