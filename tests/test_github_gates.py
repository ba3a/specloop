"""Tests for GitHub gates: the effective mode, where a gate runs, and the consent and tools a start needs."""

import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_quality import KIT, GateProject, GithubProject, workflow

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


class ModeProject(ConsentProject, GateProject):

    def setUp(self):
        super().setUp()
        self.set_gates(dict(self.gate(), plain={"command": "exit 0"}))

    def quality(self, args):
        return workflow.cmd_quality(self.root, args)

    def local_path(self):
        return os.path.join(self.base, "config.local.json")

    def local(self):
        with open(self.local_path(), encoding="utf-8") as f:
            return json.load(f)

    def write_local(self, text):
        with open(self.local_path(), "w", encoding="utf-8") as f:
            f.write(text)

    def ready_for_github(self):
        self.add_remote()
        self.consent()


class ModeCommandTest(ModeProject):

    def test_show_names_the_mode_its_source_and_each_place(self):
        out = self.quality("mode")
        for fragment in ("Quality mode: local (from defaults.json)", "g: local", "plain: local"):
            self.assertIn(fragment, out)
        self.write_json("config.local.json", {"quality": {"mode": "mixed"}})
        out = self.quality("mode")
        for fragment in ("Quality mode: mixed (from config.local.json)", "g: GitHub", "plain: local"):
            self.assertIn(fragment, out)

    def test_without_a_run_the_mode_goes_to_config_local(self):
        self.write_json("config.local.json", {"maxIterations": 3, "quality": {"failFast": True}})
        for args in ("mode local", "mode local --save"):
            out = self.quality(args)
            self.assertIn("config.local.json", out)
            self.assertEqual({"maxIterations": 3, "quality": {"failFast": True, "mode": "local"}}, self.local())
        workflow.cmd_init(self.root, "spec.md")
        self.ready_for_github()
        self.quality("mode github")
        self.assertEqual("github", self.local()["quality"]["mode"])
        self.assertNotIn("qualityMode", self.state())

    def test_during_a_run_the_mode_goes_to_the_state(self):
        self.ready_for_github()
        self.start_implement()
        for status in ("active", "paused", "stalled"):
            workflow.update_state(self.root, lambda s, status=status: s.update(status=status))
            out = self.quality("mode mixed")
            self.assertIn("next Stop", out)
            self.assertNotIn("not interrupted", out)
        state = self.state()
        self.assertEqual("mixed", state["qualityMode"])
        self.assertEqual("quality mode mixed", state["history"][-1]["result"])
        self.assertEqual(CONSENT, self.local())
        self.assertIn("mixed (from state.json)", self.quality("mode"))
        workflow.cmd_reset(self.root)
        workflow.cmd_init(self.root, "spec.md")
        self.assertNotIn("qualityMode", self.state())
        self.assertIn("local (from defaults.json)", self.quality("mode"))

    def test_the_next_run_after_a_finished_one_does_not_have_the_mode(self):
        self.start_implement()
        self.quality("mode local")
        workflow.update_state(self.root, lambda s: s.update(status="done"))
        workflow.cmd_init(self.root, "spec.md")
        self.assertNotIn("qualityMode", self.state())

    def test_save_during_a_run_writes_the_file_and_the_state(self):
        self.ready_for_github()
        self.start_implement()
        self.quality("mode local")
        out = self.quality("mode --save mixed")
        self.assertIn("config.local.json", out)
        self.assertIn("next Stop", out)
        self.assertEqual("mixed", self.state()["qualityMode"])
        self.assertEqual({"quality": {"mode": "mixed", "github": {"allowPush": True}}}, self.local())

    def test_a_running_check_is_not_interrupted(self):
        self.start_implement()
        workflow.update_state(self.root, lambda s: s.update(gate={"session": "a", "at": workflow.now()}))
        self.assertIn("not interrupted", self.quality("mode local"))
        workflow.update_state(self.root, lambda s: s.update(gate={"session": "a", "at": "2000-01-01T00:00:00+00:00"}))
        self.assertNotIn("not interrupted", self.quality("mode local"))

    def test_an_unusable_config_local_is_not_overwritten(self):
        self.add_remote()
        self.start_implement()
        before = self.state_bytes()
        for text, fragment in (("{broken", "not valid JSON"), ("[1]", "not a JSON object"),
                               ('{"quality": "x"}', "not a JSON object")):
            for args in ("mode local --save", "mode github --save"):
                with self.subTest(text=text, args=args):
                    self.write_local(text)
                    out = self.quality(args)
                    self.assertIn(fragment, out)
                    self.assertIn("nothing was changed", out)
                    with open(self.local_path(), encoding="utf-8") as f:
                        self.assertEqual(text, f.read())
                    self.assertEqual(before, self.state_bytes())

    def test_a_mode_that_cannot_run_changes_nothing(self):
        self.add_remote()
        self.start_implement()
        before = self.state_bytes()
        for args in ("mode mixed", "mode github --save"):
            out = self.quality(args)
            self.assertIn("allowPush", out)
            self.assertIn("Nothing was changed", out)
        self.assertEqual(before, self.state_bytes())
        self.assertFalse(os.path.exists(self.local_path()))

    def test_a_mode_change_does_not_count_as_a_configuration_change(self):
        self.start_implement()
        self.quality("mode local --save")
        out = workflow.handle_stop(self.root, {})
        self.assertNotIn("changed since the run started", out.get("reason", ""))
        self.assertIn("entering phase 'review'", out["reason"])

    def test_bad_arguments_print_the_usage(self):
        for args in ("mode remote", "mode --save", "mode local github", "mode local --keep"):
            with self.subTest(args=args):
                self.assertIn("Usage: /sl-quality", self.quality(args))
        self.assertIn("/sl-quality mode [local|github|mixed [--save]]", self.quality("bogus"))
        self.assertFalse(os.path.exists(self.local_path()))

    def test_the_command_template_names_the_form(self):
        with open(os.path.join(os.path.dirname(KIT), "commands", "quality.md"), encoding="utf-8") as f:
            self.assertIn("mode [local|github|mixed [--save]]", f.read())


class ModeGuardTest(ModeProject):

    COMMANDS = ("sh .claude/specloop/run.sh quality mode", "sh .claude/specloop/run.sh quality mode github --save",
                'sh "$CLAUDE_PROJECT_DIR/.claude/specloop/run.sh" quality "mode local"',
                "sh .claude/specloop/run.sh 'quality' 'mode' local")

    def setUp(self):
        super().setUp()
        self.start_implement()
        workflow.update_state(self.root, lambda s: s.update(owner={"session": "owner-chat"}))

    def pretool(self, command, session="owner-chat", **extra):
        return workflow.handle_pretool(self.root, dict(extra, tool_name="Bash", tool_input={"command": command},
                                                       session_id=session))

    def assertDenied(self, out):
        self.assertEqual("deny", out["hookSpecificOutput"]["permissionDecision"])

    def test_the_owner_may_switch_the_mode(self):
        for command in self.COMMANDS:
            self.assertIsNone(self.pretool(command), command)

    def test_another_chat_may_not(self):
        for command in self.COMMANDS:
            self.assertDenied(self.pretool(command, session="other"))

    def test_a_subagent_may_not_whatever_the_status(self):
        for status in ("active", "paused", "stalled", "ready", "done"):
            workflow.update_state(self.root, lambda s, status=status: s.update(status=status))
            for command in self.COMMANDS:
                self.assertDenied(self.pretool(command, agent_id="sub-1"))
        workflow.cmd_reset(self.root)
        self.assertDenied(self.pretool(self.COMMANDS[0], agent_id="sub-1"))

    def test_another_chat_may_when_no_run_is_active(self):
        workflow.cmd_pause(self.root)
        self.assertIsNone(self.pretool(self.COMMANDS[0], session="other"))

    def test_quoted_accept_and_advance_are_denied(self):
        for command in ('sh run.sh quality "accept"', "sh run.sh 'quality' 'accept'", 'sh run.sh "quality accept"',
                        'sh run.sh "advance"'):
            with self.subTest(command=command):
                self.assertDenied(self.pretool(command))

    def context(self, session="owner-chat"):
        out = workflow.handle_context(self.root, "UserPromptSubmit", {"session_id": session, "prompt": "hi"})
        return out["hookSpecificOutput"]["additionalContext"] if out else ""

    def test_the_owner_learns_the_command_only_with_a_github_gate(self):
        self.assertIn("run.sh quality mode", self.context())
        self.assertNotIn("run.sh quality mode", self.context(session="other"))
        self.set_gates({"plain": {"command": "exit 0"}})
        self.assertNotIn("run.sh quality mode", self.context())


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


class SnapshotProject(GithubProject):
    """A repository with one commit, isolated from the developer's git configuration."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in [n for n in os.environ if n.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))] + ["EMAIL"]:
            os.environ.pop(name, None)
        self.git_init()
        self.run_git("config", "core.autocrlf", "false")

    def run_git(self, *args):
        identity = ["-c", "user.name=Dev", "-c", "user.email=dev@example.invalid"]
        return subprocess.run(["git"] + identity + list(args), cwd=self.root, check=True,
                              stdout=subprocess.PIPE).stdout.decode("utf-8")

    def write(self, name, text="x\n"):
        path = os.path.join(self.root, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", newline="\n") as f:
            f.write(text)

    def commit_all(self, *names):
        for name in names:
            self.write(name)
        self.run_git("add", "--", ".gitignore", *names)
        self.run_git("commit", "-q", "-m", "start", "--date", "@1600000000 +0300")

    def files(self, commit):
        return self.run_git("ls-tree", "-r", "--full-tree", "--name-only", commit).split()


class SnapshotTest(SnapshotProject):

    def setUp(self):
        super().setUp()
        self.write(".gitignore", "*.log\n")
        self.commit_all("changed.txt", "deleted.txt")

    def snapshot(self, state=None, root=None):
        root = root or self.root
        return workflow.snapshot_commit(root, workflow.load_config(root), state or {})

    def change_tree(self):
        self.write("changed.txt", "new content\n")
        os.remove(os.path.join(self.root, "deleted.txt"))
        for name in ("new/file.txt", "staged.txt", "mine.txt", "out/excluded.txt", "trace.log"):
            self.write(name)
        self.run_git("add", "staged.txt")
        self.set_config({"feature": {"commitExclude": [".claude/specloop/", "out/"]}})

    def observed(self):
        with open(os.path.join(self.root, ".git", "index"), "rb") as f:
            index = f.read()
        files = {}
        for directory, subdirs, names in os.walk(self.root):
            subdirs[:] = [d for d in subdirs if d != ".git"]
            for name in names:
                with open(os.path.join(directory, name), "rb") as f:
                    files[os.path.join(directory, name)] = f.read()
        return (index, files, self.run_git("rev-parse", "HEAD"), self.run_git("symbolic-ref", "HEAD"),
                self.run_git("for-each-ref"))

    def test_content_in_single_and_feature_mode(self):
        self.change_tree()
        state = {"preexistingUntracked": ["mine.txt", "gone.txt"]}
        for feature in ({}, {"mode": "feature", "branch": "main"}):
            commit, left_out = self.snapshot(dict(state, **feature))
            self.assertEqual([".github/workflows/ci.yml", ".gitignore", "changed.txt", "new/file.txt", "spec.md",
                              "staged.txt"],
                             self.files(commit), feature)
            self.assertEqual("new content\n", self.run_git("show", commit + ":changed.txt"))
            self.assertEqual(["mine.txt"], left_out)
            self.assertEqual(self.run_git("rev-parse", "HEAD").strip(),
                             self.run_git("rev-parse", commit + "^@").strip())

    def test_nothing_in_the_repository_changes(self):
        self.change_tree()
        status = self.run_git("status", "--porcelain")
        before = self.observed()
        self.snapshot({"preexistingUntracked": ["mine.txt"]})
        self.assertEqual(before, self.observed())
        self.assertEqual(status, self.run_git("status", "--porcelain"))

    def test_same_content_gives_the_same_commit(self):
        self.change_tree()
        first = self.snapshot()[0]
        for key, value in (("user.name", "Other"), ("user.email", "o@example.invalid"),
                           ("i18n.commitEncoding", "ISO-8859-1"), ("commit.gpgsign", "true")):
            self.run_git("config", key, value)
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_NAME": "Env", "GIT_COMMITTER_DATE": "@1 +0000"}):
            self.assertEqual(first, self.snapshot()[0])
        for key in ("user.name", "user.email"):
            self.run_git("config", "--unset", key)
        self.run_git("config", "user.useConfigOnly", "true")
        self.assertEqual(first, self.snapshot()[0])
        dates = self.run_git("log", "-1", "--date=raw", "--format=%ad|%cd", "HEAD")
        self.assertEqual(dates, self.run_git("log", "-1", "--date=raw", "--format=%ad|%cd", first))
        self.assertEqual("specloop|specloop|specloop snapshot\n",
                         self.run_git("log", "-1", "--format=%an|%cn|%s", first))
        self.write("changed.txt", "other\n")
        self.assertNotEqual(first, self.snapshot()[0])

    def test_project_in_a_subdirectory(self):
        project = os.path.join(self.root, "sub")
        shutil.copytree(self.base, os.path.join(project, ".claude", "specloop"))
        for name in ("sub/app.txt", "sub/mine.txt", "sub/out/x.txt", "out/kept.txt"):
            self.write(name)
        with open(os.path.join(project, ".claude", "specloop", "config.json"), "w") as f:
            json.dump({"feature": {"commitExclude": [".claude/specloop/", "out/"]}}, f)
        commit, left_out = self.snapshot({"preexistingUntracked": ["sub/mine.txt"]}, root=project)
        files = self.files(commit)
        self.assertIn("sub/app.txt", files)
        self.assertIn("out/kept.txt", files)
        self.assertEqual([], [f for f in files if f.startswith(("sub/out/", "sub/.claude/", "sub/mine"))])
        self.assertEqual(["sub/mine.txt"], left_out)

    def test_git_failure_gives_no_result(self):
        with mock.patch.object(workflow, "git", return_value=(False, "boom")):
            with self.assertRaises(workflow.NoResult) as caught:
                self.snapshot()
        self.assertIn("boom", caught.exception.reason)


class SnapshotWithoutCommitTest(SnapshotProject):

    def test_no_commit_gives_no_result(self):
        with self.assertRaises(workflow.NoResult) as caught:
            workflow.snapshot_commit(self.root, self.config(), {})
        self.assertIn("no commit", caught.exception.reason)


class TreeKeyTest(SnapshotProject):

    def test_a_change_that_keeps_size_and_time_is_seen(self):
        self.run_git("config", "core.trustctime", "false")
        self.write(".gitignore", "")
        path = os.path.join(self.root, "a.txt")
        stamp = (1600000000, 1600000000)
        self.write("a.txt", "aaaa\n")
        os.utime(path, stamp)
        self.run_git("add", ".gitignore", "a.txt")
        self.run_git("commit", "-q", "-m", "start")
        os.utime(os.path.join(self.root, ".git", "index"), stamp)  # as if written in the same instant as a.txt
        key = workflow.tree_key(self.root, self.config())
        self.write("a.txt", "bbbb\n")
        os.utime(path, stamp)
        self.assertNotEqual(key, workflow.tree_key(self.root, self.config()))


if __name__ == "__main__":
    unittest.main()
