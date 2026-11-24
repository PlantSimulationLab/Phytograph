// The QSM tube mesh exports (OBJ bundle, PLY) pinned as a contract shared with
// the Python client's port (python/phytograph/_qsm_mesh.py, asserted by
// python/tests/test_qsm_mesh_contract.py). This side must produce the document
// EXACTLY; Python matches its structure exactly and its numbers to rounding,
// because the two languages' cos/sin/acos may differ in the last bit.
//
// To regenerate after an intended change to qsmTube.ts / qsmExport.ts:
//   PHYTOGRAPH_WRITE_QSM_MESH_CONTRACT=1 npx vitest run src/renderer/lib/qsmMeshContract.test.ts
// then run the Python test and commit both.
import { readFileSync, writeFileSync, existsSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { serializeQsm } from './qsmExport';
import { plantResponseToMeshData } from './plantMeshData';
import type { QSMEntry } from './pointCloudTypes';

const CONTRACT = join(__dirname, '..', '..', 'shared', 'qsmMesh.contract.json');

// A few bytes behind each image's magic number: enough for the exporter's
// format sniffing, which is all it looks at.
const PNG_B64 = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3, 4]).toString('base64');
const JPG_B64 = Buffer.from([0xff, 0xd8, 0xff, 0xe0, 9, 8, 7, 6]).toString('base64');

const cyl = (cyl_id: number, parent_id: number, shoot_id: number, rank: number,
  start: number[], end: number[], radius: number) =>
  ({ cyl_id, parent_id, shoot_id, rank, start, end, radius, surf_cov: null, mad: null });

const INPUT = {
  qsm: {
    cylinders: [
      cyl(0, -1, 0, 0, [14.2, -14.0, -12.7], [14.2, -14.0, -12.2], 0.05),
      // drifted joint: starts 1 mm off the previous cylinder's end
      cyl(1, 0, 0, 0, [14.201, -14.0, -12.2], [14.25, -14.0, -11.7], 0.04),
      cyl(2, 1, 0, 0, [14.25, -14.0, -11.7], [14.25, -14.0, -11.7], 0.03), // zero length
      cyl(3, 2, 0, 0, [14.25, -14.0, -11.7], [14.3, -13.98, -11.3], 0.025),
      cyl(4, 1, 1, 1, [14.23, -14.0, -11.95], [14.5, -13.9, -11.8], 0.02),
      cyl(5, 4, 1, 1, [14.5, -13.9, -11.8], [14.7, -13.7, -11.85], 0.012),
      cyl(6, 5, 1, 1, [14.7, -13.7, -11.85], [14.5, -13.9, -11.8], 0.01),  // 180-degree reversal
      cyl(7, 4, 2, 2, [14.5, -13.9, -11.8], [14.5, -13.9, -11.5], 0.006), // vertical
      cyl(8, 3, 3, 7, [14.3, -13.98, -11.3], [14.35, -13.9, -11.1], 0.004), // past the palette
    ],
    shoots: [
      { shoot_id: 0, rank: 0, cylinder_ids: [0, 1, 2, 3], parent_shoot_id: -1, parent_cyl_id: -1, child_shoot_ids: [1, 3] },
      { shoot_id: 1, rank: 1, cylinder_ids: [4, 5, 6], parent_shoot_id: 0, parent_cyl_id: 1, child_shoot_ids: [2] },
      { shoot_id: 2, rank: 2, cylinder_ids: [7], parent_shoot_id: 1, parent_cyl_id: 4, child_shoot_ids: [] },
      { shoot_id: 3, rank: 7, cylinder_ids: [8], parent_shoot_id: 0, parent_cyl_id: 3, child_shoot_ids: [] },
      { shoot_id: 9, rank: 1, cylinder_ids: [99], parent_shoot_id: 0, parent_cyl_id: 3, child_shoot_ids: [] },
    ],
  },
  // The /api/qsm/leaves response shape. Two quads; a textured material with no
  // color (so its Kd is the mean vertex color), a material whose name collides
  // with a tube material (rank_0), overlapping groups (first claim wins) and
  // one triangle no group claims (leaf_default).
  leaves: {
    success: true,
    vertices: [[14.3, -13.98, -11.3], [14.36, -13.98, -11.3], [14.36, -13.98, -11.22], [14.3, -13.98, -11.22],
      [14.5, -13.9, -11.5], [14.5, -13.84, -11.5], [14.5, -13.84, -11.42], [14.5, -13.9, -11.42]],
    indices: [[0, 1, 2], [0, 2, 3], [4, 5, 6], [4, 6, 7]],
    normals: [[0, 1, 0], [0, 1, 0], [0, 1, 0], [0, 1, 0], [1, 0, 0], [1, 0, 0], [1, 0, 0], [1, 0, 0]],
    colors: [[0.1, 0.4, 0.05], [0.1, 0.4, 0.05], [0.1, 0.4, 0.05], [0.1, 0.4, 0.05],
      [0.2, 0.5, 0.1], [0.2, 0.5, 0.1], [0.2, 0.5, 0.1], [0.2, 0.5, 0.1]],
    uv_coordinates: [[0, 1], [1, 1], [1, 0], [0, 0], [0, 1], [1, 1], [1, 0], [0, 0]],
    materials: [
      { name: 'leaf mat', color: null, texture_name: 'AlmondLeaf.png', has_alpha: true },
      { name: 'rank_0', color: [0.2, 0.5, 0.1], texture_name: null, has_alpha: false },
    ],
    material_groups: [
      { material_name: 'leaf mat', triangle_indices: [0, 1, 2] },
      { material_name: 'rank_0', triangle_indices: [2] },
    ],
    textures: { 'AlmondLeaf.png': PNG_B64 },
    vertex_count: 8,
    triangle_count: 4,
    leaf_count: 2,
  },
  bark_b64: JPG_B64,
};

type File = { name: string; text?: string; bytes_b64?: string };

function files(list: { name: string; text?: string; bytes?: Uint8Array }[]): File[] {
  return list.map((f) => (f.bytes
    ? { name: f.name, bytes_b64: Buffer.from(f.bytes).toString('base64') }
    : { name: f.name, text: f.text }));
}

function outputs() {
  const base = INPUT.qsm as unknown as QSMEntry;
  const { data, plantMaterials } = plantResponseToMeshData(INPUT.leaves as never);
  const leafy = { ...base, leaves: { data, plantMaterials, leafCount: 2 } } as unknown as QSMEntry;
  const bark = { data: INPUT.bark_b64, mime: 'image/jpeg' };
  return {
    obj_rank: files(serializeQsm(base, 'obj', { baseName: 'tree' })),
    obj_shoot: files(serializeQsm(base, 'obj', { baseName: 'tree', colorMode: 'shoot' })),
    obj_color: files(serializeQsm(base, 'obj', { baseName: 'my tree', colorMode: 'color', solidColor: '#336699' })),
    obj_texture: files(serializeQsm(base, 'obj', { baseName: 'tree', colorMode: 'texture', barkTexture: bark, textureTileSize: 0.3 })),
    obj_leaves: files(serializeQsm(leafy, 'obj', { baseName: 'tree' })),
    ply: files(serializeQsm(base, 'ply', { baseName: 'tree' })),
  };
}

describe('QSM tube mesh contract', () => {
  it('writes exactly the contract files', () => {
    const out = outputs();
    if (process.env.PHYTOGRAPH_WRITE_QSM_MESH_CONTRACT === '1' || !existsSync(CONTRACT)) {
      writeFileSync(CONTRACT, JSON.stringify({
        _comment: 'One QSM (+ leaves, + a bark image) and the exact files File > Export QSM writes for it as OBJ (each color mode) and PLY. Generated and asserted by src/renderer/lib/qsmMeshContract.test.ts; python/tests/test_qsm_mesh_contract.py holds the Python port to it (structure exact, numbers to rounding).',
        input: INPUT,
        outputs: out,
      }, null, 1) + '\n');
    }
    const doc = JSON.parse(readFileSync(CONTRACT, 'utf8'));
    expect(doc.input).toEqual(INPUT);
    expect(out).toEqual(doc.outputs);
  });
});
