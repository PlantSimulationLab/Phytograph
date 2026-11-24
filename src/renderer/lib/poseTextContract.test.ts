// Text trajectory parsing (parsePoseStreamCsv) pinned as a contract shared with
// the Python client's Trajectory.from_text (python/phytograph/results.py,
// asserted by python/tests/test_pose_text_contract.py): each input text and
// either the poses this side parses or the error it raises.
//
// To regenerate after an intended change to poseStream.ts:
//   PHYTOGRAPH_WRITE_POSE_TEXT_CONTRACT=1 npx vitest run src/renderer/lib/poseTextContract.test.ts
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { parsePoseStreamCsv } from './poseStream';

const CONTRACT = join(__dirname, '..', '..', 'shared', 'poseText.contract.json');
const FIXTURES = join(__dirname, '..', '..', '..', 'tests', 'e2e', 'fixtures', 'moving-scan');

const CASES: { name: string; text: string; euler_in_degrees?: boolean }[] = [
  { name: 'quaternion rows, comma separated', text: '0,1,2,3,0,0,0,1\n0.5,1.5,2,3,0,0,0.2,0.98\n' },
  { name: 'quaternion rows, off-unit (normalized)', text: '0 0 0 0 0 0 0 2\n1 1 0 0 0 0 1 1\n' },
  { name: 'euler radians, comments', text: '# t x y z roll pitch yaw\n// a comment\n0 0 0 0 0.1 0.2 0.3\n1 1 0 0 -0.1 0 3.0\n' },
  { name: 'euler degrees, detected', text: '0 0 0 0 10 20 300\n1 1 0 0 0 0 90\n' },
  { name: 'euler degrees, forced', text: '0 0 0 0 1 2 3\n', euler_in_degrees: true },
  { name: 'HELIOS++ header, position first', text: 'Easting Northing Height Time Roll Pitch Yaw\n500000 4200000 100 5 0 0 90\n500001 4200000 100 6 0 0 90\n' },
  { name: 'unit-bracketed header', text: 'Time [s], X [m], Y [m], Z [m], qx, qy, qz, qw\n0, 0, 0, 0, 0, 0, 0, 1\n' },
  { name: 'a single pose', text: '7 1 2 3 0 0 0 1\n' },
  { name: 'times not increasing', text: '0 0 0 0 0 0 0 1\n0 1 0 0 0 0 0 1\n' },
  { name: 'wrong width', text: '0 0 0 0 0 0\n' },
  { name: 'ragged rows', text: '0 0 0 0 0 0 0 1\n1 0 0 0 0 0 0\n' },
  { name: 'non-numeric value', text: '0 0 0 0 0 0 0 1\n1 0 0 x 0 0 0 1\n' },
  { name: 'no data', text: '# only a comment\n' },
  { name: 'fixture livox_stationary.csv', text: readFileSync(join(FIXTURES, 'livox_stationary.csv'), 'utf8') },
  { name: 'fixture low_pass.csv', text: readFileSync(join(FIXTURES, 'low_pass.csv'), 'utf8') },
];

function outputs() {
  return CASES.map((c) => {
    try {
      const s = parsePoseStreamCsv(c.text, c.euler_in_degrees === undefined ? {} : { eulerInDegrees: c.euler_in_degrees });
      return { poses: s.poses };
    } catch (e) {
      return { error: (e as Error).message };
    }
  });
}

describe('text trajectory contract', () => {
  it('parses exactly the contract poses', () => {
    const out = JSON.parse(JSON.stringify(outputs()));
    if (process.env.PHYTOGRAPH_WRITE_POSE_TEXT_CONTRACT === '1' || !existsSync(CONTRACT)) {
      writeFileSync(CONTRACT, JSON.stringify({
        _comment: 'Text trajectories and what parsePoseStreamCsv (src/renderer/lib/poseStream.ts) makes of each: poses, or the error message. Generated and asserted by src/renderer/lib/poseTextContract.test.ts; asserted by python/tests/test_pose_text_contract.py (Trajectory.from_text).',
        cases: CASES.map((c, i) => ({ ...c, expected: out[i] })),
      }, null, 1) + '\n');
    }
    const doc = JSON.parse(readFileSync(CONTRACT, 'utf8'));
    expect(doc.cases.map((c: { expected: unknown }) => c.expected)).toEqual(out);
  });
});
