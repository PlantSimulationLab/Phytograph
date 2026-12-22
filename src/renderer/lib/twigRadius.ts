// Twig radius presets for Build QSM.
//
// The twig radius is the radius a QSM's taper ends at in the finest twigs. The
// scan cannot measure it, and it sets most of the fine-wood volume, so the user
// has to bring a value. These are measured genus averages.
//
// Source: the `twigs` database of rTwig (A. Morales & D. W. MacFarlane,
// github.com/aidanmorales/rTwig, commit 59f4008, 2026-03-05), "Genus spp." rows;
// method in Forestry 98(3):394-409, doi:10.1093/forestry/cpae046. Three tropical
// mangrove/shrub genera are left out. `n` = twigs measured, min-max their range.

export interface TwigRadiusPreset {
  genus: string;
  common: string;
  radiusMm: number;
  n: number;
  minMm: number;
  maxMm: number;
}

const row = (genus: string, common: string, radiusMm: number, n: number, minMm: number, maxMm: number):
  TwigRadiusPreset => ({ genus, common, radiusMm, n, minMm, maxMm });

export const TWIG_RADIUS_PRESETS: readonly TwigRadiusPreset[] = [
  row('Abies', 'fir', 1.43, 21, 0.89, 1.90),
  row('Acer', 'maple', 1.24, 124, 0.72, 2.03),
  row('Aesculus', 'buckeye, horse chestnut', 2.96, 14, 2.29, 4.44),
  row('Betula', 'birch', 0.85, 30, 0.51, 1.52),
  row('Carpinus', 'hornbeam', 0.63, 40, 0.43, 0.87),
  row('Carya', 'hickory, pecan', 1.81, 47, 1.02, 3.17),
  row('Castanea', 'chestnut', 1.25, 12, 1.02, 1.52),
  row('Cercis', 'redbud', 1.52, 18, 0.89, 2.29),
  row('Cladrastis', 'yellowwood', 1.44, 12, 1.14, 1.78),
  row('Cornus', 'dogwood', 0.84, 56, 0.63, 1.52),
  row('Crataegus', 'hawthorn', 1.07, 7, 0.89, 1.52),
  row('Fagus', 'beech', 0.92, 80, 0.38, 1.78),
  row('Fraxinus', 'ash', 2.24, 110, 0.71, 4.44),
  row('Ginkgo', 'ginkgo', 1.93, 30, 1.40, 2.29),
  row('Gleditsia', 'honey locust', 1.35, 30, 0.89, 1.78),
  row('Gymnocladus', 'Kentucky coffeetree', 4.23, 30, 2.79, 6.60),
  row('Juglans', 'walnut', 2.54, 35, 1.78, 3.56),
  row('Koelreuteria', 'golden rain tree', 2.05, 20, 1.41, 2.86),
  row('Larix', 'larch', 0.59, 30, 0.38, 1.02),
  row('Liquidambar', 'sweetgum', 2.49, 10, 1.78, 3.56),
  row('Liriodendron', 'tulip tree', 1.67, 40, 0.89, 2.29),
  row('Magnolia', 'magnolia', 1.93, 5, 1.78, 2.03),
  row('Malus', 'apple', 1.35, 30, 0.76, 2.03),
  row('Metasequoia', 'dawn redwood', 0.74, 30, 0.38, 1.27),
  row('Nyssa', 'tupelo', 1.31, 6, 1.14, 1.40),
  row('Ostrya', 'hophornbeam', 0.54, 30, 0.38, 0.76),
  row('Phellodendron', 'cork tree', 2.29, 6, 1.90, 3.17),
  row('Picea', 'spruce', 1.35, 67, 0.64, 2.41),
  row('Pinus', 'pine', 3.01, 34, 1.27, 4.95),
  row('Platanus', 'sycamore, plane', 1.44, 60, 0.76, 2.67),
  row('Populus', 'poplar, cottonwood', 1.21, 30, 0.89, 1.52),
  row('Prunus', 'cherry, plum', 0.74, 71, 0.51, 1.29),
  row('Quercus', 'oak', 1.46, 223, 0.76, 2.79),
  row('Thuja', 'arborvitae', 0.86, 30, 0.64, 1.14),
  row('Tilia', 'linden', 1.32, 30, 1.02, 1.78),
  row('Tsuga', 'hemlock', 0.50, 30, 0.25, 0.76),
  row('Ulmus', 'elm', 1.03, 57, 0.51, 1.90),
];

/** The value a build uses when the user sets nothing: the average over the genera
 *  above, rounded. A copy of qsm/radius.py's DEFAULT_TWIG_RADIUS, pinned together
 *  by backend-api/tests/qsm/test_qsm_radius.py. */
export const DEFAULT_TWIG_RADIUS_MM = 1.5;

/** Slider range. The floor must reach the thinnest preset. */
export const TWIG_RADIUS_MIN_MM = 0.5;
export const TWIG_RADIUS_MAX_MM = 15;

export function twigRadiusPreset(genus: string): TwigRadiusPreset | undefined {
  return TWIG_RADIUS_PRESETS.find(p => p.genus === genus);
}
