#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""
Tests for tools/check_sensor_again.py. Standard library only:

    python3 tools/tests/test_check_sensor_again.py

The small drivers below are written for the tests; the last test runs the
script over the whole SDK and expects no finding (guard for the class of
t30 sc1235, max_again 256410 between the entries 256041 and 256435).
"""

import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
TOOL = os.path.join(ROOT, "tools", "check_sensor_again.py")

DRIVER = """
struct again_lut sensor_again_lut[] = {
%(lut)s
};
struct tx_isp_sensor_attribute sensor_attr = {
	.max_again = %(cap)s,
};
unsigned int sensor_alloc_again(unsigned int isp_gain, unsigned char shift, unsigned int *sensor_again) {
	struct again_lut *lut = sensor_again_lut;
	while (lut->gain <= sensor_attr.max_again) {
		if (isp_gain == 0) {
			*sensor_again = lut[0].value;
			return lut[0].gain;
		} else if (isp_gain < lut->gain) {
			*sensor_again = (lut - 1)->value;
			return (lut - 1)->gain;
		} else {
			if ((lut->gain == sensor_attr.max_again) && (isp_gain >= lut->gain)) {
				*sensor_again = lut->value;
				return lut->gain;
			}
		}
		lut++;
	}
	return isp_gain;
}
static int sensor_probe(void) { sensor_attr.max_again = %(cap2)s; return 0; }
"""

LUT = "\t{0x10, 0},\n\t{0x20, 65536},\n\t{0xf0, 256041},\n\t{0xf1, 256435},"


def run(files):
    p = subprocess.run([sys.executable, "-I", TOOL, "--root", ROOT] + files,
                       capture_output=True, text=True)
    return p.returncode, p.stdout


class T(unittest.TestCase):
    def drv(self, **kw):
        kw.setdefault("lut", LUT)
        kw.setdefault("cap2", kw.get("cap"))
        d = tempfile.mkdtemp()
        f = os.path.join(d, "fx.c")
        with open(f, "w") as fh:
            fh.write(DRIVER % kw)
        return f

    def test_entry_is_clean(self):
        rc, out = run([self.drv(cap=256041)])
        self.assertEqual(rc, 0, out)

    def test_cap_between_entries(self):
        rc, out = run([self.drv(cap=256410)])  # the t30 sc1235 value
        self.assertEqual(rc, 1, out)
        self.assertIn("no-write max_again = 256410", out)
        self.assertIn("requests >= 256041", out)

    def test_probe_value_checked(self):
        rc, out = run([self.drv(cap=256041, cap2=262144)])
        self.assertEqual(rc, 1, out)
        self.assertIn("past-end max_again = 262144", out)

    def test_if0_entries_ignored(self):
        lut = "#if 0\n\t{0x7f, 300000},\n#endif\n" + LUT
        rc, out = run([self.drv(cap=300000, lut=lut)])
        self.assertEqual(rc, 1, out)
        self.assertIn("past-end", out)

    def test_sdk_tree(self):
        rc, out = run([])
        self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main()
