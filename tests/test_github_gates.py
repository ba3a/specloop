"""Tests for GitHub gates: the effective mode, where a gate runs, and the consent and tools a start needs."""

import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_quality import GateProject, GithubProject, workflow

FAKE_GH = [sys.executable, "fake_gh.py"]
NO_GH = ["specloop-no-such-gh"]
CONSENT = {"quality": {"github": {"allowPush": True}}}


class ModeTest(GithubProject):

    def places(self, mode):
        gates = {"plain": {"command": "x"}, "block": {"command": "x", "github": {}},
                 "local": {"command": "x", "runOn": "local", "github": {}},
                 "remote": {"command": "x", "runOn": "github", "github": {}}}
        return {name: workflow.gate_place(gate, mode) for name, gate in gates.items()}

    def test_each_mode_sends_each_gate_to_its_place(self):
        local = dict.fromkeys(("plain", "block", "local", "remote"), "local")
        self.assertEqual(local, self.places("local"))
        self.assertEqual(dict(local, remote="github"), self.places("mixed"))
        self.assertEqual(dict(local, block="github", local="github", remote="github"), self.places("github"))

    def test_malformed_gates_run_locally(self):
        for gate in (None, "x", [], {"runOn": "github"}, {"runOn": "github", "github": "ci.yml"}):
            self.assertEqual("local", workflow.gate_place(gate, "github"), gate)

    def mode(self, state=None):
        return workflow.effective_mode(self.root, self.config(), state or {})

    def test_without_mode_a_github_gate_runs_locally(self):
        self.set_gates(self.gate())
        mode, source = self.mode()
        self.assertEqual(("local", "defaults.json"), (mode, source))
        self.assertEqual("local", workflow.gate_place(workflow.quality_gates(self.config())["g"], mode))

    def test_precedence(self):
        self.set_gates({}, mode="mixed")
        self.assertEqual(("mixed", "config.json"), self.mode())
        self.write_json("config.local.json", {"quality": {"mode": "github"}})
        self.assertEqual(("github", "config.local.json"), self.mode())
        for status in ("active", "paused", "stalled"):
            self.assertEqual(("local", "state.json"), self.mode({"status": status, "qualityMode": "local"}))
        for status in ("ready", "done"):
            self.assertEqual(("github", "config.local.json"), self.mode({"status": status, "qualityMode": "local"}))

    def test_an_invalid_mode_runs_locally(self):
        self.set_gates({}, mode="github")
        self.write_json("config.local.json", {"quality": {"mode": "x"}})
        self.assertEqual(("local", "config.local.json"), self.mode())
        self.assertEqual(("local", "config.local.json"), self.mode({"status": "active", "qualityMode": ["x"]}))


class ConsentProject(GithubProject):

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(workflow, "GH", FAKE_GH)
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_remote(self, name="origin"):
        self.git_init()
        subprocess.run(["git", "remote", "add", name, "https://example.invalid/x.git"], cwd=self.root, check=True)

    def consent(self):
        self.write_json("config.local.json", CONSENT)


class AllowPushTest(ConsentProject):

    def allowed(self):
        return self.config()["quality"]["github"]["allowPush"]

    def test_only_config_local_gives_consent(self):
        self.assertIs(False, self.allowed())
        self.set_gates({}, github={"allowPush": True})
        self.assertIs(False, self.allowed())
        self.consent()
        self.assertIs(True, self.allowed())
        self.set_gates({}, github={"allowPush": False})
        self.assertIs(True, self.allowed())

    def test_malformed_blocks_never_raise(self):
        for local in ([], "x", {"quality": None}, {"quality": []}, {"quality": {"github": None}},
                      {"quality": {"github": "x"}}, {"quality": {"github": {"allowPush": [1]}}}):
            for shared in ({}, {"quality": "x"}, {"quality": {"github": []}}, CONSENT):
                self.set_config(shared)
                self.write_json("config.local.json", local)
                self.assertIsInstance(workflow.validate_quality(self.root, self.config()), list, (shared, local))
        with open(os.path.join(self.base, "config.local.json"), "w") as f:
            f.write("{")
        self.set_config(CONSENT)
        self.assertIs(False, self.allowed())


class StartChecksTest(ConsentProject):

    def github_errors(self, mode="mixed"):
        self.set_gates(self.gate(), mode=mode)
        return workflow.validate_quality(self.root, self.config())

    def test_local_mode_needs_nothing(self):
        with mock.patch.object(workflow, "GH", NO_GH), mock.patch.object(workflow, "is_git_work_tree") as tree:
            self.assertEqual([], self.github_errors("local"))
        tree.assert_not_called()

    def test_ready_with_consent_tools_and_remote(self):
        self.add_remote()
        self.consent()
        self.assertEqual([], self.github_errors())
        self.assertEqual([], self.github_errors("github"))

    def test_missing_consent(self):
        self.add_remote()
        errors = self.github_errors()
        self.assertEqual(1, len(errors), errors)
        for fragment in ("allowPush", "config.local.json", "unfinished work", "unmerged commits", "public"):
            self.assertIn(fragment, errors[0])
        self.assertNotIn("gives no consent", errors[0])

    def test_consent_in_config_json_does_not_count(self):
        self.add_remote()
        self.set_gates(self.gate(), mode="mixed", github={"allowPush": True})
        errors = workflow.validate_quality(self.root, self.config())
        self.assertEqual(1, len(errors), errors)
        self.assertIn("gives no consent", errors[0])

    def test_missing_gh(self):
        self.add_remote()
        self.consent()
        with mock.patch.object(workflow, "GH", NO_GH):
            errors = self.github_errors()
        self.assertEqual(1, len(errors), errors)
        self.assertIn(NO_GH[0], errors[0])

    def test_no_work_tree(self):
        self.consent()
        errors = self.github_errors()
        self.assertEqual(1, len(errors), errors)
        self.assertIn("git work tree", errors[0])

    def test_remote_is_not_configured(self):
        self.add_remote("upstream")
        self.consent()
        errors = self.github_errors()
        self.assertEqual(1, len(errors), errors)
        self.assertIn("'origin'", errors[0])

    def test_one_message_per_problem(self):
        with mock.patch.object(workflow, "GH", NO_GH):
            self.assertEqual(3, len(self.github_errors()))

    def test_the_mode_of_the_run_counts(self):
        self.set_gates(self.gate())
        state = {"status": "paused", "qualityMode": "mixed"}
        self.assertNotEqual([], workflow.validate_quality(self.root, self.config(), state))
        self.assertEqual([], workflow.validate_quality(self.root, self.config()))

    def test_go_refuses_and_local_mode_starts(self):
        self.set_gates(self.gate(), mode="mixed")
        workflow.cmd_init(self.root, "spec.md")
        out = workflow.cmd_go(self.root)
        self.assertIn("allowPush", out)
        self.assertEqual("ready", workflow.load_state(self.root)["status"])
        self.assertIn("allowPush", workflow.quality_overview(self.root, self.config()))
        self.set_gates(self.gate())
        workflow.cmd_go(self.root)
        self.assertEqual("active", workflow.load_state(self.root)["status"])

    def test_the_stop_hook_check_leaves_gh_to_the_runner(self):
        self.set_gates(dict(self.gate(), plain={"command": "x"}), mode="mixed")
        config = self.config()
        gates = list(workflow.quality_gates(config).items())
        with mock.patch.object(workflow, "GH", NO_GH):
            problems = workflow.gate_definition_errors(self.root, config, gates)
        self.assertEqual(["g"], list(problems))
        self.assertEqual(2, len(problems["g"]), problems)
        self.assertIn("allowPush", problems["g"][0])
        self.assertIn("git work tree", problems["g"][1])

    def test_the_stop_hook_check_uses_the_mode_of_the_run(self):
        self.set_gates(self.gate())
        config = self.config()
        state = {"status": "active", "qualityMode": "github"}
        gates = list(workflow.quality_gates(config).items())
        self.assertEqual({}, workflow.gate_definition_errors(self.root, config, gates))
        self.assertIn("g", workflow.gate_definition_errors(self.root, config, gates, state))


class ConsentFingerprintTest(GateProject):

    GATES = {"tests": {"command": "exit 0"}}

    def stop_after(self, shared, local):
        self.configure(self.GATES, quality=shared)
        self.write_json("config.local.json", {"quality": local})
        return workflow.handle_stop(self.root, {})

    def assertChange(self, before, after, changed):
        self.configure(self.GATES, quality=before[0])
        self.write_json("config.local.json", {"quality": before[1]})
        self.start_implement()
        out = self.stop_after(*after)
        check = self.assertIn if changed else self.assertNotIn
        check("changed since the run started", out.get("reason", ""))

    def test_a_change_of_allow_push_fails_the_gates(self):
        self.assertChange(({}, {}), ({}, CONSENT["quality"]), True)

    def test_moving_allow_push_to_config_local_fails_the_gates(self):
        self.assertChange((CONSENT["quality"], {}), ({}, CONSENT["quality"]), True)

    def test_a_change_of_mode_does_not(self):
        self.assertChange(({}, {}), ({"mode": "mixed"}, {}), False)


if __name__ == "__main__":
    unittest.main()
