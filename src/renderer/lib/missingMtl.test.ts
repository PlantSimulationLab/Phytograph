import { describe, expect, it } from 'vitest';
import { missingMtlMessage } from './missingMtl';

describe('missingMtlMessage', () => {
  it('names each OBJ and the material files it could not find', () => {
    const msg = missingMtlMessage([
      { fileName: 'a.obj', missingMtl: ['a.mtl'] },
      { fileName: 'b.obj', missingMtl: ['b1.mtl', 'b2.mtl'] },
    ]);
    expect(msg).toContain('a.obj uses a.mtl, which was not found.');
    expect(msg).toContain('b.obj uses b1.mtl, b2.mtl, which was not found.');
    expect(msg).toContain('same folder as the .obj');
  });
});
