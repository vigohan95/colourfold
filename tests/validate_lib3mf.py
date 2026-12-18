#!/usr/bin/env python3
"""Independent validation of ColourFold outputs with lib3mf (3MF Consortium library).
Reads input/output 3MF pairs, compares geometry (vertices+triangles) exactly,
counts colour/material resources and per-triangle property indices."""
import json, sys
from pathlib import Path
import lib3mf

def load(path):
    wrapper = lib3mf.Wrapper()
    model = wrapper.CreateModel()
    reader = model.QueryReader("3mf")
    reader.ReadFromFile(str(path))
    meshes = []
    it = model.GetMeshObjects()
    while it.MoveNext():
        m = it.GetCurrentMeshObject()
        verts = [(v.Coordinates[0], v.Coordinates[1], v.Coordinates[2]) for v in m.GetVertices()]
        tris = []
        props = set()
        for i in range(m.GetTriangleCount()):
            t = m.GetTriangle(i)
            tris.append((t.Indices[0], t.Indices[1], t.Indices[2]))
        # per-triangle properties if present
        try:
            for i in range(m.GetTriangleCount()):
                p = m.GetTriangleProperties(i)
                props.add((p.ResourceID, p.PropertyIDs[0], p.PropertyIDs[1], p.PropertyIDs[2]))
        except Exception:
            pass
        meshes.append({"name": m.GetName(), "vertices": verts, "triangles": tris,
                       "triangle_properties": sorted(props)})
    cg = []
    it2 = model.GetColorGroups()
    while it2.MoveNext():
        g = it2.GetCurrentColorGroup()
        cg.append({"id": g.GetResourceID(), "count": g.GetCount()})
    bmg = []
    it3 = model.GetBaseMaterialGroups()
    while it3.MoveNext():
        g = it3.GetCurrentBaseMaterialGroup()
        bmg.append({"id": g.GetResourceID(), "count": g.GetCount()})
    build_items = 0
    it4 = model.GetBuildItems()
    while it4.MoveNext():
        build_items += 1
    return {"meshes": meshes, "color_groups": cg, "base_material_groups": bmg,
            "build_items": build_items}

def check_pair(inp, outp):
    a, b = load(inp), load(outp)
    geom_equal = (
        len(a["meshes"]) == len(b["meshes"]) and
        all(ma["vertices"] == mb["vertices"] and ma["triangles"] == mb["triangles"]
            for ma, mb in zip(a["meshes"], b["meshes"])))
    return {
        "input": str(inp), "output": str(outp),
        "input_meshes": len(a["meshes"]), "output_meshes": len(b["meshes"]),
        "input_vertices": sum(len(m["vertices"]) for m in a["meshes"]),
        "output_vertices": sum(len(m["vertices"]) for m in b["meshes"]),
        "input_triangles": sum(len(m["triangles"]) for m in a["meshes"]),
        "output_triangles": sum(len(m["triangles"]) for m in b["meshes"]),
        "geometry_exact_equal": geom_equal,
        "input_color_groups": a["color_groups"], "output_color_groups": b["color_groups"],
        "input_base_material_groups": a["base_material_groups"],
        "output_base_material_groups": b["base_material_groups"],
        "output_triangle_property_sets": [m["triangle_properties"] for m in b["meshes"]],
        "output_build_items": b["build_items"],
    }

pairs = [
    ("/home/hatch/workspace/proactivity/colourfold-tryit-2026-12-16/sunset-8colour.3mf",
     "/home/hatch/workspace/proactivity/colourfold-tryit-2026-12-16/sunset-8colour_4colour.3mf"),
]
tests = Path("/home/hatch/workspace/parallel-projects/snapmaker-colourfold/tests")
for inp in sorted(tests.glob("test*.3mf")):
    if "_out" in inp.name:
        continue
    outp = tests / (inp.stem + "_out.3mf")
    if outp.exists():
        pairs.append((str(inp), str(outp)))

results = []
for inp, outp in pairs:
    try:
        r = check_pair(inp, outp)
        r["lib3mf_read"] = "ok"
    except Exception as e:
        r = {"input": inp, "output": outp, "lib3mf_read": f"FAILED: {e}"}
    results.append(r)
    print(json.dumps(r, ensure_ascii=False))

out = Path(__file__).with_name("lib3mf-validation.json")
out.write_text(json.dumps(results, indent=2, ensure_ascii=False))
ok = all(r.get("lib3mf_read") == "ok" and r.get("geometry_exact_equal") for r in results)
print("ALL_OK" if ok else "CHECK_FAILURES", len(results), "pairs")
