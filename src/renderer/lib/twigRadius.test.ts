import { describe, it, expect } from 'vitest';
import {
  DEFAULT_TWIG_RADIUS_MM, TWIG_RADIUS_PRESETS, TWIG_RADIUS_MIN_MM, TWIG_RADIUS_MAX_MM, twigRadiusPreset,
} from './twigRadius';

describe('twig radius presets', () => {
  it('every value is one the slider can hold, and lies in its own measured range', () => {
    // The slider used to stop at 1 mm, so larch (0.59 mm) could not be set at all.
    for (const p of TWIG_RADIUS_PRESETS) {
      expect(p.radiusMm, p.genus).toBeGreaterThanOrEqual(TWIG_RADIUS_MIN_MM);
      expect(p.radiusMm, p.genus).toBeLessThanOrEqual(TWIG_RADIUS_MAX_MM);
      expect(p.radiusMm, p.genus).toBeGreaterThan(p.minMm);
      expect(p.radiusMm, p.genus).toBeLessThan(p.maxMm);
      expect(p.n, p.genus).toBeGreaterThan(0);
    }
  });

  it('is alphabetical with no genus twice, as the menu lists it', () => {
    const names = TWIG_RADIUS_PRESETS.map(p => p.genus);
    expect(names).toEqual([...new Set(names)].sort());
  });

  it('starts at the average over the genera', () => {
    const mean = TWIG_RADIUS_PRESETS.reduce((s, p) => s + p.radiusMm, 0) / TWIG_RADIUS_PRESETS.length;
    expect(Math.abs(DEFAULT_TWIG_RADIUS_MM - mean)).toBeLessThan(0.05);
  });

  it('looks a genus up, in millimeters of RADIUS', () => {
    expect(twigRadiusPreset('Juglans')?.radiusMm).toBe(2.54);
    expect(twigRadiusPreset('Larix')?.radiusMm).toBe(0.59);
    expect(twigRadiusPreset('')).toBeUndefined();
  });
});
