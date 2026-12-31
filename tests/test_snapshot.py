import subprocess
import unittest
from unittest import mock

from colophon import grimmory

# What `mariadb -N -r` prints for a subtitle carrying double quotes; JSON_OBJECT
# escapes them as \", and raw output must hand that through unchanged.
RAW_JSON = ('{"title": "Hooked", "subtitle": "Workbook for Nir Eyal\'s \\"Hooked\\"", '
            '"series_name": null}\n')


class SnapshotTest(unittest.TestCase):
    def test_quoted_value_parses_and_reads_raw(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            out = (RAW_JSON if "JSON_OBJECT" in argv[-1]
                   else '["Business", "Self-Help"]\n' if "category" in argv[-1] else "Nir Eyal\n")
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        with mock.patch.object(grimmory.subprocess, "run", side_effect=fake_run):
            snap = grimmory.snapshot(789)
        self.assertEqual(snap["subtitle"], 'Workbook for Nir Eyal\'s "Hooked"')
        self.assertEqual(snap["authors"], "Nir Eyal")
        self.assertEqual(snap["categories"], ["Business", "Self-Help"])
        self.assertIn("-r", calls[0])
        self.assertNotIn("-r", calls[1])


if __name__ == "__main__":
    unittest.main()
