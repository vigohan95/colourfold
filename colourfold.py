#!/usr/bin/env python3
"""ColourFold — merge a multicolour 3MF down to N colours (default 4) so it fits
the Snapmaker U1's four toolheads.

Reads a 3MF, finds its colours — core-spec colour groups
(<colorgroup>/<basematerials>) or a Bambu/Orca project palette
(project_settings filament_colour + model_settings extruders +
paint_color face painting) — clusters the used colours by CIEDE2000
until only `target` remain, rewrites the file with the merged palette,
and writes a merge report (which colours were merged, how far each
moved in dE00).

No printer needed: input and output are plain 3MF files. Pure stdlib.

Usage:
    python3 colourfold.py input.3mf [-o output.3mf] [--target 4]
                                     [--report report.json] [--dry-run]
"""

import argparse
import json
import math
import re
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


def analyse_root(root):
    """Collect colour groups, colour usage, and triangle colour refs.

    Handles both colour containers in the wild: <colorgroup> (3MF
    materials extension, incl. OpenSCAD's m:colorgroup) and
    <basematerials> (core spec). Returns (groups, kinds, usage) where
    groups maps group_id -> [hex, ...] and kinds maps group_id ->
    "colorgroup" | "basematerials".
    """
    groups = {}
    kinds = {}
    for cg in iter_elements(root, "colorgroup"):
        gid = cg.get("id")
        colours = [c.get("color") for c in cg if _local(c.tag) == "color"]
        if gid is not None:
            groups[gid] = colours
            kinds[gid] = "colorgroup"
    for bm in iter_elements(root, "basematerials"):
        gid = bm.get("id")
        colours = [c.get("color") for c in bm if _local(c.tag) == "base"]
        if gid is not None:
            groups[gid] = colours
            kinds[gid] = "basematerials"

    usage = Counter()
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
                        idx = [0, 0, 0]  # spec default: index 0
                    else:
                        idx = [int(p) for p in ps]
                    for i in idx:
                        if 0 <= i < len(groups[pid]):
                            usage[groups[pid][i]] += 1
    return groups, kinds, usage


def analyse(root):
    """Back-compat wrapper: (groups, usage, []) for a single root."""
    groups, _kinds, usage = analyse_root(root)
    return groups, usage, []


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


def apply_plan_root(root, plan, kinds, key_prefix):
    """Rewrite one model file's colour groups to the merged palette and
    remap its triangle refs. Plan remap keys are f"{key_prefix}#{gid}"."""
    if not plan["merged"]:
        return 0
    remapped = 0
    reps = plan["output_colours"]
    for container_name, child_name in (("colorgroup", "color"),
                                       ("basematerials", "base")):
        for cg in iter_elements(root, container_name):
            gid = cg.get("id")
            if f"{key_prefix}#{gid}" not in plan["remap"]:
                continue
            for child in list(cg):
                cg.remove(child)
            for i, colour in enumerate(reps):
                child = ET.SubElement(cg, child_name)
                if child_name == "base":
                    child.set("name", f"ColourFold {i + 1}")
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
                    key = f"{key_prefix}#{pid}"
                    if pid is None or key not in plan["remap"]:
                        continue
                    table = plan["remap"][key]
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
# Bambu/Orca project files: filament palette + paint_color
#
# MakerWorld-style downloads are Bambu Studio / OrcaSlicer *project* 3MFs:
# the palette lives in Metadata/project_settings.config (filament_colour),
# part->filament assignment in Metadata/model_settings.config (extruder
# metadata), and per-face painting in triangle paint_color attributes
# (the Prusa/Bambu MMU subdivision encoding). None of that is visible to
# the core-spec colour-group path above, so project files get their own
# reader/rewriter here. The paint codec below was derived from the format
# and verified by exact round-trip on published sample values
# ("8" -> filament 2, "1C" -> filament 4, "1C89" -> split tree).
# --------------------------------------------------------------------------

def decode_paint(s):
    """Decode a paint_color hex string to a tree:
    ("leaf", state) | ("split", split_type, [children]).
    State 0 = inherit the part's filament; state N = filament N (1-based).
    Split type k splits a triangle into k+1 subtriangles."""
    bits = []
    for ch in reversed(s.strip()):
        v = int(ch, 16)
        for i in range(4):
            bits.append((v >> i) & 1)
    pos = [0]

    def read(n):
        v = 0
        for k in range(n):
            bit = bits[pos[0]] if pos[0] < len(bits) else 0
            v |= bit << k
            pos[0] += 1
        return v

    def node(depth=0):
        if depth > 32 or pos[0] > 8192:
            raise ValueError("paint_color tree too deep")
        st = read(2)
        if st == 0:
            state = read(2)
            if state == 3:
                total = 3
                while True:
                    v = read(2)
                    total += v
                    if v < 3:
                        break
                state = total
            return ("leaf", state)
        return ("split", st, [node(depth + 1) for _ in range(st + 1)])

    tree = node()
    if any(bits[pos[0]:]):
        raise ValueError("paint_color has trailing non-zero bits")
    return tree


def encode_paint(tree):
    """Inverse of decode_paint. Trailing all-zero nibbles are dropped,
    matching how slicers write the attribute."""
    bits = []

    def write(v, n):
        for k in range(n):
            bits.append((v >> k) & 1)

    def node(t):
        if t[0] == "leaf":
            write(0, 2)
            s = t[1]
            while s >= 3:
                write(3, 2)
                s -= 3
            write(s, 2)
        else:
            write(t[1], 2)
            for c in t[2]:
                node(c)

    node(tree)
    groups = []
    for i in range(0, len(bits), 4):
        groups.append(sum(b << k for k, b in enumerate(bits[i:i + 4])))
    while len(groups) > 1 and groups[-1] == 0:
        groups.pop()
    return "".join(f"{g:X}" for g in reversed(groups))


def paint_leaves(tree, frac=1.0):
    """[(state, area_fraction)] for every leaf. Subtriangles of a split
    are weighted equally (exact split geometry varies by which edges
    were split; equal weights are plenty for choosing merge survivors)."""
    if tree[0] == "leaf":
        return [(tree[1], frac)]
    out = []
    for c in tree[2]:
        out.extend(paint_leaves(c, frac / len(tree[2])))
    return out


def remap_paint(tree, slot_of):
    """slot_of: filament index (1-based) -> new slot (1-based).
    State 0 (inherit) stays 0; states past the palette are left alone."""
    if tree[0] == "leaf":
        s = tree[1]
        return ("leaf", slot_of[s] if s in slot_of else s)
    return ("split", tree[1], [remap_paint(c, slot_of) for c in tree[2]])


def _find_entry(edict, suffix):
    for name in edict:
        if name.lower().replace("\\", "/").endswith(suffix):
            return name
    return None


def _norm_filament(f):
    """model_settings extruder 0 means 'unset' -> filament 1."""
    return 1 if f == 0 else f


def _parse_model_settings(edict):
    """{object_id: (extruder, [part extruders])}, entry name or None."""
    name = _find_entry(edict, "metadata/model_settings.config")
    if name is None:
        return {}, None
    try:
        root = ET.fromstring(edict[name])
    except ET.ParseError:
        return {}, name
    objs = {}
    for obj in root.iter():
        if _local(obj.tag) != "object":
            continue
        oid = obj.get("id")
        extr, parts = 1, []
        for child in obj:
            if _local(child.tag) == "metadata" and \
                    child.get("key") == "extruder":
                extr = int(child.get("value") or 1)
            elif _local(child.tag) == "part":
                pe = extr
                for m in child:
                    if _local(m.tag) == "metadata" and \
                            m.get("key") == "extruder":
                        pe = int(m.get("value") or extr)
                parts.append(pe)
        if oid is not None:
            objs[oid] = (extr, parts)
    return objs, name


def _tri_area(verts, tri):
    try:
        a = verts[int(tri.get("v1"))]
        b = verts[int(tri.get("v2"))]
        c = verts[int(tri.get("v3"))]
    except (KeyError, IndexError, TypeError, ValueError):
        return 1.0
    ux, uy, uz = (b[i] - a[i] for i in range(3))
    vx, vy, vz = (c[i] - a[i] for i in range(3))
    cx, cy, cz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
    return 0.5 * math.sqrt(cx * cx + cy * cy + cz * cz)


def _parse_meshes(root):
    """({object_id: [(area, paint_str|None)]}, {object_id: [(entry|None,
    component_objectid)]}) for one .model file."""
    meshes, components = {}, {}
    for obj in iter_elements(root, "object"):
        oid = obj.get("id")
        if oid is None:
            continue
        for child in obj:
            if _local(child.tag) == "mesh":
                verts = []
                tris = []
                for sub in child:
                    if _local(sub.tag) == "vertices":
                        for v in sub:
                            if _local(v.tag) == "vertex":
                                verts.append(tuple(
                                    float(v.get(ax) or 0)
                                    for ax in ("x", "y", "z")))
                    elif _local(sub.tag) == "triangles":
                        for t in sub:
                            if _local(t.tag) == "triangle":
                                tris.append((_tri_area(verts, t),
                                             t.get("paint_color")))
                meshes[oid] = tris
            elif _local(child.tag) == "components":
                comps = []
                for c in child:
                    if _local(c.tag) != "component":
                        continue
                    path = None
                    for ak, av in c.attrib.items():
                        if _local(ak) == "path":
                            path = av.lstrip("/")
                    comps.append((path, c.get("objectid")))
                components[oid] = comps
    return meshes, components


def fold_project(edict, roots, target):
    """Project-file path. Returns (report_part, changed_entries) or None
    when the file has no Bambu/Orca filament palette."""
    ps_name = _find_entry(edict, "metadata/project_settings.config")
    if ps_name is None:
        return None
    try:
        cfg = json.loads(edict[ps_name].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    palette = cfg.get("filament_colour")
    if not isinstance(palette, list) or not palette:
        return None
    n = len(palette)
    hexes = {i + 1: str(palette[i]) for i in range(n)}

    ms, ms_name = _parse_model_settings(edict)
    main_entry = _find_entry(edict, "3d/3dmodel.model") or \
        next(iter(roots), None)

    # Default filament per mesh: direct object extruder, else via the
    # component/part that references the mesh.
    all_meshes = {}   # (entry, oid) -> tris
    comp_default = {}  # (entry, oid) -> filament
    for entry, root in roots.items():
        meshes, components = _parse_meshes(root)
        for oid, tris in meshes.items():
            all_meshes[(entry, oid)] = tris
        if entry == main_entry:
            for parent_id, comps in components.items():
                p_extr, p_parts = ms.get(parent_id, (1, []))
                for idx, (path, coid) in enumerate(comps):
                    target_entry = path or entry
                    fil = p_parts[idx] if idx < len(p_parts) else p_extr
                    comp_default[(target_entry, coid)] = _norm_filament(fil)

    def default_filament(entry, oid):
        if (entry, oid) in comp_default:
            return comp_default[(entry, oid)]
        if oid in ms:
            return _norm_filament(ms[oid][0])
        return 1

    weights = Counter()
    warnings = []
    for (entry, oid), tris in all_meshes.items():
        dflt = default_filament(entry, oid)
        for area, paint in tris:
            if paint:
                try:
                    leaves = paint_leaves(decode_paint(paint))
                except ValueError:
                    warnings.append(f"undecodable paint_color in {entry}")
                    weights[dflt] += area
                    continue
                for state, frac in leaves:
                    f = state if 1 <= state <= n else dflt
                    weights[f] += area * frac
            else:
                weights[dflt] += area

    referenced = set()
    for extr, parts in ms.values():
        referenced.add(_norm_filament(extr))
        referenced.update(_norm_filament(p) for p in parts)
    used = sorted({f for f, w in weights.items() if w > 0}
                  | {f for f in referenced if 1 <= f <= n})
    if not used:
        used = list(range(1, n + 1))

    usage_hex = Counter()
    for f in used:
        usage_hex[hexes[f]] += weights[f]
    distinct = sorted({hexes[f] for f in used},
                      key=lambda c: (-usage_hex[c], c))
    if len(distinct) > target:
        clusters, rep = cluster_colours(distinct, usage_hex, target)
        reps = [rep(cl) for cl in clusters]
    else:
        clusters = [[c] for c in distinct]
        reps = distinct

    slot_of = {}
    survivors = []
    for si, cl in enumerate(clusters):
        members = [f for f in used if hexes[f] in cl]
        # Survivor filament carries the cluster's representative colour
        # (so the rewritten palette matches the report); among filaments
        # with that colour, the most-used one wins.
        rep_members = [f for f in members if hexes[f] == reps[si]] or members
        survivor = max(rep_members, key=lambda f: (weights[f], -f))
        survivors.append(survivor)
        for f in members:
            slot_of[f] = si + 1
    for f in range(1, n + 1):
        if f not in slot_of:  # unused filament: nearest slot by dE00
            slot_of[f] = min(
                range(1, len(reps) + 1),
                key=lambda s: delta_e00(hex_to_lab(hexes[f]),
                                        hex_to_lab(reps[s - 1])))

    merged = len(distinct) > target
    trimmed = n > len(reps)
    cluster_report = []
    for si, cl in enumerate(clusters):
        moves = []
        for f in used:
            if slot_of[f] == si + 1 and hexes[f] != reps[si]:
                moves.append({"from": hexes[f], "to": reps[si],
                              "from_filament": f,
                              "dE00": round(delta_e00(hex_to_lab(hexes[f]),
                                                      hex_to_lab(reps[si])), 2),
                              "uses": round(weights[f], 2)})
        cluster_report.append({"representative": reps[si],
                               "members": cl,
                               "total_uses": round(sum(usage_hex[c]
                                                       for c in cl), 2),
                               "merged_away": moves})
    report = {
        "format": "bambu-orca-project",
        "merged": merged,
        "trimmed_unused_filaments": trimmed,
        "input_colour_count": len(used),
        "palette_filaments": n,
        # When nothing changes, the file keeps its original palette order.
        "output_colours": reps if (merged or trimmed)
        else [hexes[f] for f in range(1, n + 1)],
        "clusters": cluster_report,
        "filament_slots": {str(f): slot_of[f] for f in range(1, n + 1)},
        "warnings": warnings,
    }
    changed = {}
    if not (merged or trimmed):
        return report, changed

    # Rewrite project_settings: every per-filament list (length == n)
    # takes the survivor filament's entry for each slot.
    new_cfg = {}
    for k, v in cfg.items():
        if isinstance(v, list) and len(v) == n:
            new_cfg[k] = [v[survivors[s] - 1] for s in range(len(reps))]
        else:
            new_cfg[k] = v
    changed[ps_name] = json.dumps(new_cfg, ensure_ascii=False).encode("utf-8")

    # Rewrite model_settings extruder metadata.
    if ms_name is not None:
        try:
            ms_root = ET.fromstring(edict[ms_name])
            for el in ms_root.iter():
                if _local(el.tag) == "metadata" and \
                        el.get("key") == "extruder":
                    f = _norm_filament(int(el.get("value") or 1))
                    el.set("value", str(slot_of.get(f, 1)))
            changed[ms_name] = ET.tostring(
                ms_root, encoding="UTF-8", xml_declaration=True)
        except ET.ParseError:
            warnings.append("model_settings.config unparseable; "
                            "extruders not remapped")

    # Rewrite paint_color attributes in every .model entry.
    paint_re = re.compile(rb'paint_color="([0-9A-Fa-f]+)"')

    def _repl(m):
        try:
            tree = decode_paint(m.group(1).decode("ascii"))
        except (ValueError, UnicodeDecodeError):
            return m.group(0)
        return b'paint_color="' + \
            encode_paint(remap_paint(tree, slot_of)).encode("ascii") + b'"'

    for entry in roots:
        new_data = paint_re.sub(_repl, edict[entry])
        if new_data != edict[entry]:
            changed[entry] = new_data
    report["paint_triangles_remapped"] = sum(
        len(paint_re.findall(edict[e])) for e in changed if e in roots)
    return report, changed


# --------------------------------------------------------------------------
# Top level
# --------------------------------------------------------------------------

def fold(input_path, output_path, target=4, report_path=None, dry_run=False):
    with zipfile.ZipFile(input_path) as zf:
        infos = zf.infolist()
        edict = {i.filename: zf.read(i.filename) for i in infos}

    roots = {}
    for name, data in edict.items():
        if name.lower().endswith(".model"):
            _register_namespaces(data)
            try:
                roots[name] = ET.fromstring(data)
            except ET.ParseError:
                pass
    if not roots:
        raise ValueError("no .model file found in 3MF archive")

    changed = {}
    proj = fold_project(edict, roots, target)

    # Core-spec colour groups across every .model entry.
    groups_by_key, kinds_by_entry, usage = {}, {}, Counter()
    for entry, root in roots.items():
        groups, kinds, u = analyse_root(root)
        kinds_by_entry[entry] = kinds
        for gid, cols in groups.items():
            groups_by_key[f"{entry}#{gid}"] = cols
        usage.update(u)
    core_plan = build_plan(groups_by_key, usage, target) \
        if groups_by_key else None

    if proj is None and not groups_by_key:
        raise ValueError(
            "no colour information found: this 3MF has neither a "
            "Bambu/Orca filament palette (project_settings.config) nor "
            "core colour groups (colorgroup/basematerials). Nothing to "
            "merge — check the file actually carries colours.")

    triangles_remapped = 0
    if core_plan and core_plan["merged"] and not dry_run:
        for entry, root in roots.items():
            triangles_remapped += apply_plan_root(
                root, core_plan, kinds_by_entry[entry], entry)
            changed[entry] = ET.tostring(
                root, encoding="UTF-8", xml_declaration=True)

    if proj is not None:
        report, proj_changed = proj
        report.update({
            "input": input_path,
            "target_colours": target,
            "colorgroups_found": len(groups_by_key),
            "triangles_remapped": triangles_remapped,
        })
        if not dry_run:
            changed.update(proj_changed)
    else:
        report = {
            "input": input_path,
            "target_colours": target,
            "format": "core-3mf",
            "merged": core_plan["merged"],
            "input_colour_count": len(core_plan["input_colours"]),
            "output_colours": core_plan["output_colours"],
            "clusters": core_plan["clusters"],
            "colorgroups_found": len(groups_by_key),
            "triangles_remapped": triangles_remapped,
        }

    did_change = bool(changed) and not dry_run
    if did_change:
        with zipfile.ZipFile(output_path, "w",
                             compression=zipfile.ZIP_DEFLATED) as out:
            for info in infos:
                out.writestr(info, changed.get(info.filename,
                                               edict[info.filename]))
        report["output"] = output_path
    elif not dry_run:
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
    try:
        report = fold(args.input, out, target=args.target,
                      report_path=args.report, dry_run=args.dry_run)
    except (ValueError, zipfile.BadZipFile) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if not report["merged"]:
        extra = " (unused palette filaments trimmed)" \
            if report.get("trimmed_unused_filaments") else ""
        print(f"No merge needed: {report['input_colour_count']} colour(s) "
              f"already fit in {args.target} slots.{extra}")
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
