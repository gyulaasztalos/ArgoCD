"""Tests for open-sync-prs.sh against a local git remote and a stand-in for gh."""

import json
import os
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "open-sync-prs.sh")
BRANCH = "values-sync/demo-demo-chart"
VALUES = "apps/demo/values.yaml"

# Keeps the pull requests in $GH_STATE and answers the few gh calls the script makes. The
# --jq filters are not run: each call gets the output its filter would print.
FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
path = os.environ["GH_STATE"]
prs = json.load(open(path)) if os.path.exists(path) else []
def value(flag):
    return args[args.index(flag) + 1]
if args[:2] == ["pr", "list"]:
    found = [pr for pr in prs if pr["head"] == value("--head")]
    if value("--state") == "open":
        print("".join(str(pr["number"]) for pr in found if pr["state"] == "open"))
    else:
        print("\n".join(pr["title"] for pr in found if pr["state"] == "closed"))
elif args[:2] == ["pr", "create"]:
    if os.environ.get("GH_FAIL") == value("--head"):
        sys.exit("GitHub Actions is not permitted to create or approve pull requests")
    prs.append({"number": len(prs) + 1, "state": "open", "head": value("--head"), "title": value("--title"),
                "body": open(value("--body-file")).read(), "draft": "--draft" in args})
elif args[:2] == ["pr", "close"]:
    prs[int(args[2]) - 1]["state"] = "closed"
elif args[0] == "api":
    number = int([arg for arg in args if "/pulls/" in arg][0].rsplit("/", 1)[1])
    fields = dict(arg.split("=", 1) for arg in args if arg.startswith(("title=", "body=")))
    prs[number - 1].update(title=fields["title"], body=open(fields["body"][1:]).read())
else:
    sys.exit(f"unexpected gh call: {args}")
json.dump(prs, open(path, "w"))
'''


class OpenSyncPrs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.remote, self.clone, self.plans = (os.path.join(self.root, name) for name in ("remote", "clone", "plans"))
        os.makedirs(os.path.join(self.root, "bin"))
        os.makedirs(self.plans)
        gh_path = os.path.join(self.root, "bin", "gh")
        with open(gh_path, "w") as handle:
            handle.write(FAKE_GH)
        os.chmod(gh_path, 0o755)
        self.state = os.path.join(self.root, "prs.json")
        self.env = dict(os.environ, PATH=os.path.join(self.root, "bin") + os.pathsep + os.environ["PATH"],
                        GH_STATE=self.state, BOT_NAME="sync-app[bot]",
                        BOT_EMAIL="1+sync-app[bot]@users.noreply.github.com", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.remote], check=True, env=self.env)
        subprocess.run(["git", "clone", "-q", self.remote, self.clone], check=True, env=self.env, stderr=subprocess.DEVNULL)
        self.git("switch", "-q", "-c", "main")
        self.commit(VALUES, "replicas: 1\n", "start")
        self.git("push", "-q", "origin", "main")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.clone, "-c", "user.name=Owner", "-c", "user.email=owner@example.com", *args],
                              check=True, env=self.env, capture_output=True, text=True).stdout

    def commit(self, path, text, message):
        full = os.path.join(self.clone, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as handle:
            handle.write(text)
        self.git("add", path)
        self.git("commit", "-q", "-m", message)

    def plan(self, version="2.0.0", text="replicas: 1\nport: 1\n", status="ready", app="demo"):
        name = os.path.join(self.plans, f"{app}--demo-chart")
        with open(f"{name}.json", "w") as handle:
            json.dump({"app": app, "chart": "demo-chart", "version": version, "status": status, "values_path": VALUES,
                       "title": f"{app}: sync values.yaml with demo-chart {version}", "body": "Body\n`x` $(y)"}, handle)
        with open(f"{name}.yaml", "w") as handle:
            handle.write(text)

    def run_script(self, expect=0, **env):
        self.git("switch", "-q", "main")
        done = subprocess.run(["bash", SCRIPT, self.plans], cwd=self.clone, env=dict(self.env, **env),
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, expect, done.stdout + done.stderr)
        return done.stdout

    def prs(self):
        with open(self.state) as handle:
            return json.load(handle)

    def remote_file(self, branch=BRANCH):
        return subprocess.run(["git", "-C", self.remote, "show", f"{branch}:{VALUES}"], check=True, env=self.env,
                              capture_output=True, text=True).stdout

    def remote_head(self, branch=BRANCH):
        return subprocess.run(["git", "-C", self.remote, "rev-parse", branch], check=True, env=self.env,
                              capture_output=True, text=True).stdout.strip()

    def test_opens_a_pull_request(self):
        self.plan()
        self.run_script()
        (pr,) = self.prs()
        self.assertEqual((pr["state"], pr["draft"], pr["title"]),
                         ("open", False, "demo: sync values.yaml with demo-chart 2.0.0"))
        self.assertEqual(pr["body"].rstrip("\n"), "Body\n`x` $(y)")
        self.assertEqual(self.remote_file(), "replicas: 1\nport: 1\n")
        self.assertEqual(self.remote_file("main"), "replicas: 1\n")
        author = subprocess.run(["git", "-C", self.remote, "log", "-1", "--format=%an <%ae>", BRANCH], check=True,
                                env=self.env, capture_output=True, text=True).stdout.strip()
        self.assertEqual(author, "sync-app[bot] <1+sync-app[bot]@users.noreply.github.com>")

    def test_sync_that_needs_a_look_is_a_draft(self):
        self.plan(status="attention")
        self.run_script()
        self.assertTrue(self.prs()[0]["draft"])

    def test_second_run_changes_nothing(self):
        self.plan()
        self.run_script()
        before = self.remote_head()
        self.assertIn("up to date", self.run_script())
        self.assertEqual(self.remote_head(), before)
        self.assertEqual(len(self.prs()), 1)

    def test_newer_version_updates_the_same_pull_request(self):
        self.plan()
        self.run_script()
        self.plan(version="2.1.0", text="replicas: 1\nport: 2\n")
        self.run_script()
        (pr,) = self.prs()
        self.assertTrue(pr["title"].endswith("2.1.0"))
        self.assertEqual(self.remote_file(), "replicas: 1\nport: 2\n")

    def test_declined_sync_stays_closed_until_the_next_version(self):
        self.plan()
        self.run_script()
        prs = self.prs()
        prs[0]["state"] = "closed"
        with open(self.state, "w") as handle:
            json.dump(prs, handle)
        self.assertIn("closed without merging", self.run_script())
        self.assertEqual(len(self.prs()), 1)
        self.plan(version="2.1.0")
        self.run_script()
        self.assertEqual([pr["state"] for pr in self.prs()], ["closed", "open"])

    def test_commits_of_the_owner_are_never_overwritten(self):
        self.plan()
        self.run_script()
        self.git("fetch", "-q", "origin")
        self.git("switch", "-q", "--force-create", "fix", f"origin/{BRANCH}")
        self.commit(VALUES, "replicas: 5\n", "my edit")
        self.git("push", "-q", "origin", f"HEAD:{BRANCH}")
        self.plan(version="2.1.0")
        self.assertIn("::warning::", self.run_script())
        self.assertEqual(self.remote_file(), "replicas: 5\n")

    def test_pull_request_without_purpose_is_closed(self):
        self.plan()
        self.run_script()
        self.plan(status="in-sync")
        self.run_script()
        self.assertEqual(self.prs()[0]["state"], "closed")

    def test_one_failure_does_not_stop_the_others_but_fails_the_run(self):
        self.plan(app="a")
        self.plan(app="b")
        out = self.run_script(expect=1, GH_FAIL="values-sync/a-demo-chart")
        self.assertIn("::error::values-sync/a-demo-chart", out)
        self.assertEqual([pr["head"] for pr in self.prs()], ["values-sync/b-demo-chart"])

    def test_retry_after_a_failed_creation(self):
        self.plan()
        self.run_script(expect=1, GH_FAIL=BRANCH)
        self.run_script()
        self.assertEqual(len(self.prs()), 1)

    def test_nothing_planned(self):
        self.assertIn("No plans", self.run_script())


if __name__ == "__main__":
    unittest.main()
