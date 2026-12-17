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

ColourFold understands both colour encodings found in real downloads:

- **Bambu Studio / OrcaSlicer project 3MFs** (MakerWorld-style): palette
  from `Metadata/project_settings.config` (`filament_colour`), part →
  filament assignment from `Metadata/model_settings.config`, and per-face
  painting from triangle `paint_color` attributes (the MMU subdivision
  encoding, decoded and re-encoded leaf by leaf). Multi-file projects
  (`3D/Objects/*.model` reached through components) are handled.
- **Standard 3MF colour groups**: `<colorgroup>` (incl. OpenSCAD's
  `m:colorgroup`) and `<basematerials>`, with per-vertex `p1/p2/p3`
  indices, object-level `pid` inheritance, and the spec's index-0
  default for triangles without indices.

Then, for either format:

1. Count how often each colour is actually used (painted surface area
   for project files; vertex references for colour groups). Unused
   palette entries don't take a slot.
2. Agglomerative average-linkage clustering by CIEDE2000 until `target`
   colours remain. Each cluster's survivor is its most-used member — a
   real colour from the model, never an invented average.
3. Rewrite the file: merged palette, remapped triangle indices /
   extruders / paint leaves, per-filament settings carried over from
   the survivor filament. Geometry (vertices, triangle winding) is
   never touched; unrelated zip entries are copied verbatim.
4. Print the merge report: every merged colour and its ΔE00 move.

A file with no colour information at all is an error, not a silent
pass-through.

## Verified

`python3 tests/verify.py` — all checks pass (2026-12-13):

| test file | colours | result |
|---|---|---|
| test8.3mf (8 colours, 2 cubes) | 8 → 4 | pass, 24 triangles re-checked |
| test5.3mf | 5 → 4 | pass |
| test4.3mf | 4 → 4 | no-op, file copied through |
| test_multi.3mf (2 colorgroups, 7 distinct) | 7 → 4 | pass |
| test_objpid.3mf (object-level pid, no per-triangle indices) | 6 → 4 | pass, 72 triangles |
| test_project6.3mf (Bambu/Orca project, parts + paint) | 6 → 4 | pass: palette, extruders, paint leaves, geometry all re-checked |
| test_project4.3mf | 4 → 4 | no-op |
| test_project_trim.3mf (6-filament palette, 3 used) | 3 → 3 | unused filaments trimmed |

Also verified outside the test suite (2026-12-13):

- **Palette Fit's public demo files** (`six-colour-demo.3mf`,
  `painted-demo.3mf` from DesignMaster-Solutions/u1-palette-fit):
  six-colour merges the two reds (ΔE00 1.05) and trims the unused blue;
  painted-demo's `paint_color` leaves remap exactly per the slot plan,
  geometry byte-identical.
- **Multi-file project structure** (`3D/Objects/*.model` via components,
  colliding object ids across files): part → filament mapping and paint
  rewrite in the referenced files both check out.
- **Paint codec**: exact round-trip on the published sample values
  (`8`, `1C`, `1C89`) and a state sweep 0–16.
- A colourless 3MF now errors clearly instead of passing through.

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

- Verification so far is structural: outputs re-parse, every colour
  reference lands in range, geometry is unchanged, paint leaves remap
  exactly. A rewritten file has not yet been sliced in Snapmaker Orca
  or printed on a physical U1 — that remains the next validation step,
  and the merge report makes any bad merge visible before slicing.
- Painted-area weighting treats the subtriangles of a paint split as
  equal-area. That only influences which colour survives a merge, never
  the geometry or the remap correctness.
- In project files, per-filament settings lists are carried over by
  matching list length against the filament count (the survivor
  filament's entry wins each slot). Exotic nested per-filament data
  beyond flat lists is left as-is.
- Merging is lossy by design: with 8 colours forced into 4, some colours
  move a long way (ΔE00 up to ~50 in the stress test). The report shows
  every move, so the user decides whether the result is acceptable.
  Typical 5–6 colour downloads merge much more gently.

## Relation to existing Phase 2 entries

- **U1 Palette Fit** plans which of *your spools* go in the four slots,
  and since its 10 Dec update it can also write a 4-slot 3MF mapped to
  the spools you picked (Bambu/Orca project files). ColourFold answers
  the earlier question — *make this file 4 colours* — with no spool
  list: it merges the model's own colours, and it also rewrites
  standard colour-group 3MFs (incl. OpenSCAD exports), which Palette
  Fit's writer declines. The two compose: ColourFold first, then
  Palette Fit to map the four slots onto your shelf.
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

Submitted to Innovation Fund Phase 2 on 2026-12-10:
https://forum.snapmaker.com/t/colourfold-fit-any-multicolour-3mf-into-the-u1s-4-toolheads/44843

2026-12-13 update: Bambu/Orca project-file support (filament palette,
part extruders, `paint_color` rewriting, multi-file projects),
`<basematerials>` support, and a hard error for colourless files.
Community voting opens ~Dec 17–18; deadline 2026-12-24 23:59 UTC.
