"""Overlapping plant builds resolve their assets without touching the working directory.

Helios resolves a plant's textures against the working directory, then against
HELIOS_BUILD, which PyHelios before v0.1.43 did not set in a packaged build. Before
PyHelios v0.1.42, each PlantArchitecture call moved into the asset directory and restored
it on its own. The working directory belongs to the whole process, so when two
builds overlapped (cancel a canopy, start a plant while it unwinds) the first to
finish moved it out from under the second. The second then died with "Could not
resolve asset file". v0.1.42 counted the callers instead. Since v0.1.43 PyHelios
no longer changes the working directory at all: importing it sets HELIOS_BUILD to
its asset folder, in a packaged build too (the bundled assets), and Helios
resolves through that. There is nothing left to race on.

This pins that. Import must have set HELIOS_BUILD to a folder holding the plant
assets. Two builds then overlap on threads from an unrelated working directory.
Both must find their assets, and the working directory must never move. The E2E
spec plant-generate-cancel.spec.ts covers the real overlap against the bundle.
"""

import os
import threading

import pytest

import main  # noqa: F401  (puts the pyhelios submodule on sys.path)

pytest.importorskip("pyhelios")

from pyhelios import Context, PlantArchitecture  # noqa: E402
from pyhelios.wrappers.DataTypes import vec3  # noqa: E402


def _build_bean():
    with Context() as context, PlantArchitecture(context) as plantarch:
        plantarch.loadPlantModelFromLibrary("bean")
        plant_id = plantarch.buildPlantInstanceFromLibrary(base_position=vec3(0, 0, 0), age=5)
        return plantarch.getPlantHeight(plant_id)


def test_overlapping_builds_find_their_assets_and_leave_the_working_directory(monkeypatch, tmp_path):
    build_dir = os.environ.get("HELIOS_BUILD")
    assert build_dir and os.path.isdir(build_dir), \
        "importing pyhelios must set HELIOS_BUILD; Helios finds plant textures through it"
    assert any(os.path.isdir(os.path.join(build_dir, *p)) for p in
               (("plugins", "plantarchitecture"), ("assets", "plugins", "plantarchitecture"))), \
        f"HELIOS_BUILD={build_dir} holds no plantarchitecture assets"
    monkeypatch.chdir(tmp_path)
    heights, errors, seen = [], [], set()
    stop = threading.Event()

    def watch():
        while not stop.is_set():
            seen.add(os.path.realpath(os.getcwd()))

    def build():
        try:
            heights.append(_build_bean())
        except Exception as exc:  # noqa: BLE001  (reported below with its message)
            errors.append(exc)

    watcher = threading.Thread(target=watch)
    builders = [threading.Thread(target=build) for _ in range(2)]
    watcher.start()
    for t in builders:
        t.start()
    for t in builders:
        t.join()
    stop.set()
    watcher.join()

    assert errors == [], errors
    assert len(heights) == 2 and all(h > 0 for h in heights)
    assert seen == {os.path.realpath(tmp_path)}, f"the working directory moved: {seen}"
