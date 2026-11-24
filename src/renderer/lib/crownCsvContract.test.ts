// The crown table (crownExport.ts) pinned as a contract shared with the Python
// client's port (python/phytograph/_crowns.py, asserted by
// python/tests/test_crown_csv_contract.py). Input: real backend crowns of
// forest-plot.xyz (ellipsoid, alpha, cone; two scan names, one needing CSV
// quoting), the alpha crowns' mesh files named as the export names them.
//
// To regenerate: PHYTOGRAPH_WRITE_CROWN_CSV_CONTRACT=1 npx vitest run src/renderer/lib/crownCsvContract.test.ts
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { buildCrownCsv, crownMeshFileName, type CrownCsvRow } from './crownExport';

const CONTRACT = join(__dirname, '..', '..', 'shared', 'crownCsv.contract.json');

describe('crown CSV contract', () => {
  it('writes exactly the contract table and mesh file names', () => {
    const doc = JSON.parse(readFileSync(CONTRACT, 'utf8'));
    const inp = doc.input;
    const used = new Set<string>();
    const rows: CrownCsvRow[] = inp.rows.map((r: { scan_name: string; crown: CrownCsvRow['crown'] }) => ({
      scanName: r.scan_name, crown: r.crown,
      ...(r.crown.shape === 'alpha'
        ? { meshFile: crownMeshFileName(inp.base, r.scan_name, r.crown.tree_instance_id, inp.mesh_format, used) }
        : {}),
    }));
    const out = { csv: buildCrownCsv(rows, inp.strictness), mesh_files: rows.map(r => r.meshFile ?? null) };
    if (process.env.PHYTOGRAPH_WRITE_CROWN_CSV_CONTRACT === '1' || !doc.outputs) {
      writeFileSync(CONTRACT, JSON.stringify({
        _comment: 'Backend crowns of forest-plot.xyz and the exact crown CSV + alpha mesh file names the app writes (crownExport.ts). Generated and asserted by src/renderer/lib/crownCsvContract.test.ts; asserted by python/tests/test_crown_csv_contract.py.',
        input: inp, outputs: out,
      }, null, 1) + '\n');
    }
    expect(out).toEqual(JSON.parse(readFileSync(CONTRACT, 'utf8')).outputs);
  });
});
