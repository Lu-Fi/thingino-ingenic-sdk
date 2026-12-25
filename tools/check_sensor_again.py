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
walks and every value the driver assigns to the bound field
(max_again / max_again_short), and runs the loop for the requests that
matter (0, each entry and its neighbours, the cap and above).

The gain column is found by name in the table's struct, so tables with
more fields per row work too.  Caps may be decimal or hex.

Findings:
  no-write   a request returns without writing the gain code
  past-end   the loop reads past the last table entry
  unchecked  a loop of this form the script cannot model (table, struct
             or cap not readable); it counts as a failure, never as clean

Exit status: 0 = every loop checked and clean, 1 = findings or unchecked
loops, 2 = usage error.
"""

import argparse
import os
import re
import sys

TREES = ("3.10.14/sensor-src", "4.4.94/sensor-src", "7.x/sensor-src")

LOOP = re.compile(r"while\s*\(\s*lut->gain\s*<=\s*(\w+)\.(max_again\w*)\s*\)")
LUTPTR = re.compile(r"struct\s+(\w+)\s*\*\s*lut\s*=\s*&?\s*(\w+)")
CAPHIT = r"lut->gain\s*==\s*{attr}\.{field}\b"
STRUCT = re.compile(r"struct\s+(\w+)\s*\{([^{}]*)\}\s*;")
TABLE = re.compile(r"struct\s+(\w+)\s+(\w+)\s*\[\s*\w*\s*\]\s*=\s*\{")
ROW = re.compile(r"\{([^{}]*)\}")
ASSIGN = r"\.{field}\s*=\s*([^,;]+)[,;]"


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


def fields(src):
    """struct name -> list of member names (in order)."""
    out = {}
    for m in STRUCT.finditer(src):
        names = []
        for decl in m.group(2).split(";"):
            decl = decl.strip()
            if not decl:
                continue
            for part in decl.split(","):
                w = re.findall(r"(\w+)\s*(?:\[[^]]*\])?\s*$", part.strip())
                names.append(w[0] if w else None)
        out[m.group(1)] = names
    return out


def tables(src):
    """table name -> (struct name, list of gain values or None if unparsable)."""
    fl = fields(src)
    out = {}
    for m in TABLE.finditer(src):
        sname, tname = m.group(1), m.group(2)
        end = src.find("};", m.end())
        names = fl.get(sname)
        gains = None
        if names and "gain" in names:
            gi = names.index("gain")
            gains = []
            for row in ROW.findall(src[m.end():end]):
                cells = [c.strip() for c in row.split(",") if c.strip()]
                try:
                    if len(cells) != len(names):
                        raise ValueError(row)
                    gains.append(cnum(cells[gi]))
                except ValueError:
                    gains = None
                    break
        out[tname] = (sname, gains)
    return out


def cnum(tok):
    """C integer or float literal as the unsigned int member gets it."""
    try:
        return int(tok, 0)
    except ValueError:
        if re.fullmatch(r"\d+\.\d*(?:[eE][-+]?\d+)?[fF]?", tok):
            return int(float(tok.rstrip("fF")))  # C truncates toward zero
        raise


def caps(src, field, seen=()):
    """Values assigned to <attr>.<field>: (sorted ints, list of unreadable right-hand sides).

    A field that is never assigned keeps its static zero (cap 0).  A plain
    copy of another max_again field takes that field's values, a copy of
    itself is a no-op, and 'lut[...].gain' is an entry of the walked table
    by construction.  The vendor placeholder 'xxxx' (it would not compile;
    it only sits in '#ifdef SENSOR_WDR_2_FRAME' branches that no file
    enables) is ignored.
    """
    vals, bad = set(), []
    for rhs in re.findall(ASSIGN.format(field=field), src):
        rhs = rhs.strip()
        try:
            vals.add(int(rhs, 0))
            continue
        except ValueError:
            pass
        if re.fullmatch(r"x+", rhs) or re.fullmatch(r"lut\[[^]]*\]\.gain", rhs):
            continue
        ref = re.fullmatch(r"\w+\.(max_again\w*)", rhs)
        if ref and ref.group(1) == field:
            continue
        if ref and ref.group(1) not in seen:
            v, b = caps(src, ref.group(1), seen + (field,))
            vals.update(v)
            bad += b
        else:
            bad.append(rhs)
    if not vals and not bad:
        vals.add(0)
    return sorted(vals), bad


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
    """Returns (findings, checked loop count, skipped loops)."""
    src = strip_comments(open(path, errors="replace").read())
    tabs = tables(src)
    found, skipped, checked = [], [], 0
    for m in LOOP.finditer(src):
        attr, field = m.group(1), m.group(2)
        line = src.count("\n", 0, m.start()) + 1
        head = src[max(0, m.start() - 400):m.start()]
        body = src[m.end():m.end() + 800]
        ptrs = LUTPTR.findall(head)

        def skip(why):
            skipped.append((rel, line, field, why))

        if not ptrs:
            skip("no 'struct ... *lut = table' before the loop")
            continue
        sname, tname = ptrs[-1]
        if tname not in tabs:
            skip("table %s not found" % tname)
            continue
        if not re.search(CAPHIT.format(attr=attr, field=field), body):
            skip("loop body has no 'lut->gain == %s.%s' exit" % (attr, field))
            continue
        lut = tabs[tname][1]
        if not lut:
            skip("table %s (struct %s) has no readable gain column" % (tname, sname))
            continue
        cvals, bad = caps(src, field)
        if bad:
            skip("%s set from an expression: %s" % (field, "; ".join(bad)))
            continue
        checked += 1
        for cap in cvals:
            nowrite = [g for g in probes(lut, cap) if run(lut, cap, g) == (False, False)]
            past = [g for g in probes(lut, cap) if run(lut, cap, g)[1]]
            if past:
                found.append((rel, line, field, cap, "past-end",
                              "cap above the last entry %d" % lut[-1]))
            elif nowrite:
                lo = max(v for v in lut if v <= cap)
                hi = min((v for v in lut if v > cap), default=None)
                found.append((rel, line, field, cap, "no-write",
                              "not an entry (between %d and %s), requests >= %d" % (lo, hi, min(nowrite))))
    return found, checked, skipped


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
    findings, skipped, checked = [], [], 0
    for f in sorted(files):
        fd, n, sk = check_file(f, os.path.relpath(f, a.root))
        findings += fd
        checked += n
        skipped += sk
    for rel, line, field, cap, kind, why in findings:
        print("%s:%d: %s %s = %d: %s" % (rel, line, kind, field, cap, why))
    for rel, line, field, why in skipped:
        print("%s:%d: unchecked %s: %s" % (rel, line, field, why))
    print("check_sensor_again: %d files, %d loops checked, %d unchecked, %d findings"
          % (len(files), checked, len(skipped), len(findings)))
    return 1 if findings or skipped else 0


if __name__ == "__main__":
    sys.exit(main())
