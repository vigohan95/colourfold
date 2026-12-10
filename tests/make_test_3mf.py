#!/usr/bin/env python3
"""Build synthetic multicolour 3MF files for testing ColourFold.

Each file has small cube objects whose triangles reference a <colorgroup>
with N colours, the way OrcaSlicer/Bambu Studio export multicolour 3MFs.
"""
import sys
import zipfile
from xml.etree import ElementTree as ET

NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
ET.register_namespace("", NS)

MODEL_TMPL = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US"
 xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <metadata name="Application">ColourFold test generator</metadata>
  <resources>
    {groups}
    {objects}
  </resources>
  <build>
    {items}
  </build>
</model>
"""

# Unit cube, 8 vertices, 12 triangles.
VERTS = [(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0),
         (0, 0, 10), (10, 0, 10), (10, 10, 10), (0, 10, 10)]
TRIS = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (1, 2, 6), (1, 6, 5), (3, 0, 4), (3, 4, 7)]


def cube_object(oid, group_id, colours, offset=(0, 0, 0), pid_per_tri=True):
    """One cube object. Triangles cycle through the colour indices so every
    colour in the group gets used."""
    ox, oy, oz = offset
    verts = "\n".join(
        f'<vertex x="{x + ox}" y="{y + oy}" z="{z + oz}"/>'
        for x, y, z in VERTS)
    tris = []
    for i, (a, b, c) in enumerate(TRIS):
        ci = i % len(colours)
        if pid_per_tri:
            tris.append(
                f'<triangle v1="{a}" v2="{b}" v3="{c}" pid="{group_id}" '
                f'p1="{ci}" p2="{(ci + 1) % len(colours)}" '
                f'p3="{(ci + 2) % len(colours)}"/>')
        else:
            tris.append(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>')
    pid_attr = f' pid="{group_id}"' if not pid_per_tri else ""
    return (f'<object id="{oid}" type="model"{pid_attr}>'
            f"<mesh><vertices>{verts}</vertices>"
            f"<triangles>{''.join(tris)}</triangles></mesh></object>")


def colorgroup(gid, colours):
    inner = "".join(f'<color color="{c}"/>' for c in colours)
    return f'<colorgroup id="{gid}">{inner}</colorgroup>'


def build(path, colour_sets, cubes_per_group=1, pid_per_tri=True):
    """colour_sets: list of colour lists, one colorgroup per list."""
    groups, objects, items = [], [], []
    oid = 1
    for gi, colours in enumerate(colour_sets):
        gid = 100 + gi
        groups.append(colorgroup(gid, colours))
        for k in range(cubes_per_group):
            objects.append(cube_object(oid, gid, colours,
                                       offset=(k * 20, gi * 20, 0),
                                       pid_per_tri=pid_per_tri))
            items.append(f'<item objectid="{oid}"/>')
            oid += 1
    model = MODEL_TMPL.format(groups="\n".join(groups),
                              objects="\n".join(objects),
                              items="\n".join(items))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml",
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<Types xmlns="http://schemas.openxmlformats.org/'
                    'package/2006/content-types">'
                    '<Default Extension="model" ContentType="application/'
                    'vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
                    '<Default Extension="rels" ContentType="application/'
                    'vnd.openxmlformats-package.relationships+xml"/>'
                    '</Types>')
        zf.writestr("3D/3dmodel.model", model)
        zf.writestr("_rels/.rels",
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<Relationships xmlns="http://schemas.openxmlformats.'
                    'org/package/2006/relationships">'
                    '<Relationship Type="http://schemas.microsoft.com/'
                    '3dmanufacturing/2013/01/3dmodel" Target="/3D/'
                    '3dmodel.model" Id="rel0"/></Relationships>')


if __name__ == "__main__":
    import os
    outdir = sys.argv[1] if len(sys.argv) > 1 else "."
    os.makedirs(outdir, exist_ok=True)
    # 8 colours: reds/oranges cluster, greens cluster, blues cluster.
    build(os.path.join(outdir, "test8.3mf"), [[
        "#FF0000", "#FF4500", "#FFA500", "#FFD700",
        "#008000", "#00BFFF", "#0000FF", "#8B00FF"]], cubes_per_group=2)
    # 5 colours -> 4.
    build(os.path.join(outdir, "test5.3mf"), [[
        "#FF0000", "#FF6347", "#00FF00", "#0000FF", "#FFFF00"]])
    # 4 colours -> no-op.
    build(os.path.join(outdir, "test4.3mf"), [[
        "#FF0000", "#00FF00", "#0000FF", "#FFFF00"]])
    # Two colorgroups sharing some colours, 6 distinct total.
    build(os.path.join(outdir, "test_multi.3mf"), [
        ["#FF0000", "#FF4500", "#FFA500", "#FFFF00"],
        ["#FF0000", "#00FF00", "#0000FF", "#8B00FF"]])
    # Object-level pid only: 6 single-colour objects, each its own group.
    # Triangles carry no pid/p1/p2/p3 (spec default: colour index 0).
    build(os.path.join(outdir, "test_objpid.3mf"), [
        ["#FF0000"], ["#FF4500"], ["#FFA500"],
        ["#00FF00"], ["#0000FF"], ["#8B00FF"]], pid_per_tri=False)
    print("test files written to", outdir)
