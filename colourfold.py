#!/usr/bin/env python3
"""ColourFold — merge a multicolour 3MF down to N colours (default 4) so it fits
the Snapmaker U1's four toolheads.

Reads a 3MF, finds every <colorgroup>, clusters the used colours by CIEDE2000
until only `target` remain, rewrites the file with the merged palette, and
writes a merge report (which colours were merged, how far each moved in dE00).

No printer needed: input and output are plain 3MF files. Pure stdlib.

Usage:
    python3 colourfold.py input.3mf [-o output.3mf] [--target 4]
                                     [--report report.json] [--dry-run]
"""

import argparse
import json
import math
import sys
import zipfile
from collections import Counter, defaultdict
from xml.etree import ElementTree as ET

CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"


# --------------------------------------------------------------------------
# Colour science: sRGB -> CIELAB, CIEDE2000
# --------------------------------------------------------------------------

def _srgb_to_linear(c):
    c = c / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def hex_to_lab(hexcolor):
    """'#RRGGBB' or '#RRGGBBAA' -> (L, a, b) under D65."""
    h = hexcolor.lstrip("#")
    if len(h) == 8:  # drop alpha for distance purposes
        h = h[:6]
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    r, g, b = _srgb_to_linear(r), _srgb_to_linear(g), _srgb_to_linear(b)
    # sRGB -> XYZ (D65)
    x = r * 0.4124 + g * 0.3576 + b * 0.1805
    y = r * 0.2126 + g * 0.7152 + b * 0.0722
    z = r * 0.0193 + g * 0.1192 + b * 0.9505
    # XYZ -> Lab, D65 white point
    x /= 0.95047
    y /= 1.0
    z /= 1.08883

    def f(t):
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

    fx, fy, fz = f(x), f(y), f(z)
    return (116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz))


def delta_e00(lab1, lab2):
    """CIEDE2000 colour difference. 0 = identical, ~2.3 = just noticeable."""
    L1, a1, b1 = lab1
    L2, a2, b2 = lab2
    C1 = math.hypot(a1, b1)
    C2 = math.hypot(a2, b2)
    Cbar = (C1 + C2) / 2.0
    G = 0.5 * (1 - math.sqrt(Cbar ** 7 / (Cbar ** 7 + 25 ** 7))) if Cbar else 0.0
    a1p = (1 + G) * a1
    a2p = (1 + G) * a2
    C1p = math.hypot(a1p, b1)
    C2p = math.hypot(a2p, b2)

    def hp(ap, b):
        if ap == 0 and b == 0:
            return 0.0
        h = math.degrees(math.atan2(b, ap))
        return h + 360 if h < 0 else h

    h1p, h2p = hp(a1p, b1), hp(a2p, b2)
    dLp = L2 - L1
    dCp = C2p - C1p
    if C1p * C2p == 0:
        dhp = 0.0
    else:
        dhp = h2p - h1p
        if dhp > 180:
            dhp -= 360
        elif dhp < -180:
            dhp += 360
    dHp = 2 * math.sqrt(C1p * C2p) * math.sin(math.radians(dhp) / 2)
    Lbarp = (L1 + L2) / 2
    Cbarp = (C1p + C2p) / 2
    if C1p * C2p == 0:
        hbarp = h1p + h2p
    elif abs(h1p - h2p) <= 180:
        hbarp = (h1p + h2p) / 2
    elif h1p + h2p < 360:
        hbarp = (h1p + h2p + 360) / 2
    else:
        hbarp = (h1p + h2p - 360) / 2
    T = (1 - 0.17 * math.cos(math.radians(hbarp - 30))
         + 0.24 * math.cos(math.radians(2 * hbarp))
         + 0.32 * math.cos(math.radians(3 * hbarp + 6))
         - 0.20 * math.cos(math.radians(4 * hbarp - 63)))
    dtheta = 30 * math.exp(-((hbarp - 275) / 25) ** 2)
    Rc = 2 * math.sqrt(Cbarp ** 7 / (Cbarp ** 7 + 25 ** 7)) if Cbarp else 0.0
    Sl = 1 + 0.015 * (Lbarp - 50) ** 2 / math.sqrt(20 + (Lbarp - 50) ** 2)
    Sc = 1 + 0.045 * Cbarp
    Sh = 1 + 0.015 * Cbarp * T
    Rt = -math.sin(math.radians(2 * dtheta)) * Rc
    term_l = dLp / Sl
    term_c = dCp / Sc
    term_h = dHp / Sh
    return math.sqrt(max(0.0, term_l ** 2 + term_c ** 2 + term_h ** 2
                         + Rt * term_c * term_h))


# --------------------------------------------------------------------------
# 3MF handling
# --------------------------------------------------------------------------

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _find_model_entry(zf):
    """Return the ZipInfo of the 3D model file (3D/3dmodel.model)."""
    candidates = [i for i in zf.infolist()
                  if i.filename.lower().endswith(".model")]
    if not candidates:
        raise ValueError("no .model file found in 3MF archive")
    # Prefer the one under a 3D/ folder, else the first.
    for info in candidates:
        if info.filename.lower().replace("\\", "/").startswith("3d/"):
            return info
    return candidates[0]


def _register_namespaces(raw_xml):
    """Register every namespace prefix the file uses, so re-serialising
    keeps the original prefixes instead of inventing ns0:/ns1:."""
    try:
        for _, (prefix, uri) in ET.iterparse(
                __import__("io").BytesIO(raw_xml), events=("start-ns",)):
            if prefix:
                ET.register_namespace(prefix, uri)
            elif uri == CORE_NS:
                ET.register_namespace("", uri)
    except ET.ParseError:
        ET.register_namespace("", CORE_NS)


def load_model(zf):
    info = _find_model_entry(zf)
    raw = zf.read(info.filename)
    _register_namespaces(raw)
    root = ET.fromstring(raw)
    return info.filename, raw, root


def iter_elements(root, name):
    for el in root.iter():
        if _local(el.tag) == name:
            yield el


def analyse(root):
    """Collect colorgroups, colour usage, and every triangle's colour refs.

    Returns (groups, usage, tri_refs) where:
      groups: {group_id: [hex, ...]}
      usage: Counter of hex colour -> number of vertex references
      tri_refs: list of (triangle_element, group_id, [p1, p2, p3]) for
                triangles that carry per-vertex colour indices.
    """
    groups = {}
    for cg in iter_elements(root, "colorgroup"):
        gid = cg.get("id")
        colours = []
        for c in cg:
            if _local(c.tag) == "color":
                colours.append(c.get("color"))
        if gid is not None:
            groups[gid] = colours

    usage = Counter()
    tri_refs = []
    for obj in iter_elements(root, "object"):
        obj_pid = obj.get("pid")
        for mesh in obj:
            if _local(mesh.tag) != "mesh":
                continue
            for tris in mesh:
                if _local(tris.tag) != "triangles":
                    continue
                for tri in tris:
                    if _local(tri.tag) != "triangle":
                        continue
                    # A triangle without its own pid inherits the object's.
                    pid = tri.get("pid") or obj_pid
                    if pid is None or pid not in groups:
                        continue
                    ps = [tri.get("p1"), tri.get("p2"), tri.get("p3")]
                    if any(p is None for p in ps):
                        # No per-vertex indices: spec default is index 0.
                        idx = [0, 0, 0]
                        missing = True
                    else:
                        idx = [int(p) for p in ps]
                        missing = False
                    for i in idx:
                        if 0 <= i < len(groups[pid]):
                            usage[groups[pid][i]] += 1
                    tri_refs.append((tri, pid, idx, missing))
    return groups, usage, tri_refs


# --------------------------------------------------------------------------
# Clustering
# --------------------------------------------------------------------------

def cluster_colours(colours, usage, target):
    """Agglomerative average-linkage clustering by CIEDE2000.

    colours: list of distinct hex strings. Returns a list of clusters,
    each a list of hex strings, ordered by total usage descending.
    The representative of a cluster is its most-used member.
    """
    labs = {c: hex_to_lab(c) for c in colours}
    clusters = [[c] for c in colours]
    if len(clusters) <= target:
        return sorted(clusters, key=lambda cl: -sum(usage[c] for c in cl))

    def cluster_dist(c1, c2):
        total, n = 0.0, 0
        for a in c1:
            for b in c2:
                total += delta_e00(labs[a], labs[b])
                n += 1
        return total / n

    while len(clusters) > target:
        best, best_d = None, float("inf")
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                d = cluster_dist(clusters[i], clusters[j])
                if d < best_d:
                    best, best_d = (i, j), d
        i, j = best
        clusters[i] = clusters[i] + clusters[j]
        del clusters[j]

    def rep(cluster):
        return max(cluster, key=lambda c: (usage[c], colours.index(c)))

    # Order clusters by usage so palette index 0 is the dominant colour.
    clusters.sort(key=lambda cl: -sum(usage[c] for c in cl))
    return clusters, rep


def build_plan(groups, usage, target):
    """Decide the merged palette and the per-group remap tables."""
    # Sort by usage desc, then hex asc: fully deterministic even on ties
    # (plain set order would vary run to run under hash randomisation).
    all_colours = sorted({c for cols in groups.values() for c in cols},
                         key=lambda c: (-usage[c], c))
    if len(all_colours) <= target:
        return {"merged": False, "input_colours": all_colours,
                "output_colours": all_colours, "clusters": [],
                "remap": {}}
    clusters, rep = cluster_colours(all_colours, usage, target)
    reps = [rep(cl) for cl in clusters]
    member_to_rep = {}
    for cl, r in zip(clusters, reps):
        for c in cl:
            member_to_rep[c] = r
    # Per-group remap: old colour index -> new palette index.
    remap = {}
    for gid, cols in groups.items():
        remap[gid] = {i: reps.index(member_to_rep[c])
                      for i, c in enumerate(cols)}
    cluster_report = []
    for cl, r in zip(clusters, reps):
        moves = []
        for c in cl:
            if c != r:
                moves.append({"from": c, "to": r,
                              "dE00": round(delta_e00(hex_to_lab(c),
                                                      hex_to_lab(r)), 2),
                              "uses": usage[c]})
        cluster_report.append({"representative": r,
                               "members": cl,
                               "total_uses": sum(usage[c] for c in cl),
                               "merged_away": moves})
    return {"merged": True, "input_colours": all_colours,
            "output_colours": reps, "clusters": cluster_report,
            "remap": remap}


def apply_plan(root, plan):
    """Rewrite colorgroups to the merged palette and remap triangle refs."""
    if not plan["merged"]:
        return 0
    remapped = 0
    reps = plan["output_colours"]
    for cg in iter_elements(root, "colorgroup"):
        gid = cg.get("id")
        if gid not in plan["remap"]:
            continue
        for child in list(cg):
            cg.remove(child)
        for colour in reps:
            child = ET.SubElement(cg, "color")
            child.set("color", colour)
    for obj in iter_elements(root, "object"):
        obj_pid = obj.get("pid")
        for mesh in obj:
            if _local(mesh.tag) != "mesh":
                continue
            for tris in mesh:
                if _local(tris.tag) != "triangles":
                    continue
                for tri in tris:
                    if _local(tri.tag) != "triangle":
                        continue
                    pid = tri.get("pid") or obj_pid
                    if pid is None or pid not in plan["remap"]:
                        continue
                    table = plan["remap"][pid]
                    changed = False
                    for attr in ("p1", "p2", "p3"):
                        old = tri.get(attr)
                        if old is None:
                            # No per-vertex index: spec default is 0. Pin it
                            # explicitly so the triangle keeps its colour
                            # after the palette rewrite.
                            tri.set(attr, str(table.get(0, 0)))
                            changed = True
                            continue
                        new = table.get(int(old))
                        if new is not None and new != int(old):
                            tri.set(attr, str(new))
                            changed = True
                    if changed:
                        remapped += 1
    return remapped


# --------------------------------------------------------------------------
# Top level
# --------------------------------------------------------------------------

def fold(input_path, output_path, target=4, report_path=None, dry_run=False):
    with zipfile.ZipFile(input_path) as zf:
        model_name, _, root = load_model(zf)
        entries = [(i, zf.read(i.filename)) for i in zf.infolist()]
        groups, usage, _ = analyse(root)

    plan = build_plan(groups, usage, target)
    report = {
        "input": input_path,
        "target_colours": target,
        "merged": plan["merged"],
        "input_colour_count": len(plan["input_colours"]),
        "output_colours": plan["output_colours"],
        "clusters": plan["clusters"],
        "colorgroups_found": len(groups),
        "triangles_remapped": 0,
    }
    if plan["merged"] and not dry_run:
        report["triangles_remapped"] = apply_plan(root, plan)
        xml_bytes = ET.tostring(root, encoding="UTF-8", xml_declaration=True)
        with zipfile.ZipFile(output_path, "w",
                             compression=zipfile.ZIP_DEFLATED) as out:
            for info, data in entries:
                if info.filename == model_name:
                    out.writestr(info.filename, xml_bytes)
                else:
                    out.writestr(info, data)
        report["output"] = output_path
    elif not plan["merged"] and not dry_run:
        # No-op: still write the output so downstream steps can use it.
        import shutil
        shutil.copyfile(input_path, output_path)
        report["output"] = output_path
    if report_path:
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, ensure_ascii=False)
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input", help="input .3mf file")
    ap.add_argument("-o", "--output", help="output .3mf file "
                    "(default: <input-stem>_4colour.3mf)")
    ap.add_argument("--target", type=int, default=4,
                    help="colours to keep (default 4, the U1's toolheads)")
    ap.add_argument("--report", help="write merge report JSON here")
    ap.add_argument("--dry-run", action="store_true",
                    help="only report what would merge, write nothing")
    args = ap.parse_args(argv)
    out = args.output
    if out is None and not args.dry_run:
        stem = args.input[:-4] if args.input.lower().endswith(".3mf") \
            else args.input
        out = stem + "_4colour.3mf"
    report = fold(args.input, out, target=args.target,
                  report_path=args.report, dry_run=args.dry_run)
    if not report["merged"]:
        print(f"No merge needed: {report['input_colour_count']} colour(s) "
              f"already fit in {args.target} slots.")
    else:
        print(f"Merged {report['input_colour_count']} colours -> "
              f"{len(report['output_colours'])}: {report['output_colours']}")
        for cl in report["clusters"]:
            for m in cl["merged_away"]:
                print(f"  {m['from']} -> {m['to']}  (dE00 {m['dE00']}, "
                      f"{m['uses']} uses)")
        if not args.dry_run:
            print(f"Wrote {out} "
                  f"({report['triangles_remapped']} triangles remapped)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
