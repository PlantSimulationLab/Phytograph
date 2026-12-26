import { describe, expect, it } from 'vitest';
import * as THREE from 'three';
import type { PointCloudOctree } from 'potree-core';
import { applyOctreePose } from './octreePose';

describe('applyOctreePose', () => {
  const base = new THREE.Vector3(10, 20, 30);
  const at = (o: THREE.Object3D) => new THREE.Vector3(1, 0, 0).applyMatrix4(o.matrix).toArray();

  it('leaves nothing of an earlier rotation behind', () => {
    const o = new THREE.Object3D();
    const pco = o as unknown as PointCloudOctree;
    applyOctreePose(pco, base, null, { x: 0, y: 0, z: 90 }, { x: 0, y: 0, z: 0 });
    expect(at(o)[0]).toBeCloseTo(-20, 9);
    applyOctreePose(pco, base, { x: 0, y: 0, z: 5 }, { x: 0, y: 0, z: 0 }, null);
    expect(at(o)).toEqual([11, 20, 35]);

    // The same after an affine pose, which also leaves a scale.
    applyOctreePose(pco, base, null, null, null, null,
      new THREE.Matrix4().makeRotationZ(1).scale(new THREE.Vector3(2, 2, 2)));
    applyOctreePose(pco, base);
    expect(at(o)).toEqual([11, 20, 30]);
  });
});
