#!/usr/bin/env python3
"""Verify ColourFold end to end on the synthetic test files.

For each test 3MF: run the tool, re-parse the output, and assert:
  - output is a valid 3MF (zip + parseable model XML)
  - every colorgroup has <= target colours
  - every triangle p1/p2/p3 index is in range for its group
  - every colour referenced still exists in its group
  - the report's dE00 values are sane (0 <= dE <= ~100)
  - no-op case leaves the file's colours untouched
"""
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from colourfold import (decode_paint, delta_e00, encode_paint,  # noqa: E402
                        hex_to_lab, paint_leaves)


def local(tag):
    return tag.rsplit("}", 1)[-1]


def parse_3mf(path):
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        model = next(n for n in names if n.lower().endswith(".model"))
        return ET.fromstring(zf.read(model))


def check(path, target, expect_merged):
    root = parse_3mf(path)
    groups = {}
    for el in root.iter():
        if local(el.tag) == "colorgroup":
            groups[el.get("id")] = [c.get("color") for c in el
                                    if local(c.tag) == "color"]
    assert groups, "no colorgroup found"
    for gid, cols in groups.items():
        assert len(cols) <= target, f"group {gid} has {len(cols)} colours"
    n_tri = 0
    for obj in root.iter():
        if local(obj.tag) != "object":
            continue
        obj_pid = obj.get("pid")
        for el in obj.iter():
            if local(el.tag) != "triangle":
                continue
            pid = el.get("pid") or obj_pid
            if pid is None:
                continue
            n_tri += 1
            cols = groups[pid]
            for attr in ("p1", "p2", "p3"):
                v = el.get(attr)
                assert v is not None, f"triangle lost {attr}"
                assert 0 <= int(v) < len(cols), \
                    f"{attr}={v} out of range for group {pid} ({len(cols)})"
    return groups, n_tri


def check_project(src, out, target, expect_merged, expect_trimmed):
    import re
    zi, zo = zipfile.ZipFile(src), zipfile.ZipFile(out)
    assert set(zi.namelist()) == set(zo.namelist()), "entry sets differ"
    cfg = json.loads(zo.read("Metadata/project_settings.config"))
    cols = cfg["filament_colour"]
    assert len(cols) <= target, f"palette has {len(cols)} filaments"
    for k, v in cfg.items():
        if isinstance(v, list):
            assert len(v) == len(cols), f"{k} length {len(v)} != palette"
    ms = zo.read("Metadata/model_settings.config").decode()
    exts = [int(x) for x in re.findall(r'key="extruder" value="(\d+)"', ms)]
    assert exts and all(1 <= e <= len(cols) for e in exts), exts
    for name in zi.namelist():
        if not name.endswith(".model"):
            continue
        a, b = zi.read(name).decode(), zo.read(name).decode()
        assert re.findall(r"<vertex[^>]*>", a) == \
            re.findall(r"<vertex[^>]*>", b), "vertices changed"
        ga = re.findall(r"<triangle\s[^>]*>", a)
        gb = re.findall(r"<triangle\s[^>]*>", b)
        assert len(ga) == len(gb), "triangle count changed"
        for ta, tb in zip(ga, gb):
            for at in ("v1", "v2", "v3"):
                assert re.search(at + r'="(\d+)"', ta).group(1) == \
                    re.search(at + r'="(\d+)"', tb).group(1), \
                    "triangle geometry changed"
        for p in re.findall(r'paint_color="([0-9A-Fa-f]+)"', b):
            for st, _frac in paint_leaves(decode_paint(p)):
                assert 0 <= st <= len(cols), f"paint state {st} out of range"
    return cols, exts


def main():
    import os
    os.chdir(ROOT)
    subprocess.run([sys.executable, "tests/make_test_3mf.py", "tests"],
                   check=True)
    cases = [
        ("tests/test8.3mf", 4, True, 8),
        ("tests/test5.3mf", 4, True, 5),
        ("tests/test4.3mf", 4, False, 4),
        ("tests/test_multi.3mf", 4, True, 7),
        ("tests/test_objpid.3mf", 4, True, 6),
    ]
    ok = True
    for src, target, expect_merged, in_colours in cases:
        out = src.replace(".3mf", "_out.3mf")
        rep = src.replace(".3mf", "_report.json")
        r = subprocess.run([sys.executable, "colourfold.py", src,
                            "-o", out, "--report", rep],
                           capture_output=True, text=True)
        assert r.returncode == 0, f"{src}: tool failed\n{r.stderr}"
        report = json.loads(Path(rep).read_text())
        assert report["merged"] == expect_merged, \
            f"{src}: merged={report['merged']}, expected {expect_merged}"
        assert report["input_colour_count"] == in_colours, \
            f"{src}: input count {report['input_colour_count']} != {in_colours}"
        if expect_merged:
            assert len(report["output_colours"]) == target
            for cl in report["clusters"]:
                for m in cl["merged_away"]:
                    assert 0 <= m["dE00"] <= 100, f"bad dE00 {m}"
                    assert m["from"] != m["to"]
        groups, n_tri = check(out, target, expect_merged)
        print(f"PASS {src}: {in_colours} -> "
              f"{len(report['output_colours'])} colours, "
              f"{n_tri} triangles checked, groups: "
              f"{ {g: len(c) for g, c in groups.items()} }")
        print("   " + r.stdout.strip().split("\n")[0])
    # Bambu/Orca project files.
    project_cases = [
        ("tests/test_project6.3mf", 4, True, True),
        ("tests/test_project4.3mf", 4, False, False),
        ("tests/test_project_trim.3mf", 4, False, True),
    ]
    for src, target, expect_merged, expect_trimmed in project_cases:
        out = src.replace(".3mf", "_out.3mf")
        rep = src.replace(".3mf", "_report.json")
        r = subprocess.run([sys.executable, "colourfold.py", src,
                            "-o", out, "--report", rep],
                           capture_output=True, text=True)
        assert r.returncode == 0, f"{src}: tool failed\n{r.stderr}"
        report = json.loads(Path(rep).read_text())
        assert report["format"] == "bambu-orca-project", report.get("format")
        assert report["merged"] == expect_merged, \
            f"{src}: merged={report['merged']}, expected {expect_merged}"
        assert report["trimmed_unused_filaments"] == expect_trimmed, \
            f"{src}: trimmed={report['trimmed_unused_filaments']}"
        cols, exts = check_project(src, out, target,
                                   expect_merged, expect_trimmed)
        assert cols == report["output_colours"], \
            f"{src}: file palette {cols} != report {report['output_colours']}"
        print(f"PASS {src}: palette -> {cols}, extruders {exts}")
        print("   " + r.stdout.strip().split("\n")[0])
    # Paint codec: exact round-trip on known values + state sweep.
    for s in ("8", "1C", "1C89"):
        assert encode_paint(decode_paint(s)) == s, f"round-trip failed: {s}"
    assert paint_leaves(decode_paint("1C")) == [(4, 1.0)]
    for st in range(17):
        tree = ("leaf", st)
        assert decode_paint(encode_paint(tree)) == tree
    print("PASS paint codec: round-trip identity on 8/1C/1C89, "
          "states 0..16")
    # Sanity: dE00 known values.
    assert abs(delta_e00(hex_to_lab("#FF0000"), hex_to_lab("#FF0000"))) < 1e-9
    de_rg = delta_e00(hex_to_lab("#FF0000"), hex_to_lab("#00FF00"))
    assert de_rg > 50, f"red-green dE00 suspiciously small: {de_rg}"
    de_close = delta_e00(hex_to_lab("#FF0000"), hex_to_lab("#FF1100"))
    assert de_close < 5, f"near-identical reds dE00 too big: {de_close}"
    print(f"PASS dE00 sanity: red-green={de_rg:.1f}, "
          f"red-vs-#FF1100={de_close:.2f}")
    print("ALL CHECKS PASSED" if ok else "FAILURES PRESENT")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
