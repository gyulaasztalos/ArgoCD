"""Offline tests for cvs.py's merge (no helm, no cluster, no network; needs yq and git).

Each directory under fixtures/ is one case:
  base.yaml      upstream values.yaml of the version the owner's file was copied from
  target.yaml    upstream values.yaml of the version to sync to
  mine.yaml      the owner's file (base plus customizations and comments)
  expected.yaml  the merged file the tool must produce (reviewed by hand)
  notes.txt      optional: lines that must appear among the merge NOTEs
  templates.txt  optional: keys the chart's templates read (`.Values.<key>`), one per line
  mode.txt       optional: `trimmed` runs the merge with --trimmed

Run:  python3 -m unittest discover -s .claude/skills/chart-values-sync/tests
Regenerate the golden files after an intended change, then review the diff:
  CVS_UPDATE_GOLDEN=1 python3 -m unittest discover -s .claude/skills/chart-values-sync/tests
"""

import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
SCRIPT = os.path.join(HERE, "..", "scripts", "cvs.py")

spec = importlib.util.spec_from_file_location("cvs", SCRIPT)
cvs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cvs)


class FakeChart:
    def __init__(self, case):
        self.app = case
        self.name = case
        self.values_path = f"fixtures/{case}/mine.yaml"
        self.version = "target"


def read(path):
    with open(path) as handle:
        return handle.read()


class MergeFixtures(unittest.TestCase):
    def setUp(self):
        self.saved = {name: getattr(cvs, name) for name in (
            "upstream_values_text", "upstream_flat", "parent_flat", "history_versions",
            "chart_dir", "template_mentions")}

    def tearDown(self):
        for name, func in self.saved.items():
            setattr(cvs, name, func)

    def use_case(self, case):
        directory = os.path.join(FIXTURES, case)
        texts = {version: read(os.path.join(directory, f"{version}.yaml")) for version in ("base", "target")}
        flats = {version: cvs.flatten(cvs.yaml_to_obj(text)) for version, text in texts.items()}
        cvs.upstream_values_text = lambda chart, version: texts[version]
        cvs.upstream_flat = lambda chart, version: flats[version]
        cvs.parent_flat = lambda chart, version: flats[version]
        cvs.history_versions = lambda chart, limit=40: ["target", "base"]
        cvs.chart_dir = lambda chart, version: directory
        mentions_path = os.path.join(directory, "templates.txt")
        mentioned = set(read(mentions_path).split()) if os.path.exists(mentions_path) else set()
        cvs.template_mentions = lambda chart_path, key_path: ".".join(map(str, key_path)) in mentioned
        return directory

    def test_fixtures(self):
        cases = sorted(entry for entry in os.listdir(FIXTURES)
                       if os.path.isdir(os.path.join(FIXTURES, entry)))
        self.assertTrue(cases, "no fixtures found")
        for case in cases:
            with self.subTest(case=case):
                directory = self.use_case(case)
                chart = FakeChart(case)
                mine = read(os.path.join(directory, "mine.yaml"))
                result = cvs.analyze_chart(chart, mine, "target")
                mode_path = os.path.join(directory, "mode.txt")
                trimmed = os.path.exists(mode_path) and read(mode_path).strip() == "trimmed"
                merged, notes = cvs.merged_text(chart, mine, result, trimmed=trimmed)

                # The merge must carry exactly the planned customizations.
                self.assertEqual(cvs.check_merge(mine, merged, result, chart), [])

                expected_path = os.path.join(directory, "expected.yaml")
                if os.environ.get("CVS_UPDATE_GOLDEN") or not os.path.exists(expected_path):
                    with open(expected_path, "w") as handle:
                        handle.write(merged)
                self.assertEqual(merged, read(expected_path), f"{case}: merged file differs from expected.yaml")

                notes_path = os.path.join(directory, "notes.txt")
                if os.path.exists(notes_path):
                    for wanted in read(notes_path).splitlines():
                        if wanted.strip():
                            self.assertTrue(any(wanted in note for note in notes),
                                            f"{case}: no NOTE containing {wanted!r} in {notes}")


if __name__ == "__main__":
    unittest.main()
