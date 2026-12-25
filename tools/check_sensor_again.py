#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""
check_sensor_again.py - check the gain-table cap of every sensor driver.

Run from the root of ingenic-sdk (or pass --root). Read-only.

Most drivers map the ISP gain to a sensor gain code with this loop:

    struct again_lut *lut = sensor_again_lut;
    while (lut->gain <= sensor_attr.max_again) {
        if (isp_gain == 0) { *sensor_again = lut[0].value; return ...; }
        else if (isp_gain < lut->gain) { *sensor_again = (lut - 1)->value; ... }
        else if ((lut->gain == sensor_attr.max_again) && (isp_gain >= lut->gain)) {
            *sensor_again = lut->value; return lut->gain;
        }
        lut++;
    }
    return isp_gain;

The loop only ends cleanly if max_again is a table entry.  If it lies
between two entries, every request from the lower entry up leaves the loop
without writing *sensor_again (the caller then sends its preset, usually
gain code 0, to the sensor) and returns the raw request.  If it lies above
the last entry, the loop walks past the end of the table.

The script finds every function with this loop form, takes the table it
walks and every numeric value the driver assigns to the bound field
(max_again / max_again_short), and runs the loop for the requests that
matter (0, each entry and its neighbours, the cap and above).

Findings:
  no-write   a request returns without writing the gain code
  past-end   the loop reads past the last table entry

Exit status: 0 = no finding, 1 = findings, 2 = usage error.
"""

import argparse
import os
import re
import sys

TREES = ("3.10.14/sensor-src", "4.4.94/sensor-src", "7.x/sensor-src")

LOOP = re.compile(r"while\s*\(\s*lut->gain\s*<=\s*(\w+)\.(max_again\w*)\s*\)")
LUTPTR = re.compile(r"struct\s+again_lut\s*\*\s*lut\s*=\s*&?\s*(\w+)")
CAPHIT = r"lut->gain\s*==\s*{attr}\.{field}\b"
ENTRY = re.compile(r"\{\s*(0x[0-9a-fA-F]+|\d+)\s*,\s*(\d+)\s*\}")


def strip_comments(src):
    src = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), src, flags=re.S)
    src = re.sub(r"//[^\n]*", "", src)
    return drop_if0(src)


def drop_if0(src):
    """Blank '#if 0' branches (line numbers are kept)."""
    out, depth, dead = [], 0, 0  # dead = depth of the '#if 0' being skipped
    for ln in src.split("\n"):
        s = ln.strip()
        if re.match(r"#\s*if", s):
            depth += 1
            if not dead and re.match(r"#\s*if\s+0\b", s):
                dead = depth
                ln = ""
        elif re.match(r"#\s*(else|elif)\b", s) and dead == depth:
            dead = 0
            ln = ""
        elif re.match(r"#\s*endif\b", s):
            if dead == depth:
                dead = 0
                ln = ""
            depth -= 1
        out.append("" if dead else ln)
    return "\n".join(out)


def tables(src):
    out = {}
    for m in re.finditer(r"struct\s+again_lut\s+(\w+)\s*\[\s*\w*\s*\]\s*=\s*\{", src):
        end = src.find("};", m.end())
        out[m.group(1)] = [int(g) for _, g in ENTRY.findall(src[m.end():end])]
    return out


def caps(src, field):
    return sorted({int(v) for v in re.findall(r"\." + field + r"\s*=\s*(\d+)\s*[,;]", src)})


def run(lut, cap, g):
    """Model of the loop. Returns (written, past_end)."""
    i = 0
    while True:
        if i >= len(lut):
            return False, True
        if not lut[i] <= cap:
            return False, False
        if g == 0:
            return True, False
        if g < lut[i]:
            return True, False
        if lut[i] == cap and g >= lut[i]:
            return True, False
        i += 1


def probes(lut, cap):
    p = {0, cap, cap + 1, cap * 2, 0xffffffff}
    for v in lut:
        p.update((v - 1, v, v + 1))
    return sorted(x for x in p if x >= 0)


def check_file(path, rel):
    src = strip_comments(open(path, errors="replace").read())
    tabs = tables(src)
    found = []
    for m in LOOP.finditer(src):
        attr, field = m.group(1), m.group(2)
        head = src[max(0, m.start() - 400):m.start()]
        ptrs = LUTPTR.findall(head)
        body = src[m.end():m.end() + 800]
        if not ptrs or ptrs[-1] not in tabs:
            continue
        if not re.search(CAPHIT.format(attr=attr, field=field), body):
            continue
        lut = tabs[ptrs[-1]]
        if not lut:
            continue
        for cap in caps(src, field):
            nowrite = [g for g in probes(lut, cap) if run(lut, cap, g) == (False, False)]
            past = [g for g in probes(lut, cap) if run(lut, cap, g)[1]]
            line = src.count("\n", 0, m.start()) + 1
            if past:
                found.append((rel, line, field, cap, "past-end",
                              "cap above the last entry %d" % lut[-1]))
            elif nowrite:
                lo = max(v for v in lut if v <= cap)
                hi = min((v for v in lut if v > cap), default=None)
                found.append((rel, line, field, cap, "no-write",
                              "not an entry (between %d and %s), requests >= %d" % (lo, hi, min(nowrite))))
    return found


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--root", default=".")
    ap.add_argument("files", nargs="*", help="driver files (default: every sensor-src tree)")
    a = ap.parse_args(argv)
    files = a.files
    if not files:
        files = []
        for t in TREES:
            d = os.path.join(a.root, t)
            if not os.path.isdir(d):
                continue
            for dp, _, fn in os.walk(d):
                files += [os.path.join(dp, f) for f in fn if f.endswith(".c")]
    findings = []
    for f in sorted(files):
        findings += check_file(f, os.path.relpath(f, a.root))
    for rel, line, field, cap, kind, why in findings:
        print("%s:%d: %s %s = %d: %s" % (rel, line, kind, field, cap, why))
    print("check_sensor_again: %d files, %d findings" % (len(files), len(findings)))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
