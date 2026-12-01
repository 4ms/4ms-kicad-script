# silk-cleanup: Silk Cleanup (KiCad 10 PCB Editor plugin + CLI)

Tidies a board's silkscreen so each part shows only its ref, next to the part: offers to hide
everything on silk except the refs, then puts every visible ref next to its own part, off pads and
other refs. It's a clean-up aid: do a run, then finish by hand.

## Install
`./install.sh` links this folder to `~/.local/share/kicad/10.0/scripting/plugins/silk_cleanup_4ms`
(macOS: `~/Documents/KiCad/10.0/scripting/plugins/`). It is a legacy SWIG action plugin.
In the PCB Editor: **Tools > External Plugins > Refresh Plugins**; the button (R1 over a part) is
in the top toolbar.

## Use (in KiCad)
1. **Field checklist** (only if there is something to fix): footprints that show more than their ref
   on silk (Value or another field), whose ref is not on silk (e.g. on Fab), or whose ref is hidden.
   Ticked = fix it so only the ref shows. Hidden refs start unticked (net ties/logos are hidden on
   purpose). Footprint artwork text such as "-12V" on the Euro header or "+" on caps is not a field,
   so it is never listed or removed.
2. **Options**: side (both/front/back), refs under other parts (Avoid / Prefer not / Allow),
   text height (blank = keep each ref's size), shrink-to size for crowded refs (blank = never),
   keep current 0/90 orientation, and "Only move refs that overlap something": refs that actually
   touch a pad, silk, the edge or another ref, or sit under another part, may move; everything else
   (near misses included) stays. A ref only moves if that is clearly better than staying, and the
   run is never worse than leaving all of them alone. Good after hand edits.
   Cancel here keeps the field changes but moves no refs.
3. Refs are placed; a report lists the ones that still need a look, and leaves them selected.

- Nothing selected = all refs move. Footprints selected = only their refs move (the rest stay put
  and are treated as obstacles).
- Never shrinks text under the board's own DRC minimum text height (Board Setup).
- One Ctrl+Z undoes the whole run.

## Use (command line, board CLOSED in KiCad)
```
python3 silk_cleanup.py board.kicad_pcb --list-fields         # what the checklist would show
python3 silk_cleanup.py board.kicad_pcb --dry-run             # report only
python3 silk_cleanup.py board.kicad_pcb --size 0.65 --min-size 0.6 -o out.kicad_pcb
python3 silk_cleanup.py board.kicad_pcb --in-place            # makes <board>.bak-<date>_pre-silk-cleanup first
   --fix-fields default | J209:Value,J210:Reference       # apply field fixes before placing
   --only-fix   --under avoid|prefer-not|allow   --side F|B   --refs R1,R2   --keep-angle   --full-save
```
The CLI only rewrites the footprint `(property ...)` blocks it changed (a plain pcbnew save also
drops `ki_fp_filters` fields); `--full-save` does a normal pcbnew save.

## How it decides
- Candidates: above / below / left / right of the courtyard; centered, end-aligned or past the
  corner; gaps 0.1–3.0 mm; horizontal and vertical; own-outline center as a last resort.
- Clean spot = not touching a pad/mask opening (0.15 mm), other silk (0.10), another ref (0.15),
  or the board edge (0.30).
- Silk over copper (tracks, pours) and vias is fine. Never ON a part's pads.
  Under another part's body (its Fab outline, e.g. between an op-amp's pin rows) is a judgment call:
  "Prefer not" (default) / "Avoid" (as bad as a pad) / "Allow". Courtyard margin only: small penalty.
- When a ref has no clean spot it takes the least-bad one. Weights (x1000, once per kind hit):
  on another ref 8, on a pad 4, under another part 1.5 / 4 / 0.3, board edge 2, clipping a silk
  line 1, near a pad 0.5. So crowded refs clip a silk line rather than cover a pad.
- Among clean spots: closest to its own part, not closer to a neighbour than to its own part,
  horizontal, centered, not shrunk.
- Search: best 120 spots per ref, then simulated annealing (4 fixed seeds, best kept; same result
  every run) and clean-up passes so refs don't fight over the same space. ~25 s for ~270 refs.
- All weights and clearances are constants at the top of `silk_cleanup.py`.

Tested 2026-11-30 (copies only): DivKid MBXF p1, Plateau p2, MetaModule v1.0, Phase Mirror p2.
Same result on repeat runs; only footprint field blocks change; no non-silk DRC changes. Refs on
pads 7/5/28 -> 0 and stacked refs 12/6/33 -> 0 on Plateau / MetaModule / Phase Mirror (~60 s each).

Report flags: `COLLIDES` (no clean spot; fix by hand), `under another part`, `inside own outline`.

History: replaces `ref_cleanup.py` (June 2026: moved only overlapping refs to one of 48 fixed spots
around the part center; no ref-to-ref search). Its "only move what overlaps" idea is the `--only-fix`
option here. Was briefly called "Tidy Silk Refs" / `silk_refs.py` (Nov 2026).
