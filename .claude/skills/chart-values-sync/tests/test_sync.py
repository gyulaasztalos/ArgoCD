"""Offline tests for the unattended side: cvs.py's sync, downloads and redaction (no helm,
cluster or network; needs yq and git)."""

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "cvs.py")

spec = importlib.util.spec_from_file_location("cvs_sync", SCRIPT)
cvs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cvs)


class FakeChart:
    app = "demo"
    name = "demo-chart"
    repo = "https://charts.example.com"
    version = "2.0.0"
    values_path = "apps/demo/values.yaml"


BASE = """\
# -- Replicas
replicas: 1

# -- Log level
logLevel: info

# -- Resources
resources: {}
"""
TARGET = """\
# -- Replicas
replicas: 1

# -- Log level (debug, info, warn)
logLevel: warn

# -- Resources
resources: {}

# -- Metrics port
metricsPort: 9090
"""
MINE = """\
# -- Replicas
replicas: 3

# -- Log level
logLevel: info

# -- Resources
resources: {}
"""


class SyncPlan(unittest.TestCase):
    """sync_chart with upstream 1.0.0 = BASE and 2.0.0 = TARGET."""

    def plan(self, mine, target=TARGET, render=None, pinned="2.0.0"):
        texts = {"1.0.0": BASE, "2.0.0": target}
        flats = {version: cvs.flatten(cvs.yaml_to_obj(text)) for version, text in texts.items()}
        chart = FakeChart()
        chart.version = pinned
        render = render or (lambda _chart, _version, values: [
            {"kind": "ConfigMap", "metadata": {"name": "demo"}, "data": {"level": cvs.yaml_to_obj(values)["logLevel"]}}])
        with mock.patch.multiple(
                cvs, upstream_values_text=lambda _c, version: texts[version],
                upstream_flat=lambda _c, version: flats[version], parent_flat=lambda _c, version: flats[version],
                history_versions=lambda _c, limit=40: ["2.0.0", "1.0.0"], chart_dir=lambda _c, _v: HERE,
                template_mentions=lambda _p, _k: False, render=render):
            return cvs.sync_chart(chart, mine, False)

    def test_brings_in_upstream_changes_and_keeps_customizations(self):
        plan, merged = self.plan(MINE)
        self.assertEqual(plan["status"], "ready")
        self.assertEqual(merged, TARGET.replace("replicas: 1", "replicas: 3"))
        self.assertEqual(plan["render"], "changed")
        self.assertIn('logLevel: "info" -> "warn"', plan["changed_defaults"])
        self.assertIn("metricsPort = 9090", plan["new_keys"])

    def test_already_synced_file_is_left_alone(self):
        plan, merged = self.plan(MINE, pinned="1.0.0")
        self.assertEqual((plan["status"], merged), ("in-sync", None))

    def test_deliberate_edit_of_an_upstream_comment_survives(self):
        plan, merged = self.plan(MINE.replace("# -- Replicas\n", ""))
        self.assertEqual(plan["status"], "ready")
        self.assertNotIn("# -- Replicas", merged)
        self.assertIn("metricsPort: 9090", merged)

    def test_edit_on_a_changed_line_is_reported(self):
        plan, merged = self.plan(MINE.replace("# -- Log level\n", "# -- Log level, short\n"))
        self.assertEqual(plan["status"], "attention")
        self.assertIn("metricsPort: 9090", merged)

    def test_customized_key_removed_upstream_is_reported(self):
        plan, _merged = self.plan(MINE, target=TARGET.replace("# -- Replicas\nreplicas: 1\n\n", ""))
        self.assertEqual(plan["status"], "attention")
        self.assertIn("replicas = 3", plan["body"])

    def test_failing_render_is_reported(self):
        def broken(_chart, _version, _values):
            raise RuntimeError("helm template\nError: nope")
        plan, _merged = self.plan(MINE, render=broken)
        self.assertEqual((plan["status"], plan["render"]), ("attention", "failed"))
        self.assertIn("Error: nope", plan["body"])

    def test_objects_that_render_randomly_are_not_a_change(self):
        counter = iter(range(100))

        def random_render(_chart, _version, _values):
            return [{"kind": "ConfigMap", "metadata": {"name": "cert"}, "data": {"x": next(counter)}}]
        plan, _merged = self.plan(MINE, render=random_render)
        self.assertEqual(plan["render"], "identical")
        self.assertIn("ConfigMap /cert", plan["body"])


class Redaction(unittest.TestCase):
    def test_secret_values_never_reach_a_diff(self):
        def secret(value):
            return [{"kind": "Secret", "metadata": {"name": "s"}, "stringData": {"password": value}}]
        report, body = cvs.diff_renders(secret("old-password"), secret("new-password"))
        self.assertEqual(report, ["CHANGED  Secret /s"])
        self.assertNotIn("-password", "\n".join(body))


class CodeBlock(unittest.TestCase):
    def test_chart_text_cannot_leave_the_fence(self):
        block = cvs.code_block(["```", "@someone", "````"])
        self.assertEqual(block[0], "`" * 5)
        self.assertEqual(block[-1], block[0])

    def test_long_blocks_are_cut(self):
        self.assertEqual(len(cvs.code_block(["x"] * 1000)), cvs.BODY_BLOCK_LIMIT + 3)


class Downloads(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = folder.name
        for patch in (mock.patch.object(cvs, "WORK_ROOT", self.work), mock.patch.object(cvs.time, "sleep")):
            patch.start()
            self.addCleanup(patch.stop)
        self.pulls = 0

    def pull(self, failures, message="connection reset by peer"):
        """A `helm pull` that fails the given number of times, leaving a partial folder."""
        def run(cmd, check=True, input_text=None):
            self.pulls += 1
            folder = os.path.join(cmd[cmd.index("--untardir") + 1], FakeChart.name)
            os.makedirs(folder)
            open(os.path.join(folder, "Chart.yaml"), "w").close()
            if self.pulls <= failures:
                raise RuntimeError(f"helm pull\nError: {message}")
            open(os.path.join(folder, "values.yaml"), "w").close()
        return mock.patch.object(cvs, "run", run)

    def fetch(self):
        with contextlib.redirect_stderr(io.StringIO()):
            return cvs.chart_dir(FakeChart(), "1.0.0")

    def test_failed_download_is_retried(self):
        with self.pull(failures=2):
            self.assertTrue(os.path.isfile(os.path.join(self.fetch(), "values.yaml")))
        self.assertEqual(self.pulls, 3)

    def test_giving_up_leaves_nothing_in_the_cache(self):
        with self.pull(failures=99), self.assertRaises(RuntimeError) as caught:
            self.fetch()
        self.assertNotIsInstance(caught.exception, cvs.ChartVersionGone)
        self.assertEqual(os.listdir(os.path.join(self.work, "charts", FakeChart.name)), [])

    def test_missing_version_is_not_retried(self):
        for message in ('chart "x" version "1" not found in https://x.example repository',
                        'failed to perform "FetchReference" on source: registry/x:1: not found'):
            self.pulls = 0
            with self.pull(failures=99, message=message), self.assertRaises(cvs.ChartVersionGone):
                self.fetch()
            self.assertEqual(self.pulls, 1)

    def test_damaged_cache_entry_is_downloaded_again(self):
        os.makedirs(os.path.join(self.work, "charts", FakeChart.name, "1.0.0", FakeChart.name))
        with self.pull(failures=0):
            self.fetch()
        self.assertEqual(self.pulls, 1)

    def test_failed_download_of_a_candidate_stops_the_analysis(self):
        def flat(_chart, version):
            if version == "1.0.0":
                raise RuntimeError("download failed")
            return {("a",): 1}
        with mock.patch.multiple(cvs, history_versions=lambda _c: ["2.0.0", "1.0.0"], prefetch=lambda _c, _v: None,
                                 upstream_flat=flat, parent_flat=flat, upstream_values_text=lambda _c, _v: "a: 1\n"):
            with self.assertRaises(RuntimeError):
                cvs.analyze_chart(FakeChart(), "a: 1\n", "2.0.0")


class Environment(unittest.TestCase):
    def test_shallow_clone_is_refused(self):
        with mock.patch.object(cvs, "run", lambda cmd, check=True, input_text=None: "true\n"):
            with self.assertRaisesRegex(RuntimeError, "shallow"):
                cvs.history_versions(FakeChart())

    def test_offline_rendering_has_a_version_and_apis(self):
        with contextlib.redirect_stderr(io.StringIO()):
            info = cvs.offline_cluster_info()
        self.assertRegex(info["kube_version"], r"^1\.\d+\.\d+$")
        self.assertIn("monitoring.coreos.com/v1", info["api_versions"])

    def test_one_failing_app_does_not_stop_the_others(self):
        def charts(app):
            if app == "broken":
                raise RuntimeError("boom")
            return [FakeChart()]
        plan = {"base": "1", "version": "1", "status": "in-sync"}
        with tempfile.TemporaryDirectory() as out, mock.patch.multiple(
                cvs, load_charts=charts, values_source=lambda _c, _r: "", sync_chart=lambda _c, _v, _t: (plan, None)):
            args = mock.Mock(apps=["broken", "fine"], out=out)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    cvs.cmd_sync(args)
            self.assertIn("broken", str(caught.exception))
            with open(os.path.join(out, "fine--demo-chart.json")) as handle:
                self.assertEqual(json.load(handle), plan)


if __name__ == "__main__":
    unittest.main()
