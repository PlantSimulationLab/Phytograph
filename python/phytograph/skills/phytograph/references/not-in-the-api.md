# Not in the API (the app only)

Part of the `phytograph` skill. These exist in the Phytograph desktop app but not in the Python
package. Do not try to reproduce them by calling private endpoints.

- Erase brush and screen-space crops.
- Mesh ICP and cloud-to-mesh distance.
- Backfilling misses.
- Simulated scans. Build the cloud with PyHelios and pass it to `be.from_numpy` with `is_miss`
  and `timestamp`.
- Refining a tree segmentation by merging or splitting.
- Stand-level biomass.
- Generating or morphing plants, importing meshes, and opening or saving `.phyto` projects.
- Listing the installed ML models. Leave `model_id` unset on `segment_wood` and `segment_organs`
  to use the bundled default.

These ARE in the API, though older notes may say otherwise: a canopy height model
(`cloud.dem(surface="chm")`, built as the app builds it, not a DSM minus a DTM), resampling
(`cloud.resample`), stitching (`be.merge`), registering three or more scans with loop closure
(`be.register_scans`), QSM leaves and OBJ/PLY export, and a QSM from several scans.
