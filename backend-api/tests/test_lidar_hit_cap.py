"""Clouds past Helios's 100 M default hit cap (issue #11).

A leaf-area run over 16 real scans needed 110.5 M beams and failed on a limit nobody had
chosen. The cap now follows the machine's RAM, a run that cannot fit is refused with the
scan responsible, and the default cap must not come back through a new call site.
"""
import gc
import os
import re
import weakref

import numpy as np
import pytest

import main

_XYZ = os.path.join(os.path.dirname(__file__), "fixtures", "lad-leafcube", "leafcube.xyz")
needs_fixture = pytest.mark.skipif(not os.path.isfile(_XYZ), reason="lad-leafcube fixture not present")
GiB = 2**30

# Issue #11: total beams, and the one scan whose scanner stood in the grid.
REPORTED, REPORTED_LARGEST = 110_506_889, 68_626_008


def _request(center=(0, 0, 0.5), size=(1, 1, 1), n=(2, 2, 2), label=None):
    return main.LADComputeRequest(
        scans=[main.HeliosScanEntry(
            file_path=_XYZ, ascii_format="x y z is_miss", origin=[-5.0, 0.0, 0.5], label=label,
            n_theta=2600, n_phi=5200, theta_min=0, theta_max=180, phi_min=0, phi_max=360,
            return_type="single")],
        grid=main.HeliosGrid(center=list(center), size=list(size), nx=n[0], ny=n[1], nz=n[2]),
        lmax=0.04, max_aspect_ratio=10, min_voxel_hits=1)


def _cells(result):
    assert result["success"] is True, result.get("error")
    return {tuple(round(v, 6) for v in c["center"]): c for c in result["cells"]}


@pytest.fixture
def tiny_native_cap(monkeypatch):
    """Every native cloud starts out capped at 100 hits, as if each of these small clouds
    were past the real default."""
    from pyhelios import LiDARCloud
    real = LiDARCloud.__init__

    def init(self, *a, **k):
        real(self, *a, **k)
        self.setMaxHitPoints(100)
    monkeypatch.setattr(LiDARCloud, "__init__", init)
    return LiDARCloud


@needs_fixture
def test_lad_runs_past_the_native_cap(tiny_native_cap):
    cloud = tiny_native_cap()
    with pytest.raises(Exception, match="exceeding the limit"):
        cloud.reserveHitPoints(101)     # the failure in the report
    assert len(_cells(main._do_lad_computation(_request()))) == 8


def test_triangulation_loads_past_the_native_cap(tiny_native_cap, tmp_path):
    xyz = np.random.default_rng(0).uniform(-0.5, 0.5, (500, 3))
    cloud = tiny_native_cap()
    main._load_triangulation_scan(
        cloud, str(tmp_path), {"origin": [-5, 0, 0], "n_theta": 50, "n_phi": 50, "theta_min": 0,
                               "theta_max": 180, "phi_min": 0, "phi_max": 360,
                               "arrays": {"xyz": xyz, "labels": [], "vals": None}},
        [0, 0, 0], [1, 1, 1], 1, 1, 1, "scan.xml")
    assert cloud.getHitCount() == 500


def test_every_native_cloud_fed_hits_has_its_cap_raised():
    src = open(main.__file__, encoding="utf-8").read()
    assert len(re.findall(r"\.reserveHitPoints\(", src)) == 1, "reserve through _reserve_hits"
    # The synthetic scan is the exception: it streams, and never holds more than a chunk.
    # LAD streams too, and reserves in _StoredBeams when that is switched off. The XML
    # bundle's cloud holds scan geometry only: its points are written without Helios.
    for m in re.finditer(r"^( *)cloud = LiDARCloud\(\)$", src, re.M):
        body = re.split(r"\n(?:async )?def ", src[m.end():], maxsplit=1)[0]
        assert re.search(r"_raise_hit_cap\(|_reserve_hits\(|_load_triangulation_scan\(|_StoredBeams\("
                         r"|_write_helios_bundle\(", body), \
            f"main.py:{src[:m.start()].count(chr(10)) + 1} builds a cloud under Helios's default cap"


def test_cap_follows_ram_and_never_drops_below_the_default(monkeypatch):
    from pyhelios import LiDARCloud
    cloud = LiDARCloud()
    for ram, expected in ((32 * GiB, int(32 * GiB / (44 + 5 * 8.125))), (2 * GiB, 100_000_000), (0, 100_000_000)):
        monkeypatch.setattr(main.memory_budget, "physical_ram_bytes", lambda r=ram: r)
        main._raise_hit_cap(cloud, 5)
        assert cloud.getMaxHitPoints() == expected


def test_the_reported_run_is_allowed_on_16_gb_and_refused_on_8(monkeypatch):
    def over(gib, n=REPORTED, largest=REPORTED_LARGEST):
        monkeypatch.setattr(main.memory_budget, "physical_ram_bytes", lambda: gib * GiB)
        return main._exceeds_machine_memory(n, 5, largest, main._LAD_HELD_BYTES)
    assert over(16) is None and over(32) is None
    need, ram = over(8)
    assert ram == 8 * GiB and 18 * GiB < need < 24 * GiB
    assert over(0) is None                      # RAM unknown: nothing to judge by
    assert over(1, n=90_000_000) is None        # under the default cap: never newly refused


def test_the_users_budget_setting_does_not_refuse_a_run(monkeypatch):
    monkeypatch.setenv("PHYTOGRAPH_MEMORY_BUDGET_BYTES", str(15 * 2**20))
    monkeypatch.setattr(main.memory_budget, "physical_ram_bytes", lambda: 32 * GiB)
    assert main._exceeds_machine_memory(REPORTED, 5, REPORTED_LARGEST) is None


@needs_fixture
def test_a_scan_too_large_to_triangulate_is_refused_by_name(monkeypatch):
    """Streamed, the limit is one scan's triangulation. Helios's refusal numbers the scan
    and names its own functions; ours must follow its wording or it would leak through."""
    import lad_stream
    real = lad_stream.StreamedBeams.triangulate

    def on_a_small_machine(self, *args):
        self._cloud.setMaxTriangulationMemory(2**20)
        return real(self, *args)
    monkeypatch.setattr(lad_stream.StreamedBeams, "triangulate", on_a_small_machine)
    out = main._do_lad_computation(_request(label="North row"))
    assert out["success"] is False and out["cells"] == []
    assert out["error"].startswith("Scan 'North row' has ") and "supply G(theta)" in out["error"]
    assert "ERROR" not in out["error"]


@needs_fixture
def test_lad_refusal_names_the_scan_before_building_a_cloud(monkeypatch):
    monkeypatch.setenv("PHYTOGRAPH_LAD_STREAM", "0")
    monkeypatch.setattr(main, "_HELIOS_DEFAULT_HIT_CAP", 100)
    monkeypatch.setattr(main.memory_budget, "physical_ram_bytes", lambda: 10_000)
    monkeypatch.setattr(main, "_reserve_hits", lambda *a: pytest.fail("a cloud was built"))
    out = main._do_lad_computation(_request(label="North row"))
    assert out["success"] is False and out["cells"] == []
    assert "'North row'" in out["error"] and "smaller grids" in out["error"]


def test_refusal_says_the_scanner_is_in_the_grid_and_how_far_loading_got(monkeypatch):
    monkeypatch.setattr(main.memory_budget, "physical_ram_bytes", lambda: 8 * GiB)
    scans = [(41_880_881, 900_000_000, "A", False), (REPORTED_LARGEST, REPORTED_LARGEST, "B", True)]
    msg = main._lad_memory_error(scans, 5, 16)
    assert "110,506,889 beams" in msg and "first 2 of 16 scans" in msg
    assert "Scan 'B' contributes 68,626,008" in msg and "inside the grid" in msg and "origin" in msg
    assert main._lad_memory_error(scans[:1], 5, 16) is None


def test_splitting_is_not_offered_when_the_scanner_in_the_grid_is_too_much_alone(monkeypatch):
    # The piece holding the scanner keeps every one of its beams, however small it is.
    origin, rays = np.zeros(3), np.random.default_rng(0).normal(size=(2000, 3)) * 50
    for size in ([6, 6, 4], [1, 1, 1]):
        assert main._cull_to_grid(rays, origin, [0, 0, 0], size).all()
    monkeypatch.setattr(main.memory_budget, "physical_ram_bytes", lambda: 8 * GiB)
    big = [(150_000_000, 150_000_000, "B", True)]
    assert "more memory" in main._lad_memory_error(big, 5, 1)
    assert "Split" not in main._lad_memory_error(big, 5, 1)
    # With the others the larger part, splitting does help, and says what it cannot shed.
    mixed = [(40_000_000, 70_000_000, "A", False), (40_000_000, 70_000_000, "C", False),
             (50_000_000, 50_000_000, "B", True)]
    msg = main._lad_memory_error(mixed, 5, 3)
    assert "Split the voxel grid" in msg and "uses all of its beams" in msg
    # A scan that only passes through the grid is always shed by a smaller one.
    assert "Split" in main._lad_memory_error([(150_000_000, 160_000_000, "A", False)], 5, 1)


def test_backfill_refuses_a_scan_that_cannot_fit(monkeypatch):
    monkeypatch.setattr(main.memory_budget, "physical_ram_bytes", lambda: 8 * GiB)
    msg = main._single_scan_memory_error(150_000_000, 3, "Backfilling misses for")
    assert msg.startswith("Backfilling misses for this scan needs about") and "150,000,000 points" in msg
    assert main._single_scan_memory_error(50_000_000, 3, "x") is None


@pytest.mark.parametrize("origin,rotation,offsets,inside", [
    ((0, 0, 0), 0, None, True),
    ((3, 0, 0), 0, None, False),
    ((0, 1.8, 0), 0, None, False),      # beside a 4 x 2 m box ...
    ((0, 1.8, 0), 90, None, True),      # ... but inside it once turned a quarter
    ((0, 0, 2.5), 0, None, False),
    ((0, 0, 2.5), 0, [0.0, 2.0], True),  # terrain-lifted columns reach it
])
def test_origin_in_grid(origin, rotation, offsets, inside):
    assert main._origin_in_grid(origin, [0, 0, 0], [4, 2, 2], offsets, rotation) is inside


@needs_fixture
def test_every_scan_logs_its_cull_even_when_nothing_was_dropped(capsys):
    # A grid big enough to hold the scanner; the label must not depend on the console's encoding.
    req = _request(center=(0, 0, 0.5), size=(12, 12, 12), label="Ñorth")
    _cells(main._do_lad_computation(req))
    line = next(l for l in capsys.readouterr().out.splitlines() if "grid cull" in l)
    assert "(100.0%)" in line and "scanner INSIDE the grid" in line and "'\\xd1orth'" in line


@needs_fixture
def test_ingested_arrays_are_released_before_the_inversion(monkeypatch):
    from pyhelios import LiDARCloud
    monkeypatch.setenv("PHYTOGRAPH_LAD_STREAM", "0")
    refs, alive = [], []
    add, invert = main._add_hits_bulk, LiDARCloud.calculateLeafArea

    def spy_add(cloud, sid, xyz, dirs, labels, vals):
        refs.extend([weakref.ref(dirs), weakref.ref(vals)])
        return add(cloud, sid, xyz, dirs, labels, vals)

    def spy_invert(self, *a, **k):
        gc.collect()
        alive.append([r() is not None for r in refs])
        return invert(self, *a, **k)
    monkeypatch.setattr(main, "_add_hits_bulk", spy_add)
    monkeypatch.setattr(LiDARCloud, "calculateLeafArea", spy_invert)
    _cells(main._do_lad_computation(_request()))
    assert alive == [[False, False]]


@needs_fixture
def test_a_supplied_gtheta_distribution_still_gets_the_per_pulse_columns(monkeypatch):
    # It reads pulse times and per-beam origins from `vals`, and treats a missing array
    # as "no such columns" without complaint.
    seen = []
    real = main._prescribed_gtheta_per_cell

    def spy(scans_arrays, *a, **k):
        seen.extend(s["vals"] is not None and len(s["vals"]) == len(s["xyz"]) for s in scans_arrays)
        return real(scans_arrays, *a, **k)
    monkeypatch.setattr(main, "_prescribed_gtheta_per_cell", spy)
    req = _request().model_copy(update={
        "gtheta_override": True,
        "gtheta_spec": main.GThetaOverrideSpec(
            spec=main.GThetaValueSpec(kind="dewit", dewit="planophile"))})
    _cells(main._do_lad_computation(req))
    assert seen == [True]


@needs_fixture
def test_splitting_the_grid_gives_the_whole_grids_result():
    """What the refusal tells the user to do."""
    whole = _cells(main._do_lad_computation(_request()))
    halves = {}
    for y in (-0.25, 0.25):
        halves.update(_cells(main._do_lad_computation(
            _request(center=(0, y, 0.5), size=(1, 0.5, 1), n=(2, 1, 2)))))
    assert halves.keys() == whole.keys()
    for key, cell in whole.items():
        assert cell["lad"] > 0
        assert halves[key]["lad"] == pytest.approx(cell["lad"], rel=0.02), key
