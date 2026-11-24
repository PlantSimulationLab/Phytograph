// The leaf angle distribution analysis (leafAngleDistribution.ts) pinned as a
// contract shared with the Python client's port (python/phytograph/_leaf_angles.py,
// asserted by python/tests/test_leaf_angles_contract.py). The input is a small
// synthetic mesh built by a seeded generator, vertices on a 1/256 m lattice so a
// Float32Array holds them exactly: three cells plus triangles outside the grid,
// two scans plus a scan id with no origin, a degenerate sliver and a horizontal
// face (no azimuth). This side computes the outputs in Mesh.leaf_angles()'s shape.
//
// To regenerate after an intended change to leafAngleDistribution.ts:
//   PHYTOGRAPH_WRITE_LEAF_ANGLES_CONTRACT=1 npx vitest run src/renderer/lib/leafAnglesContract.test.ts
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  computeCellDistributions, fitBeta, fitDeWit, meshCellIds, type Histogram,
} from './leafAngleDistribution';
import type { MeshData } from './pointCloudTypes';

const CONTRACT = join(__dirname, '..', '..', 'shared', 'leafAngles.contract.json');
const OUTSIDE = 0xffffffff;

function makeInput() {
  let state = 20261124;
  const rand = () => { state = (state * 1103515245 + 12345) % 2147483648; return state / 2147483648; };
  const q = (x: number) => Math.round(x * 256) / 256;
  const vertices: number[] = [];
  const indices: number[] = [];
  const cellIds: number[] = [];
  const scanIds: number[] = [];
  const cells = [0, 1, 5, OUTSIDE];
  for (let t = 0; t < 60; t++) {
    const cx = rand() * 2, cy = rand() * 2, cz = rand() * 2;
    for (let k = 0; k < 3; k++) {
      vertices.push(q(cx + (rand() - 0.5) * 0.2), q(cy + (rand() - 0.5) * 0.2), q(cz + (rand() - 0.5) * 0.2));
    }
    indices.push(t * 3, t * 3 + 1, t * 3 + 2);
    cellIds.push(cells[t % 4]);
    scanIds.push(t % 7 === 6 ? 9 : t % 2);   // 9: a scan with no origin
  }
  // A degenerate sliver (three collinear points) and a horizontal face.
  let base = vertices.length / 3;
  vertices.push(1, 1, 1, 1.5, 1.5, 1.5, 2, 2, 2);
  indices.push(base, base + 1, base + 2); cellIds.push(0); scanIds.push(0);
  base = vertices.length / 3;
  vertices.push(0.5, 0.5, 1, 0.75, 0.5, 1, 0.5, 0.75, 1);
  indices.push(base, base + 1, base + 2); cellIds.push(1); scanIds.push(1);
  return {
    vertices, indices, triangle_cell_ids: cellIds, triangle_scan_ids: scanIds,
    scan_origins: [-5, 0, 1.5, 6, 4, 2],
  };
}

const INPUT = makeInput();

function meshData(withScans: boolean): MeshData {
  return {
    vertices: new Float32Array(INPUT.vertices),
    indices: new Uint32Array(INPUT.indices),
    vertexCount: INPUT.vertices.length / 3,
    triangleCount: INPUT.indices.length / 3,
    triangleCellIds: new Uint32Array(INPUT.triangle_cell_ids),
    ...(withScans ? {
      triangleScanIds: new Uint32Array(INPUT.triangle_scan_ids),
      scanOrigins: new Float32Array(INPUT.scan_origins),
    } : {}),
  } as unknown as MeshData;
}

const hist = (h: Histogram) => ({
  bin_centers: h.binCenters, bin_width: h.binWidth, density: h.density, total_area: h.totalArea,
});

function dist(d: { inclPdf: Histogram; azHist: Histogram; gtheta: number | null }) {
  const dw = fitDeWit(d.inclPdf);
  const b = fitBeta(d.inclPdf);
  return {
    inclination: hist(d.inclPdf),
    azimuth: hist(d.azHist),
    gtheta: d.gtheta,
    de_wit: dw ? { best: dw.best, scores: dw.scores } : null,
    beta: b ? { nu: b.nu, mu: b.mu, mean_inclination_deg: b.meanIncl, sse: b.sse, r2: b.r2 } : null,
  };
}

function outputs() {
  const out: Record<string, unknown> = {};
  for (const [label, withScans] of [['with_scans', true], ['nadir', false]] as const) {
    const data = meshData(withScans);
    const whole = computeCellDistributions(data, [-1], 18, 36).get(-1)!;
    const ids = meshCellIds(data);
    const perCell = computeCellDistributions(data, ids, 18, 36);
    out[label] = {
      whole: dist(whole),
      by_cell: Object.fromEntries(ids.map(id => [String(id), dist(perCell.get(id)!)])),
    };
  }
  return out;
}

describe('leaf angle distribution contract', () => {
  it('computes exactly the contract numbers', () => {
    const out = JSON.parse(JSON.stringify(outputs()));
    if (process.env.PHYTOGRAPH_WRITE_LEAF_ANGLES_CONTRACT === '1' || !existsSync(CONTRACT)) {
      writeFileSync(CONTRACT, JSON.stringify({
        _comment: 'A synthetic leaf mesh and what the Leaf Angle Distribution window computes for it (leafAngleDistribution.ts): whole mesh and per cell, with scan provenance and without (nadir), in the shape of the Python client\'s Mesh.leaf_angles(). Generated and asserted by src/renderer/lib/leafAnglesContract.test.ts; asserted by python/tests/test_leaf_angles_contract.py.',
        input: INPUT,
        outputs: out,
      }, null, 1) + '\n');
    }
    const doc = JSON.parse(readFileSync(CONTRACT, 'utf8'));
    expect(doc.input).toEqual(INPUT);
    expect(out).toEqual(doc.outputs);
  });
});
