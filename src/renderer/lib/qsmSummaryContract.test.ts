// The QSM results window's numbers (qsmDistributions.ts) pinned as a contract
// shared with the Python client's port (python/phytograph/_qsm_summary.py,
// asserted by python/tests/test_qsm_summary_contract.py). The input is a real
// backend QSM of tests/e2e/fixtures/tree.xyz (with one fit nulled out); this
// side computes the outputs, in the snake_case shape QSM.summary() returns.
//
// To regenerate after an intended change to qsmDistributions.ts:
//   PHYTOGRAPH_WRITE_QSM_SUMMARY_CONTRACT=1 npx vitest run src/renderer/lib/qsmSummaryContract.test.ts
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  branchAngleHistogram, branchAngles, diameterAtHeight, heightProfile, madHistogram,
  perShootRows, qaSummary, surfCovHistogram, taperProfile, type CountHistogram,
} from './qsmDistributions';
import type { QSMCylinder, QSMShoot } from '../utils/backendApi';

const CONTRACT = join(__dirname, '..', '..', 'shared', 'qsmSummary.contract.json');

const hist = (h: CountHistogram) => ({
  bin_centers: h.binCenters, bin_width: h.binWidth, counts: h.counts,
  total: h.total, excluded: h.excluded,
});
// JSON has no NaN; the app shows NaN as "—". Both sides write it as null.
const num = (x: number) => (Number.isFinite(x) ? x : null);

function summary(cyls: QSMCylinder[], shoots: QSMShoot[]) {
  const qa = qaSummary(cyls);
  return {
    coverage: {
      vol_median_surf_cov: num(qa.volMedianSurfCov),
      vol_mean_trust: qa.volMeanTrust,
      well_covered_vol_frac: qa.wellCoveredVolFrac,
      vol_median_mad_mm: num(qa.volMedianMadMm),
      low_coverage_vol_frac: qa.lowCoverageVolFrac,
      metric_coverage_frac: qa.metricCoverageFrac,
      grade: qa.grade,
    },
    dbh_mm: diameterAtHeight(cyls, 1.3),
    breast_height_m: 1.3,
    taper: taperProfile(cyls).map((p) => ({
      height_m: p.heightM, diameter_mm: p.diameterMm, low_coverage: p.lowCoverage,
    })),
    branch_angles_deg: branchAngles(cyls, shoots),
    branch_angle_histogram: hist(branchAngleHistogram(cyls, shoots)),
    height_profile: heightProfile(cyls).map((b) => ({
      height_lo_m: b.heightLo, height_hi_m: b.heightHi, height_mid_m: b.heightMid,
      volume_m3: b.volM3, length_m: b.lengthM,
    })),
    surf_cov_histogram: hist(surfCovHistogram(cyls)),
    mad_histogram: hist(madHistogram(cyls)),
    shoots: perShootRows(cyls, shoots).map((r) => ({
      shoot_id: r.shootId, rank: r.rank, length_m: r.lengthM,
      base_diameter_mm: r.baseDiameterMm, branch_angle_deg: r.branchAngleDeg,
      child_count: r.childCount, surf_cov: r.surfCov, low_coverage: r.lowCoverage,
    })),
  };
}

describe('QSM results-window summary contract', () => {
  it('computes exactly the contract numbers', () => {
    const doc = JSON.parse(readFileSync(CONTRACT, 'utf8'));
    const out = summary(doc.input.cylinders, doc.input.shoots);
    if (process.env.PHYTOGRAPH_WRITE_QSM_SUMMARY_CONTRACT === '1' || !doc.output) {
      writeFileSync(CONTRACT, JSON.stringify({
        _comment: 'A backend QSM of tests/e2e/fixtures/tree.xyz (one fit nulled) and what the QSM results window computes from it (qsmDistributions.ts), in the snake_case shape of the Python client\'s QSM.summary(). Generated and asserted by src/renderer/lib/qsmSummaryContract.test.ts; asserted by python/tests/test_qsm_summary_contract.py.',
        input: doc.input,
        output: JSON.parse(JSON.stringify(out)),
      }, null, 1) + '\n');
    }
    const pinned = JSON.parse(readFileSync(CONTRACT, 'utf8')).output;
    expect(JSON.parse(JSON.stringify(out))).toEqual(pinned);
  });
});
