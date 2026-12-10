# ColourFold — fit any multicolour 3MF into the U1's 4 toolheads

Downloaded multicolour models often have 5–8 colours. The Snapmaker U1 has
4 toolheads. ColourFold reads the 3MF, merges the closest colours by
CIEDE2000 until only 4 remain, rewrites the file with the merged palette,
and prints a report showing exactly which colours were merged and how far
each one moved (ΔE00).

No printer needed to run it. Pure Python 3 stdlib, no dependencies.

## Use

```bash
python3 colourfold.py model.3mf                  # -> model_4colour.3mf
python3 colourfold.py model.3mf -o out.3mf --report report.json
python3 colourfold.py model.3mf --dry-run        # report only, write nothing
python3 colourfold.py model.3mf --target 3       # merge down to 3 colours
```

## How it works

1. Parse the 3MF (a zip; model XML is `3D/3dmodel.model`).
2. Collect every `<colorgroup>` and count how often each colour is actually
   used (per-vertex `p1/p2/p3` references; a triangle without them defaults
   to colour index 0 per the 3MF spec, and an object-level `pid` is
   inherited by its triangles — both cases are handled).
3. Agglomerative average-linkage clustering by CIEDE2000 until `target`
   colours remain. Each cluster's representative is its most-used member.
4. Rewrite every colorgroup to the merged palette and remap all triangle
   colour indices. Other zip entries (thumbnails, metadata, relationships)
   are copied verbatim.

## Verified

`python3 tests/verify.py` — all checks pass (2026-12-09):

| test file | colours | result |
|---|---|---|
| test8.3mf (8 colours, 2 cubes) | 8 → 4 | pass, 24 triangles re-checked |
| test5.3mf | 5 → 4 | pass |
| test4.3mf | 4 → 4 | no-op, file copied through |
| test_multi.3mf (2 colorgroups, 7 distinct) | 7 → 4 | pass |
| test_objpid.3mf (object-level pid, no per-triangle indices) | 6 → 4 | pass, 72 triangles |

CIEDE2000 sanity: red vs green ΔE00 = 86.6; red vs near-identical red = 0.63.
Output is deterministic — same input gives the same palette every run
(tie-breaks are by usage, then hex value).

Example merge report (8-colour test file):

```
Merged 8 colours -> 4: ['#FFD700', '#8B00FF', '#008000', '#00BFFF']
  #FFA500 -> #FFD700  (dE00 17.43, 12 uses)
  #FF4500 -> #FFD700  (dE00 45.19, 10 uses)
  #FF0000 -> #FFD700  (dE00 51.61, 8 uses)
  #0000FF -> #8B00FF  (dE00 10.79, 6 uses)
```

## Honest limits

- Tested on generated 3MF files that mirror OrcaSlicer's export structure
  (colorgroup + per-triangle `pid`/`p1`/`p2`/`p3`, and object-level `pid`).
  A corpus of real downloaded multicolour models is the remaining validation
  step before calling it done — the tool reports what it merged, so any
  bad merge is visible in the report.
- Merging is lossy by design: with 8 colours forced into 4, some colours
  move a long way (ΔE00 up to ~50 in the stress test). The report shows
  every move, so the user decides whether the result is acceptable.
  Typical 5–6 colour downloads merge much more gently.
- Only `<colorgroup>` colour data is merged. Files using
  `<basematerials>` alone (one material per object, no colour group) are
  left untouched and reported as such.

## Why this doesn't collide with existing Phase 2 entries

- **U1 Palette Fit** tells you which of your spools to load for a
  downloaded 3MF. It never modifies the file, and it cannot help at all
  when the model has more colours than slots. ColourFold rewrites the file.
- **Fourload** splits a plate into several ≤4-colour jobs instead of
  merging — a different answer to the same limit.
- **any2orca / Any2u1** convert slicer formats; they never merge colours.
- **U1 Purge Ledger / U1 SwapOpt** measure or optimise the prime tower and
  tool changes; they don't touch the model's palette.

## Files

- `colourfold.py` — the tool (CLI + importable `fold()`)
- `tests/make_test_3mf.py` — synthetic 3MF generator
- `tests/verify.py` — end-to-end verification
- `FORUM-POST-DRAFT.md` — draft Phase 2 submission post (needs Vigo's
  review before posting; repo link to be filled in on publish)

## Status

Prototype verified 2026-12-09. Next: real-model test corpus (5–10
downloaded multicolour 3MFs), then post to the Innovation Fund Phase 2
forum section. Deadline 2026-12-24 23:59 UTC; community voting opens
~Dec 17–18, so posting by ~Dec 15 keeps the full voting window.
