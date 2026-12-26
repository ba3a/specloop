"""Tests for GitHub gates: the effective mode, where a gate runs, and the consent and tools a start needs."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gitfixture
from fakegh import FakeGh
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


class DuplicateCheckTest(ModeProject):
    """The warning of `quality` about an implement check that a GitHub gate repeats."""

    KEY = '"phases": {"implement": {"check": null}}'
    STEP_KEY = '"feature": {"stepPhases": {"implement": {"check": null}}}'

    def overview(self, check="npm  test", mode="mixed", step_check=None, **gate):
        keys = {"phases": {"implement": {"check": {"type": "command", "command": check}}}}
        if step_check:
            keys["feature"] = {"stepPhases": {"implement": {"check": {"type": "command", "command": step_check}}}}
        return self.show(self.gate(command="npm test ", **gate), mode, keys)

    def show(self, gates, mode, keys):
        self.set_gates(gates, mode=mode)
        config = json.loads(self.read(os.path.join(self.base, "config.json")))
        self.write_json("config.json", dict(config, **keys))
        return self.quality("")

    def test_a_duplicate_command_is_warned_about_with_the_key(self):
        out = self.overview()
        self.assertIn("still runs locally first", out)
        self.assertIn(self.KEY, out)
        self.assertNotIn(self.STEP_KEY, out)  # the step phase takes the check over

    def test_no_warning_in_mode_local_or_for_another_command(self):
        for keys in ({"mode": "local"}, {"check": "npm run lint"}, {"runOn": "local"}, {"phases": ["review"]}):
            with self.subTest(keys=keys):
                self.assertNotIn("still runs locally", self.overview(**keys))

    def test_the_own_check_of_the_step_phase_is_covered(self):
        out = self.overview(check="npm run lint", step_check="npm test")
        self.assertIn(self.STEP_KEY, out)
        self.assertNotIn(self.KEY, out)

    def test_the_warning_says_what_removing_the_check_would_lose(self):
        out = self.overview(steps="last", level="warn")
        self.assertIn("only on the last step", out)
        self.assertIn("would then not block", out)

    def test_an_identical_own_check_of_the_step_phase_gets_its_key_too(self):
        out = self.overview(check="npm test", step_check="npm test")
        self.assertIn(self.KEY, out)
        self.assertIn(self.STEP_KEY, out)

    def test_gates_with_the_same_command_share_one_warning(self):
        gates = {"linux": self.gate(command="npm test")["g"],
                 "windows": self.gate(command="npm test", steps="last")["g"]}
        out = self.show(gates, "mixed", {"phases": {"implement": {"check": {"type": "command", "command": "npm test"}}}})
        self.assertEqual(1, out.count("still runs locally first"))
        self.assertIn("gates linux, windows", out)
        self.assertNotIn("only on the last step", out)  # linux runs the command on every step
        self.assertNotIn("would then not block", out)

    def test_init_makes_no_gh_call(self):
        with mock.patch.object(workflow, "run_limited", wraps=workflow.run_limited) as run:
            out = self.quality("init go")
        self.assertIn("Workflow files in .github/workflows/: ci.yml", out)
        self.assertEqual([], [c for c in run.call_args_list if c[0][0][:len(FAKE_GH)] == FAKE_GH])

    def test_the_template_asks_for_consent_and_the_mode_apart(self):
        with open(os.path.join(os.path.dirname(KIT), "commands", "quality.md"), encoding="utf-8") as f:
            steps = {line.split(".")[0]: line for line in f.read().splitlines() if line[:1].isdigit()}
        consent = [n for n, line in steps.items() if "whether to allow pushes" in line]
        mode = [n for n, line in steps.items() if "whether to set `quality.mode`" in line]
        self.assertEqual((1, 1), (len(consent), len(mode)))
        self.assertNotEqual(consent, mode)
        for text in ("config.local.json", "Only after a yes", "not valid JSON", "keep every other key", "public"):
            self.assertIn(text, steps[consent[0]])
        self.assertIn("unless the user asks", steps["5"])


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
                        'sh run.sh "advance"', "sh run.sh quality --typed accept",
                        'sh run.sh quality "--typed" "accept"', 'sh run.sh quality "--typed accept"'):
            with self.subTest(command=command):
                self.assertDenied(self.pretool(command))

    def test_typed_does_not_hide_a_mode_change_from_the_guard(self):
        self.assertDenied(self.pretool('sh run.sh quality --typed "mode local"', agent_id="sub-1"))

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


class BranchProject(SnapshotProject):
    """A repository on branch main whose origin, a GitHub URL, is a bare local repository."""

    URL = "https://github.com/octo/app.git"
    PREFIX = "refs/heads/specloop-ci/"

    def setUp(self):
        super().setUp()
        self.outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.outside, onerror=gitfixture._force_remove)
        self.bare = self.make_bare("remote.git")
        self.run_git("symbolic-ref", "HEAD", "refs/heads/main")
        self.write(".gitignore", ".claude/\n")
        self.commit_all("a.txt")
        self.run_git("remote", "add", "origin", self.URL)
        self.run_git("config", "url.%s.insteadOf" % self.bare, self.URL)
        self.run_git("push", "-q", "origin", "main")
        self.commit = workflow.snapshot_commit(self.root, self.config(), {})[0]
        self.head = self.run_git("rev-parse", "HEAD").strip()

    def make_bare(self, name):
        path = os.path.join(self.outside, name).replace(os.sep, "/")
        self.run_git("init", "-q", "--bare", path)
        self.run_git("-C", path, "symbolic-ref", "HEAD", "refs/heads/main")
        return path

    def refs(self, repository=None):
        out = self.run_git("-C", repository or self.bare, "for-each-ref", "--format=%(refname) %(objectname)")
        return dict(line.split() for line in out.splitlines())

    def target(self, state=None, **github):
        config = self.config()
        config["quality"]["github"].update(github)
        return workflow.snapshot_target(self.root, config, state or {}, 60)

    def push(self, target=None, commit=None):
        workflow.push_snapshot(self.root, self.config(), target or self.target(), commit or self.commit, 60)

    def delete(self, target):
        return workflow.delete_snapshot(self.root, self.config(), target, self.commit, 60)

    def record_pushes(self):
        """Install a pre-push hook; return a function that reads the (local id, remote ref) it was given."""
        log = os.path.join(self.outside, "pushes.log").replace(os.sep, "/")
        hook = os.path.join(self.root, ".git", "hooks", "pre-push")
        self.write(".git/hooks/pre-push", '#!/bin/sh\ncat >> "%s"\n' % log)
        os.chmod(hook, 0o755)

        def read():
            if not os.path.exists(log):
                return []
            with open(log) as f:
                return [(line.split()[1], line.split()[2]) for line in f]
        return read


class SnapshotBranchTest(BranchProject):

    def test_only_the_temporary_branch_changes(self):
        self.run_git("tag", "-a", "-m", "v1", "v1")
        self.run_git("config", "push.followTags", "true")
        remote, local = self.refs(), self.run_git("for-each-ref", "refs/heads")
        target = self.target()
        self.assertEqual(("origin", self.PREFIX + "main", None), (target.remote, target.ref, target.sha))
        self.push(target)
        self.assertEqual(dict(remote, **{self.PREFIX + "main": self.commit}), self.refs())
        self.assertEqual(local, self.run_git("for-each-ref", "refs/heads"))

    def test_a_branch_with_another_commit_is_overwritten(self):
        self.run_git("push", "-q", "origin", "HEAD:" + self.PREFIX + "main")
        reads = self.record_pushes()
        target = self.target()
        self.assertEqual(self.head, target.sha)
        self.push(target)
        self.assertEqual(self.commit, self.refs()[self.PREFIX + "main"])
        self.assertEqual([(self.commit, self.PREFIX + "main")], reads())

    def test_the_same_commit_is_deleted_and_pushed_again(self):
        self.push()
        reads = self.record_pushes()
        target = self.target()
        self.assertEqual(self.commit, target.sha)
        self.push(target)
        self.assertEqual(self.commit, self.refs()[self.PREFIX + "main"])
        self.assertEqual([("0" * 40, self.PREFIX + "main"), (self.commit, self.PREFIX + "main")], reads())

    def test_delete_only_our_commit(self):
        self.push()
        target = self.target()
        self.assertIsNone(self.delete(target))
        self.assertNotIn(self.PREFIX + "main", self.refs())
        self.run_git("push", "-q", "origin", "HEAD:" + self.PREFIX + "main")
        self.assertIn(self.PREFIX + "main", self.delete(target))
        self.assertEqual(self.head, self.refs()[self.PREFIX + "main"])

    def test_refusals_come_before_any_push(self):
        self.run_git("push", "-q", "origin", "main:trunk")
        self.run_git("-C", self.bare, "symbolic-ref", "HEAD", "refs/heads/trunk")
        reads = self.record_pushes()
        remote = self.refs()
        cases = (({}, ""),
                 ({}, "a..b/"),
                 ({}, "tru"),  # on branch nk: the default branch
                 ({"branch": "xnk"}, "x"))  # the run's branch
        self.run_git("checkout", "-q", "-b", "nk")
        for state, prefix in cases:
            with self.assertRaises(workflow.RefusedPrefix, msg=prefix):
                self.target(state, branchPrefix=prefix)
        with mock.patch.object(workflow, "branch_ref_slug", return_value=""):
            with self.assertRaises(workflow.RefusedPrefix):  # the current branch
                self.target(branchPrefix="nk")
        self.assertEqual(([], remote), (reads(), self.refs()))

    def test_no_default_branch_gives_no_result(self):
        self.run_git("-C", self.bare, "symbolic-ref", "HEAD", "refs/heads/gone")
        with self.assertRaises(workflow.NoResult) as caught:
            self.target()
        self.assertIn("default branch", caught.exception.reason)

    def test_an_unreachable_remote_gives_no_result(self):
        with self.assertRaises(workflow.NoResult) as caught:
            self.target(remote="nowhere")
        self.assertIn("nowhere", caught.exception.reason)

    def test_a_rejected_push_gives_no_result(self):
        target = self.target()
        self.write(".git/hooks/pre-push", "#!/bin/sh\necho rejected-by-hook\nexit 1\n")
        os.chmod(os.path.join(self.root, ".git", "hooks", "pre-push"), 0o755)
        with self.assertRaises(workflow.NoResult) as caught:
            self.push(target)
        self.assertIn("rejected-by-hook", caught.exception.reason)

    def test_a_push_url_is_the_repository_that_is_read(self):
        other = self.make_bare("upstream.git")
        self.run_git("config", "remote.origin.url", other)
        self.run_git("config", "remote.origin.pushurl", self.URL)
        self.push()
        self.assertEqual(self.commit, self.target().sha)
        self.assertEqual({}, self.refs(other))
        self.run_git("config", "--add", "remote.origin.pushurl", other)
        with self.assertRaises(workflow.NoResult) as caught:
            self.target()
        self.assertIn("several push URLs", caught.exception.reason)

    def test_names_that_the_slug_does_not_keep(self):
        def slug(branch):
            self.run_git("checkout", "-q", "-B", branch)
            return self.target().ref[len(self.PREFIX):]

        self.assertEqual("feature-x1", slug("feature/x1"))
        for branch, start in (("Fix_1", "fix-1-"), ("\u65e5", "")):
            self.assertRegex(slug(branch), "^%s[0-9a-f]{8}$" % start)
        long = ["a" * 50 + end for end in ("b", "c")]
        first, second = [slug(branch) for branch in long]
        self.assertNotEqual(first, second)
        self.assertRegex(first, "^a{50}-[0-9a-f]{8}$")

    def test_detached_head_uses_the_commit(self):
        self.run_git("checkout", "-q", "--detach")
        self.assertEqual(self.PREFIX + self.run_git("rev-parse", "--short", "HEAD").strip(), self.target().ref)

    def test_every_call_is_bounded_and_never_prompts(self):
        with mock.patch.object(workflow, "run_limited", wraps=workflow.run_limited) as run:
            target = workflow.snapshot_target(self.root, self.config(), {}, 41)
            workflow.push_snapshot(self.root, self.config(), target, self.commit, 41)
            workflow.delete_snapshot(self.root, self.config(), target, self.commit, 41)
            workflow.github_repository(self.root, self.config(), "origin", 41)
        self.assertTrue(run.call_args_list)
        for args, kwargs in run.call_args_list:
            env = kwargs["env"]
            self.assertEqual((41, "0", "never"),
                             (args[1], env["GIT_TERMINAL_PROMPT"], env["GCM_INTERACTIVE"]), args[0])


class RepositoryNameTest(BranchProject):

    def name(self, url):
        self.run_git("config", "remote.origin.url", url)
        return workflow.github_repository(self.root, self.config(), "origin", 60)

    def test_accepted_urls(self):
        for url in ("https://github.com/octo/app.git", "https://me:secret@github.com/octo/app",
                    "ssh://git@github.com/octo/app.git", "ssh://git@github.com:22/octo/app/",
                    "git@github.com:octo/app.git", "github.com:octo/app"):
            self.assertEqual("github.com/octo/app", self.name(url), url)

    def test_a_rewritten_push_url_falls_back_to_the_configured_one(self):
        self.assertEqual("github.com/octo/app", self.name(self.URL))
        self.run_git("config", "remote.origin.pushurl", "git@ghe.example.com:team/tool.git")
        self.assertEqual("ghe.example.com/team/tool", self.name(self.URL))

    def test_an_alias_is_expanded(self):
        self.run_git("config", "url.https://github.com/.insteadOf", "gh:")
        self.assertEqual("github.com/octo/app", self.name("gh:octo/app"))

    def test_other_urls_give_a_reason_without_the_password(self):
        for url in (self.bare, "C:/repos/app.git", "http://github.com/octo/app", "https://github.com/octo",
                    "https://me:secret@github.com/a/b/c", "git@github.com:../app", "file:///srv/octo/app"):
            with self.assertRaises(workflow.NoResult, msg=url) as caught:
                self.name(url)
            self.assertIn("host/owner/repo", caught.exception.reason)
            self.assertNotIn("secret", caught.exception.reason)


class ApiTest(GithubProject):
    """The gh calls, against the fake gh, for the repository of the remote origin."""

    ESC = "\x1b"
    OLD = False

    def setUp(self):
        super().setUp()
        self.git_init()
        subprocess.run(["git", "remote", "add", "origin", "git@ghe.example.com:octo/app.git"], cwd=self.root,
                       check=True)
        self.repository = workflow.github_repository(self.root, self.config(), "origin", 60)
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        self.fake = FakeGh(directory, old=self.OLD)
        patcher = mock.patch.object(workflow, "GH", self.fake.command)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, function, *args, timeout=60):
        return function(self.root, self.repository, *args, timeout)

    def sent(self, *paths, options=()):
        return [["api", "--hostname", "ghe.example.com", *options, "repos/octo/app/" + path] for path in paths]


class ApiCallTest(ApiTest):

    def test_runs_of_a_workflow_by_commit_newest_first(self):
        self.fake.answer("GET actions/workflows/*", {"json": {"total_count": 2, "workflow_runs": [
            {"id": 7}, {"id": 9}]}})
        self.assertEqual(([{"id": 9}, {"id": 7}], None), self.call(workflow.gh_runs, "my ci.yml", "abc"))
        self.assertEqual(self.sent("actions/workflows/my%20ci.yml/runs?head_sha=abc&per_page=100"), self.fake.calls())

    def test_one_run_and_cancel(self):
        self.fake.answer("GET actions/runs/7", {"json": {"id": 7, "status": "queued"}})
        self.fake.answer("POST actions/runs/7/cancel", {"json": {}})
        self.assertEqual(({"id": 7, "status": "queued"}, None), self.call(workflow.gh_run, 7))
        self.assertIsNone(self.call(workflow.gh_cancel, 7))
        self.assertEqual(self.sent("actions/runs/7") + self.sent("actions/runs/7/cancel", options=("-X", "POST")),
                         self.fake.calls())

    def test_jobs_of_every_page(self):
        jobs = [{"id": n} for n in range(230)]
        for page in (1, 2, 3):
            self.fake.answer("GET actions/runs/7/jobs?per_page=100&page=%d" % page,
                             {"json": {"total_count": 230, "jobs": jobs[(page - 1) * 100:page * 100]}})
        self.assertEqual((jobs, None), self.call(workflow.gh_jobs, 7))
        self.assertEqual(self.sent(*("actions/runs/7/jobs?per_page=100&page=%d" % p for p in (1, 2, 3))),
                         self.fake.calls())

    def test_a_missing_page_is_an_error(self):
        self.fake.answer("*page=1", {"json": {"total_count": 2, "jobs": [{"id": 1}]}})
        self.fake.answer("*page=2", {"json": {"total_count": 2, "jobs": []}})
        jobs, error = self.call(workflow.gh_jobs, 7)
        self.assertIsNone(jobs)
        self.assertIn("1 of 2", error)

    def test_annotations_are_best_effort(self):
        job = {"id": 5, "check_run_url": "https://ghe.example.com/api/v3/repos/octo/app/check-runs/55"}
        self.fake.answer("GET check-runs/55/annotations", {"json": [{"message": "No runner."}, {"message": None}, 3]})
        self.assertEqual(["No runner."], self.call(workflow.gh_annotations, job))
        self.assertEqual(self.sent("check-runs/55/annotations"), self.fake.calls())
        self.fake.answer("*", {"code": 1, "stderr": "boom"})
        self.assertEqual([], self.call(workflow.gh_annotations, job))
        self.assertEqual([], self.call(workflow.gh_annotations, {}))

    def test_the_environment_stops_prompts_colours_and_notices(self):
        with mock.patch.dict(os.environ, {"GH_FORCE_TTY": "1", "CLICOLOR_FORCE": "1"}), \
                mock.patch.object(workflow, "run_limited", side_effect=OSError("stop")) as run:
            self.call(workflow.gh_run, 7)
        env = run.call_args[1]["env"]
        self.assertEqual(["1", "1", "1"],
                         [env[k] for k in ("GH_PROMPT_DISABLED", "NO_COLOR", "GH_NO_UPDATE_NOTIFIER")])
        self.assertNotIn("GH_FORCE_TTY", env)
        self.assertNotIn("CLICOLOR_FORCE", env)


class ApiFailureTest(ApiTest):

    def errors(self, timeout=60):
        """The error of every call that returns one."""
        results = [self.call(function, *args, timeout=timeout) for function, args in (
            (workflow.gh_runs, ("ci.yml", "abc")), (workflow.gh_run, (7,)), (workflow.gh_jobs, (7,)))]
        for value, _ in results:
            self.assertIsNone(value)
        return [error for _, error in results] + [self.call(workflow.gh_cancel, 7, timeout=timeout)]

    def test_a_failing_gh(self):
        self.fake.answer("*", {"code": 1, "stderr": "gh: Not Found (HTTP 404)"})
        for error in self.errors():
            self.assertIn("HTTP 404", error)

    def test_a_hanging_gh(self):
        self.fake.answer("*", {"sleep": 60})
        for error in self.errors(timeout=1):
            self.assertIn("timed out", error)

    def test_a_missing_gh(self):
        with mock.patch.object(workflow, "GH", NO_GH):
            for error in self.errors():
                self.assertIn(NO_GH[0], error)

    def test_an_answer_that_is_not_the_expected_json(self):
        for answer in ({"text": "<html>"}, {"text": ""}, {"json": []}, {"json": {"workflow_runs": [1], "jobs": 1}}):
            self.fake.answer("GET *", answer)
            for function, args in ((workflow.gh_runs, ("ci.yml", "abc")), (workflow.gh_run, (7,)),
                                   (workflow.gh_jobs, (7,))):
                value, error = self.call(function, *args)
                self.assertIsNone(value, answer)
                self.assertTrue(error, answer)

    def test_one_failure_then_the_answer(self):
        self.fake.answer("GET actions/runs/7", {"json": {"id": 7}}, fail=1)
        self.assertIn("HTTP 502", self.call(workflow.gh_run, 7)[1])
        self.assertEqual(({"id": 7}, None), self.call(workflow.gh_run, 7))


class JobLogTest(ApiTest):

    def log(self, text, log_from=None):
        self.fake.answer("GET actions/jobs/5/logs", {"text": text})
        return workflow.gh_job_log(self.root, self.repository, 5, log_from, 60)

    def stamped(self, *lines):
        return "\ufeff" + "".join("2026-12-24T10:11:12.1234567Z %s\r\n" % line for line in lines)

    def coloured(self):
        return self.stamped("setup", self.ESC + "[31;1mfailing tests:" + self.ESC + "[0m", "  test_a")

    def test_a_coloured_log(self):
        self.assertEqual("setup\nfailing tests:\n  test_a", self.log(self.coloured()))
        self.assertEqual(self.sent("actions/jobs/5/logs", options=("--allow-escape-sequences",)), self.fake.calls())

    def test_starts_at_the_first_match(self):
        self.assertEqual("failing tests:\n  test_a", self.log(self.coloured(), "^failing"))
        self.assertEqual("tests: 1\ntests: 2", self.log(self.stamped("ran tests: 1", "tests: 2"), "tests:"))

    def test_the_last_200_lines_without_a_match(self):
        text = self.stamped(*("line %d" % n for n in range(300)))
        expected = "\n".join("line %d" % n for n in range(100, 300))
        self.assertEqual(expected, self.log(text))
        self.assertEqual(expected, self.log(text, "no such text"))

    def test_ends_at_the_last_error_of_the_runner(self):
        error = "##[error]Process completed with exit code 1."
        text = self.stamped("setup", error, "failing tests:", "  test_a", error, "Post job cleanup.", "git config")
        self.assertEqual("failing tests:\n  test_a\n" + error, self.log(text, "^failing"))
        self.assertEqual("setup\n%s\nfailing tests:\n  test_a\n%s" % (error, error), self.log(text))

    def test_long_cleanup_does_not_use_up_the_last_200_lines(self):
        text = self.stamped("boom", "##[error]exit code 1", *("cleanup %d" % n for n in range(300)))
        self.assertEqual("boom\n##[error]exit code 1", self.log(text))

    def test_a_match_after_the_last_error_is_kept(self):
        text = self.stamped("##[error]exit code 1", "summary: test_a", "end")
        self.assertEqual("summary: test_a\nend", self.log(text, "^summary"))

    def test_an_error_marker_inside_a_line_does_not_end_the_log(self):
        text = self.stamped("prints ##[error] here", "after")
        self.assertEqual("prints ##[error] here\nafter", self.log(text))

    def test_an_unreadable_log_says_so(self):
        for answer in ({"code": 1, "stderr": "gh: Not Found (HTTP 404)"}, {"text": ""}):
            self.fake.answer("*", answer)
            text = workflow.gh_job_log(self.root, self.repository, 5, None, 60)
            self.assertIn("log of job 5 cannot be read", text)
            self.assertEqual(1, len(text.splitlines()))


class OldGhJobLogTest(ApiTest):

    OLD = True

    def test_a_coloured_log_without_the_flag(self):
        self.fake.answer("GET actions/jobs/5/logs", {"text": "\x1b[32mok\x1b[0m\n"})
        self.assertEqual("ok", workflow.gh_job_log(self.root, self.repository, 5, None, 60))
        self.assertEqual(self.sent("actions/jobs/5/logs", options=("--allow-escape-sequences",))
                         + self.sent("actions/jobs/5/logs"), self.fake.calls())


def job(name, conclusion="success", **keys):
    """A job as GitHub lists it. A conclusion of None means that it is not complete."""
    return dict({"name": name, "status": "in_progress" if conclusion is None else "completed",
                 "conclusion": conclusion, "steps": [{"name": "Set up job"}], "runner_id": 7,
                 "runner_name": "runner-7"}, **keys)


def run(conclusion=None, **keys):
    return dict({"status": "in_progress" if conclusion is None else "completed", "conclusion": conclusion}, **keys)


NOT_STARTED = {"steps": [], "runner_id": 0, "runner_name": ""}


class MatchingJobsTest(unittest.TestCase):

    def names(self, patterns):
        jobs = [job("test (ubuntu)"), job("test (windows)"), job("Lint")]
        return [j["name"] for j in workflow.matching_jobs(jobs, patterns)]

    def test_patterns_are_case_sensitive_globs(self):
        self.assertEqual(["test (ubuntu)", "test (windows)"], self.names(["test (*)"]))
        self.assertEqual(["Lint"], self.names(["Lint", "lint"]))
        self.assertEqual([], self.names(["lint"]))

    def test_without_the_key_all_jobs_match(self):
        self.assertEqual(3, len(self.names(None)))


class DecisionTest(unittest.TestCase):

    def decide(self, *jobs, patterns=None, conclusion="success"):
        return workflow.decide_gate(run(conclusion), list(jobs), patterns)

    def test_every_job_that_ran_succeeded(self):
        self.assertEqual("pass", self.decide(job("a"), job("b", "skipped")).outcome)

    def test_any_failure_fails(self):
        failed = job("b", "failure")
        decision = self.decide(job("a", "cancelled"), failed, job("c"), job("d", "failure", **NOT_STARTED))
        self.assertEqual(("fail", [failed]), (decision.outcome, decision.failed))

    def test_a_failure_without_steps_on_a_runner_is_a_failure(self):
        for keys in ({"steps": []}, {"runner_id": 0, "runner_name": ""}):
            self.assertEqual("fail", self.decide(job("a", "failure", **keys)).outcome, keys)

    def test_other_conclusions_give_no_result(self):
        for conclusion in ("cancelled", "timed_out", "startup_failure", "action_required", "stale", "neutral",
                           "something_new"):
            decision = self.decide(job("a"), job("b", conclusion))
            self.assertEqual(("none", []), (decision.outcome, decision.failed), conclusion)
            self.assertIn("b (%s)" % conclusion, decision.reason)

    def test_no_job_matches(self):
        decision = self.decide(job("build"), job("lint"), patterns=["test*", "e2e"], conclusion="cancelled")
        self.assertEqual("none", decision.outcome)
        for part in ("test*", "e2e", "build", "lint", "cancelled"):
            self.assertIn(part, decision.reason)

    def test_a_run_without_jobs(self):
        self.assertEqual("none", self.decide(conclusion="startup_failure").outcome)

    def test_only_skipped_jobs(self):
        decision = self.decide(job("test", "skipped"), job("lint"), patterns=["test"])
        self.assertEqual("none", decision.outcome)
        for part in ("skipped", "test", "lint", "success"):
            self.assertIn(part, decision.reason)

    def test_a_job_that_never_started_is_no_result(self):
        for keys in (NOT_STARTED, {"steps": [], "runner_id": None, "runner_name": None}):
            stuck = job("a", "failure", **keys)
            decision = self.decide(stuck, job("b"))
            self.assertEqual(("none", [], [stuck]), (decision.outcome, decision.failed, decision.not_started))
            self.assertIn("a (did not start)", decision.reason)

    def test_one_run_gives_two_gates_different_results(self):
        jobs = (job("linux"), job("windows", "failure"))
        self.assertEqual("pass", self.decide(*jobs, patterns=["linux"]).outcome)
        self.assertEqual("fail", self.decide(*jobs, patterns=["windows"]).outcome)

    def test_without_jobs_only_a_complete_run_decides(self):
        self.assertEqual("undecided", self.decide(job("a"), conclusion=None).outcome)
        self.assertEqual("undecided", self.decide(job("a", "failure"), conclusion=None).outcome)
        self.assertEqual("undecided", self.decide(conclusion=None).outcome)

    def test_when_all_patterns_match_the_gate_is_decided_early(self):
        jobs = (job("linux"), job("windows", None))
        self.assertEqual("pass", self.decide(*jobs, patterns=["lin*"], conclusion=None).outcome)
        for patterns in (["lin*", "mac"], ["*"], []):
            self.assertEqual("undecided", self.decide(*jobs, patterns=patterns, conclusion=None).outcome, patterns)

    def test_an_incomplete_job_is_undecided_in_a_complete_run(self):
        self.assertEqual("undecided", self.decide(job("a", "failure"), job("b", None)).outcome)


class ChooseRunTest(unittest.TestCase):

    def choose(self, patterns, *candidates):
        chosen = workflow.choose_run(candidates, patterns)
        return chosen and chosen["id"]

    def test_a_partly_cancelled_run(self):
        candidate = (run("cancelled", id=1), [job("linux"), job("windows", "cancelled")])
        self.assertEqual(1, self.choose(["linux"], candidate))
        self.assertIsNone(self.choose(["windows"], candidate))
        self.assertIsNone(self.choose(None, candidate))

    def test_the_newest_usable_run(self):
        newest = (run("failure", id=3), [job("a", "failure")])
        older = (run("success", id=2), [job("a")])
        oldest = (run("success", id=1), [job("a")])
        self.assertEqual(2, self.choose(None, newest, older, oldest))

    def test_a_run_in_progress(self):
        for jobs in ([], [job("a", None)], [job("a"), job("b", None)]):
            self.assertEqual(1, self.choose(None, (run(id=1), jobs)), jobs)
        # a job listed late is not missing yet
        self.assertEqual(1, self.choose(["a"], (run(id=1), [job("b")])))

    def test_failed_or_cancelled_jobs_need_a_new_run_before_the_run_is_complete(self):
        for conclusion in ("failure", "cancelled"):
            self.assertIsNone(self.choose(None, (run(id=1), [job("a", conclusion), job("b", None)])), conclusion)

    def test_missing_jobs_need_a_new_run(self):
        self.assertIsNone(self.choose(["a"], (run("success", id=1), [job("b")])))
        self.assertIsNone(self.choose(["a"], (run("success", id=1), [job("a", "skipped")])))
        self.assertIsNone(self.choose(None))


class FakeClock:

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0)


class SleepTest(unittest.TestCase):

    def test_a_limit_that_passed_is_no_error(self):
        workflow._sleep(-1)


class SessionProject(BranchProject):
    """A session against the fake gh and the bare remote, with a clock that only sleeping moves."""

    BRANCH = BranchProject.PREFIX + "main"
    RUNS = "GET actions/workflows/ci.yml/runs*"

    def setUp(self):
        super().setUp()
        self.fake = FakeGh(tempfile.mkdtemp(dir=self.outside))
        self.set_gates({}, github={"pollSec": 100})  # few polls: each one starts the fake gh
        self.clock = FakeClock()
        for name, value in (("GH", self.fake.command), ("_clock", self.clock), ("_sleep", self.clock.sleep)):
            patcher = mock.patch.object(workflow, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.results = {}

    def gates(self, **patterns):
        """Gates of the workflow ci.yml, one per keyword, with these job patterns."""
        return [(name, {"command": "x", "github": dict({"workflow": "ci.yml"}, **({"jobs": [p]} if p else {}))})
                for name, p in patterns.items()]

    def runs(self, *answers, **keys):
        """The answers to the run list: each is a list of runs."""
        self.fake.answer(self.RUNS, *({"json": {"workflow_runs": list(a)}} for a in answers), **keys)

    def github_run(self, run_id, jobs, conclusion=None):
        record = run(conclusion, id=run_id, html_url="https://github.com/octo/app/actions/runs/%d" % run_id)
        self.fake.answer("GET actions/runs/%d" % run_id, {"json": record})
        self.jobs(run_id, jobs)
        self.fake.answer("POST actions/runs/%d/cancel" % run_id, {"json": {}})
        return record

    def jobs(self, run_id, *answers):
        self.fake.answer("GET actions/runs/%d/jobs*" % run_id,
                         *({"json": {"total_count": len(a), "jobs": [dict(j, id=n) for n, j in enumerate(a)]}}
                           for a in answers))

    def report(self, name, decision, url):
        self.results[name] = (decision, url)

    def session(self, gates, budget=3600, report=None):
        session = workflow.GithubSession(self.root, self.config(), {})
        try:
            session.start(gates, self.clock.now + budget)
            session.wait(report or self.report)
        finally:
            self.notes = session.close()
        return session

    def outcomes(self):
        return {name: decision.outcome for name, (decision, _) in self.results.items()}

    def reason(self, name="g"):
        return self.results[name][0].reason

    def paths(self, method="GET"):
        found = []
        for args in self.fake.calls():
            if (args[args.index("-X") + 1] if "-X" in args else "GET") == method:
                found.append(args[-1].split("/", 3)[-1])
        return found

    def cancelled(self):
        return [int(path.split("/")[2]) for path in self.paths("POST")]


class SessionTest(SessionProject):

    def test_two_gates_share_one_push_and_one_run(self):
        reads = self.record_pushes()
        record = self.github_run(5, [job("linux", None), job("windows", None)])
        self.jobs(5, [job("linux", None), job("windows", None)], [job("linux"), job("windows", "failure")])
        self.runs([], [record])
        self.session(self.gates(linux="linux", windows="windows"))
        self.assertEqual({"linux": "pass", "windows": "fail"}, self.outcomes())
        self.assertEqual(record["html_url"], self.results["linux"][1])
        self.assertEqual(["windows"], [j["name"] for j in self.results["windows"][0].failed])
        self.assertEqual([(self.commit, self.BRANCH), ("0" * 40, self.BRANCH)], reads())
        self.assertEqual(2, len([p for p in self.paths() if p.startswith("actions/runs/5/jobs")]))
        self.assertEqual([], self.notes)

    def test_start_does_not_wait_for_the_pushed_run(self):
        self.runs([])
        session = workflow.GithubSession(self.root, self.config(), {})
        session.start(self.gates(g=None), self.clock.now + 3600)
        self.assertEqual(1000.0, self.clock.now)
        self.assertEqual(1, len(self.fake.calls()))
        self.assertEqual(self.commit, self.refs()[self.BRANCH])
        self.assertEqual(60, session.reserve)

    def test_a_small_budget_reserves_a_quarter(self):
        self.runs([])
        session = workflow.GithubSession(self.root, self.config(), {})
        session.start(self.gates(g=None), self.clock.now + 100)
        self.assertEqual(25, session.reserve)
        session.wait(self.report)
        self.assertEqual(1075.0, self.clock.now)
        self.assertIn("quality.timeoutSec", self.reason())

    def test_a_run_in_progress_is_reused_without_a_push(self):
        self.run_git("push", "-q", "origin", self.commit + ":" + self.BRANCH)
        reads = self.record_pushes()
        record = self.github_run(5, [job("a", None)])
        self.jobs(5, [job("a", None)], [job("a")])
        self.runs([record])
        self.session(self.gates(g=None, h="a"))
        self.assertEqual("pass", self.outcomes()["h"])
        self.assertEqual([("0" * 40, self.BRANCH)], reads())  # only the deletion
        self.assertNotIn(self.BRANCH, self.refs())

    def test_a_partly_cancelled_run_needs_one_push(self):
        reads = self.record_pushes()
        old = self.github_run(5, [job("linux"), job("windows", "cancelled")], conclusion="cancelled")
        new = self.github_run(6, [job("windows")], conclusion="success")
        self.runs([old], [old], [new, old])
        self.session(self.gates(linux="linux", windows="windows"))
        self.assertEqual({"linux": "pass", "windows": "pass"}, self.outcomes())
        self.assertEqual((old["html_url"], new["html_url"]),
                         (self.results["linux"][1], self.results["windows"][1]))
        self.assertEqual(1, [local for local, _ in reads()].count(self.commit))
        self.assertEqual([], self.cancelled())

    def test_a_gh_that_fails_once(self):
        record = self.github_run(5, [job("a")], conclusion="success")
        self.runs([], [record], fail=1)
        self.fake.answer("GET actions/runs/5/jobs*", {"json": {"total_count": 1, "jobs": [dict(job("a"), id=1)]}},
                         fail=1)
        self.session(self.gates(g=None))
        self.assertEqual({"g": "pass"}, self.outcomes())

    def test_a_gh_that_never_works_pushes_nothing(self):
        reads = self.record_pushes()
        self.fake.answer("*", {"code": 1, "stderr": "gh: Server Error (HTTP 502)"})
        self.session(self.gates(g=None))
        self.assertEqual({"g": "none"}, self.outcomes())
        self.assertIn("HTTP 502", self.reason())
        self.assertEqual(1300.0, self.clock.now)
        self.assertEqual([], reads())

    def test_a_missing_gh_is_no_result_at_once(self):
        reads = self.record_pushes()
        with mock.patch.object(workflow, "GH", NO_GH):
            self.session(self.gates(g=None))
        self.assertIn(NO_GH[0], self.reason())
        self.assertEqual((1000.0, []), (self.clock.now, reads()))

    def test_a_workflow_that_github_does_not_know_yet_is_pushed(self):
        record = self.github_run(5, [job("a")], conclusion="success")
        self.fake.answer(self.RUNS, {"code": 1, "stderr": "gh: Not Found (HTTP 404)"},
                         {"json": {"workflow_runs": [record]}})
        self.session(self.gates(g=None))
        self.assertEqual({"g": "pass"}, self.outcomes())

    def test_a_run_that_never_appears(self):
        self.runs([])
        self.session(self.gates(g=None))
        self.assertIn("`push` trigger for `specloop-ci/**`", self.reason())
        self.assertIsNone(self.results["g"][1])
        self.assertEqual(1300.0, self.clock.now)
        self.assertNotIn(self.BRANCH, self.refs())

    def test_an_unusable_remote_is_no_result(self):
        self.run_git("remote", "set-url", "origin", self.bare)
        self.session(self.gates(g=None))
        self.assertIn("host/owner/repo", self.reason())

    def test_a_refused_prefix_is_raised(self):
        self.set_gates({}, github={"branchPrefix": ""})
        with self.assertRaises(workflow.RefusedPrefix):
            self.session(self.gates(g=None))
        self.assertEqual(([], []), (self.notes, self.fake.calls()))

    def test_a_refused_push_is_no_result(self):
        self.write(".git/hooks/pre-push", "#!/bin/sh\necho no-push-today >&2\nexit 1\n")
        os.chmod(os.path.join(self.root, ".git", "hooks", "pre-push"), 0o755)
        self.runs([])
        self.session(self.gates(g=None))
        self.assertIn("no-push-today", self.reason())
        self.assertEqual([], self.notes)


class SessionCancelTest(SessionProject):

    def test_a_run_that_no_gate_needs_is_cancelled_while_others_wait(self):
        first = self.github_run(5, [job("a"), job("slow", None)])
        other = self.github_run(8, [job("b", None)])
        self.jobs(8, [job("b", None)], [job("b")])
        self.runs([first])
        self.fake.answer("GET actions/workflows/o.yml/runs*", {"json": {"workflow_runs": [other]}})
        gates = self.gates(g="a") + [("h", {"command": "x", "github": {"workflow": "o.yml", "jobs": ["b"]}})]
        seen = []
        self.session(gates, report=lambda name, *_: seen.append((name, self.cancelled())))
        self.assertEqual([("g", []), ("h", [5])], seen)
        self.assertEqual([5, 8], self.cancelled())

    def test_a_run_is_kept_while_a_gate_needs_it(self):
        record = self.github_run(5, [job("a"), job("b", None)])
        self.jobs(5, [job("a"), job("b", None)], [job("a"), job("b", None)], [job("a"), job("b")])
        self.runs([record])
        seen = []
        self.session(self.gates(g="a", h="b"), report=lambda name, *_: seen.append((name, self.cancelled())))
        self.assertEqual([("g", []), ("h", [])], seen)

    def test_a_report_that_returns_true_ends_the_waiting(self):
        record = self.github_run(5, [job("a", "failure"), job("b", None)])
        self.runs([], [record])
        seen = []
        self.session(self.gates(g="a", h="b"), report=lambda name, *_: seen.append(name) or True)
        self.assertEqual((["g"], [5]), (seen, self.cancelled()))

    def test_the_timeout_of_a_gate_counts_from_the_push(self):
        record = self.github_run(5, [job("a", None)])
        self.runs([], [record])
        gates = self.gates(g=None)
        gates[0][1]["timeoutSec"] = 40
        session = workflow.GithubSession(self.root, self.config(), {})
        session.start(gates, self.clock.now + 3600)
        self.clock.sleep(30)  # local gates
        session.wait(self.report)
        self.assertEqual(1040.0, self.clock.now)
        self.assertIn("timeoutSec (40 s)", self.reason())
        self.assertEqual([5], self.cancelled())
        self.assertEqual([], session.close())

    def test_the_deadline_keeps_the_last_error(self):
        record = self.github_run(5, [job("a", None)])
        self.runs([], [record])
        self.fake.answer("GET actions/runs/5", {"code": 1, "stderr": "gh: Server Error (HTTP 503)"})
        self.session(self.gates(g=None), budget=1000)
        self.assertEqual(1940.0, self.clock.now)
        self.assertIn("quality.timeoutSec", self.reason())
        self.assertIn("HTTP 503", self.reason())
        self.assertEqual(record["html_url"], self.results["g"][1])
        self.assertEqual([5], self.cancelled())

    def test_a_failed_first_poll_after_long_local_gates_is_retried(self):
        self.set_gates({}, github={"pollSec": 15})
        record = self.github_run(5, [job("a")], conclusion="success")
        self.runs([])
        session = workflow.GithubSession(self.root, self.config(), {})
        session.start(self.gates(g=None), self.clock.now + 3600)
        self.clock.sleep(400)  # local gates take longer than startTimeoutSec
        calls = []

        def gh_runs(root, repository, name, sha, timeout):
            calls.append(timeout)
            if len(calls) > 1:
                return [record], None
            self.clock.sleep(timeout)  # longer than pollSec
            return None, "timed out"

        with mock.patch.object(workflow, "gh_runs", gh_runs):
            session.wait(self.report)
        self.assertEqual({"g": "pass"}, self.outcomes())
        self.assertEqual([], session.close())

    def test_close_retries_a_failed_lookup_after_long_local_gates(self):
        record = self.github_run(5, [job("a", None)])
        self.runs([])
        session = workflow.GithubSession(self.root, self.config(), {})
        session.start(self.gates(g=None), self.clock.now + 3600)
        self.clock.sleep(400)
        self.fake.answer(self.RUNS, {"json": {"workflow_runs": [record]}}, fail=1)
        self.assertEqual([], session.close())
        self.assertEqual([5], self.cancelled())

    def test_close_waits_shortly_for_a_run_that_is_not_listed_yet(self):
        record = self.github_run(5, [job("a", None)])
        self.runs([], [], [record])
        session = workflow.GithubSession(self.root, self.config(), {})
        session.start(self.gates(g=None), self.clock.now + 3600)
        self.assertEqual([], session.close())
        self.assertEqual([5], self.cancelled())
        self.assertNotIn(self.BRANCH, self.refs())

    def test_close_gives_up_on_a_run_that_stays_unlisted(self):
        self.runs([])
        session = workflow.GithubSession(self.root, self.config(), {})
        session.start(self.gates(g=None), self.clock.now + 3600)
        notes = session.close()
        self.assertEqual(1, len(notes))
        self.assertIn("ci.yml", notes[0])
        self.assertLessEqual(self.clock.now, 1000.0 + workflow.GITHUB_RESERVE_SEC)

    def hang_the_run_list(self):
        def gh_runs(root, repository, name, sha, timeout):
            self.clock.sleep(timeout)
            return None, "no answer"
        return mock.patch.object(workflow, "gh_runs", gh_runs)

    def test_a_hanging_run_list_leaves_time_to_delete_the_branch(self):
        self.runs([])
        session = workflow.GithubSession(self.root, self.config(), {})
        session.start(self.gates(g=None), self.clock.now + 3600)
        with self.hang_the_run_list():
            notes = session.close()
        self.assertEqual(1, len(notes), notes)
        self.assertNotIn(self.BRANCH, self.refs())
        self.assertLess(self.clock.now, 1000.0 + workflow.GITHUB_RESERVE_SEC)

    def test_a_hanging_run_list_leaves_time_to_cancel_an_open_run(self):
        record = self.github_run(5, [job("a", None)])
        self.runs([record])
        self.fake.answer("GET actions/workflows/o.yml/runs*", {"json": {"workflow_runs": []}})
        session = workflow.GithubSession(self.root, self.config(), {})
        session.start(self.gates(g="a") + [("h", {"command": "x", "github": {"workflow": "o.yml"}})],
                      self.clock.now + 3600)
        with self.hang_the_run_list():
            notes = session.close()
        self.assertEqual(1, len(notes), notes)
        self.assertEqual([5], self.cancelled())
        self.assertNotIn(self.BRANCH, self.refs())
        self.assertLess(self.clock.now, 1000.0 + workflow.GITHUB_RESERVE_SEC)

    def test_the_deletion_before_a_push_uses_the_same_time(self):
        target = workflow.SnapshotTarget("origin", "url", self.BRANCH, self.commit)
        with mock.patch.object(workflow, "delete_snapshot", lambda *args: self.clock.sleep(40)), \
                mock.patch.object(workflow, "_checked_git") as git:
            workflow.push_snapshot(self.root, self.config(), target, self.commit, 100)
        self.assertEqual(60, git.call_args[0][2])

    def test_the_branch_is_deleted_after_an_exception(self):
        record = self.github_run(5, [job("a")], conclusion="success")
        self.runs([], [record])
        with self.assertRaises(KeyError):
            self.session(self.gates(g=None), report=mock.Mock(side_effect=KeyError("boom")))
        self.assertNotIn(self.BRANCH, self.refs())

    def test_a_failed_cancel_and_deletion_are_only_notes(self):
        record = self.github_run(5, [job("a", None)])
        self.fake.answer("POST *", {"code": 1, "stderr": "gh: Forbidden (HTTP 403)"})
        self.runs([], [record])

        def report(*_):
            self.run_git("-C", self.bare, "update-ref", self.BRANCH, self.head)

        gates = self.gates(g=None)
        gates[0][1]["timeoutSec"] = 1
        self.session(gates, report=report)
        self.assertEqual(2, len(self.notes), self.notes)
        self.assertIn("HTTP 403", self.notes[0])
        self.assertIn("was not deleted", self.notes[1])

    def test_close_never_raises(self):
        record = self.github_run(5, [job("a", None)])
        self.runs([], [record])
        session = workflow.GithubSession(self.root, self.config(), {})
        session.start(self.gates(g=None), self.clock.now + 3600)
        with mock.patch.object(workflow, "gh_runs", side_effect=RuntimeError("odd")), \
                mock.patch.object(workflow, "delete_snapshot", side_effect=RuntimeError("worse")):
            notes = session.close()
        self.assertIn("odd", " ".join(notes))
        self.assertIn("worse", " ".join(notes))


class StopTest(SessionProject, GateProject):
    """GitHub gates through the Stop hook, in single mode."""

    def setUp(self):
        super().setUp()
        self.write_json("config.local.json", CONSENT)
        self.reads = self.record_pushes()

    def start(self, gates, **quality):
        self.configure(gates, dict({"mode": "mixed", "github": {"workflow": "ci.yml", "pollSec": 100}}, **quality))
        self.start_implement()

    def remote_gate(self, jobs="a", **keys):
        return dict({"command": "exit 1", "runOn": "github", "github": {"jobs": [jobs]}}, **keys)

    def stop(self):
        return workflow.handle_stop(self.root, {})

    def results_of_gates(self):
        return self.state()["qualityResults"]

    def github_passes(self, *jobs):
        record = self.github_run(5, [job(name) for name in jobs or "a"], conclusion="success")
        self.runs([], [record])
        return record

    def log(self, name):
        return self.read(self.run_path("quality", name + ".log"))

    def pushed(self):
        return [local for local, _ in self.reads() if local != "0" * 40]

    def test_a_local_gate_runs_while_github_runs_and_results_keep_the_declared_order(self):
        record = self.github_passes()
        seen = "git -C '%s' rev-parse -q --verify %s" % (self.bare, self.BRANCH)
        self.start({"remote": self.remote_gate(), "local": {"command": seen}})
        out = self.stop()
        self.assertIn("quality gates passed: remote, local", out["reason"])
        results = self.results_of_gates()
        self.assertEqual(("github", record["html_url"]),
                         (results["remote"]["ranOn"], results["remote"]["url"]))
        self.assertEqual("local", results["local"]["ranOn"])
        self.assertNotIn("url", results["local"])
        report = self.read(self.run_path("quality.md"))
        self.assertLess(report.index("| remote |"), report.index("| local |"))
        self.assertIn(record["html_url"], self.log("remote"))
        self.assertIn("spec.md", self.log("remote"))  # left out of the snapshot
        self.assertNotIn(self.BRANCH, self.refs())

    def test_a_failed_job_blocks_the_phase_and_uses_one_iteration(self):
        record = self.github_run(5, [job("a", "failure")], conclusion="failure")
        self.runs([], [record])
        self.fake.answer("GET actions/jobs/0/logs", {"text": "noise\nFAILED: boom\n"})
        self.start({"g": self.remote_gate(github={"jobs": ["a"], "logFrom": "FAILED"}, hint="Fix it.")})
        before = self.state()["iter"]
        out = self.stop()
        self.assertEqual("block", out["decision"])
        for text in ("Quality gates failed: g", "failed on GitHub", "Fix it.", "### Job a", "FAILED: boom",
                     record["html_url"]):
            self.assertIn(text, out["reason"])
        self.assertNotIn("noise", out["reason"])
        state = self.state()
        self.assertEqual((before + 1, "fail"), (state["iter"], state["qualityResults"]["g"]["result"]))

    def test_a_warn_gate_that_fails_on_github_only_warns(self):
        record = self.github_run(5, [job("a", "failure")], conclusion="failure")
        self.runs([], [record])
        self.fake.answer("GET actions/jobs/0/logs", {"text": "boom\n"})
        self.start({"g": self.remote_gate(level="warn")})
        self.assertIn("g (failed on GitHub", self.stop()["reason"])
        self.assertEqual("warn", self.results_of_gates()["g"]["result"])

    def test_no_result_pauses_and_uses_no_iteration(self):
        record = self.github_run(5, [job("a", "failure", check_run_url="x/check-runs/7", **NOT_STARTED)], conclusion="failure")
        self.runs([], [record])
        self.fake.answer("GET check-runs/7/annotations", {"json": [{"message": "spending limit reached"}]})
        self.start({"g": self.remote_gate()})
        before = self.state()["iter"]
        out = self.stop()
        state = self.state()
        self.assertEqual(("paused", before), (state["status"], state["iter"]))
        self.assertIn("spending limit reached", state["qualityResults"]["g"]["reason"])
        self.assertIn("spending limit reached", out["systemMessage"])
        self.assertIn("spending limit reached", self.log("g"))

    def test_a_missing_gh_pauses(self):
        self.start({"g": self.remote_gate()})
        with mock.patch.object(workflow, "GH", NO_GH):
            self.stop()
        self.assertEqual("paused", self.state()["status"])
        self.assertIn(NO_GH[0], self.results_of_gates()["g"]["reason"])

    def test_a_refused_prefix_is_broken(self):
        self.start({"g": self.remote_gate()},
                   github={"workflow": "ci.yml", "branchPrefix": "m"})
        self.run_git("branch", "-m", "ain")
        self.stop()
        self.assertIn("branchPrefix", self.results_of_gates()["g"]["reason"])
        self.assertEqual(("paused", []), (self.state()["status"], self.reads()))

    def protected(self, **quality):
        self.write("keep.txt")
        self.run_git("add", "keep.txt")
        self.run_git("commit", "-q", "-m", "keep")
        self.start({"guarded": self.remote_gate(protect=["keep.txt"]),
                    "forbidding": self.remote_gate(forbid=["TODO"]),
                    "local": {"command": "echo ran > .claude/ran"}}, **quality)
        self.write("keep.txt", "changed\n")
        self.write("a.txt", "TODO\n")

    def test_protection_fails_its_gate_before_a_push_and_starts_no_run(self):
        self.protected()
        out = self.stop()
        self.assertEqual("block", out["decision"])
        self.assertEqual([], self.fake.calls())
        self.assertEqual([], self.reads())
        results = self.results_of_gates()
        self.assertEqual(["fail", "fail", "pass"],
                         [results[n]["result"] for n in ("guarded", "forbidding", "local")])
        self.assertNotIn("ranOn", results["guarded"])

    def test_a_protection_failure_with_fail_fast_pushes_nothing(self):
        self.protected(failFast=True)
        self.stop()
        self.assertEqual(([], []), (self.fake.calls(), self.reads()))
        self.assertFalse(self.exists(".claude/ran"))

    def test_a_gate_that_passes_protection_still_runs(self):
        self.github_passes()
        self.start({"guarded": self.remote_gate(forbid=["TODO"]), "g": self.remote_gate()})
        self.write("a.txt", "TODO\n")
        self.stop()
        self.assertEqual(1, len(self.pushed()))
        self.assertEqual("pass", self.results_of_gates()["g"]["result"])

    def rerun(self):
        workflow.update_state(self.root, lambda s: s.update(phase="implement", status="active"))
        return self.stop()

    def test_a_github_pass_is_reused_without_a_gh_call(self):
        record = self.github_passes()
        self.start({"g": self.remote_gate()})
        self.stop()
        calls, reads = self.fake.calls(), self.reads()
        self.rerun()
        self.assertEqual((calls, reads), (self.fake.calls(), self.reads()))
        result = self.results_of_gates()["g"]
        self.assertEqual((True, "github", record["html_url"]), (result["reused"], result["ranOn"], result["url"]))

    def test_a_pass_is_not_reused_in_the_other_place(self):
        self.github_passes()
        self.start({"g": self.remote_gate(command="exit 0")}, mode="local")
        self.stop()
        self.assertEqual("local", self.results_of_gates()["g"]["ranOn"])
        workflow.update_state(self.root, lambda s: s.update(qualityMode="mixed"))
        self.rerun()
        result = self.results_of_gates()["g"]
        self.assertEqual(("github", None), (result["ranOn"], result.get("reused")))
        workflow.update_state(self.root, lambda s: s.update(qualityMode="local"))
        self.rerun()
        result = self.results_of_gates()["g"]
        self.assertEqual(("local", None), (result["ranOn"], result.get("reused")))

    def test_the_key_of_a_local_gate_is_unchanged(self):
        definition = json.dumps(["g", {"command": "x"}, "x"], sort_keys=True)
        self.assertEqual(hashlib.sha256((definition + "\ntree").encode("utf-8")).hexdigest(),
                         workflow.gate_key("g", {"command": "x"}, None, "tree"))

    def earlier(self, *names):
        workflow.update_state(self.root, lambda s: s.update(
            qualityResults={name: {"result": "pass", "key": "old"} for name in names}))

    def start_fallback(self, gates, **quality):
        github = {"workflow": "ci.yml", "pollSec": 100, "onUnavailable": "local"}
        self.start(gates, **dict({"github": github}, **quality))

    def broken_gh(self):
        self.fake.answer(self.RUNS, {"code": 1, "stderr": "gh: Server Error (HTTP 502)"})

    def marking(self, code=0):
        return "echo ran >> .claude/ran; exit %d" % code

    def test_local_runs_the_command_when_gh_never_works(self):
        self.broken_gh()
        self.start_fallback({"g": self.remote_gate(command="echo from here")})
        out = self.stop()
        self.assertIn("quality gates passed: g", out["reason"])
        result = self.results_of_gates()["g"]
        self.assertEqual(("pass", "local"), (result["result"], result["ranOn"]))
        self.assertIn("HTTP 502", result["githubReason"])
        self.assertNotIn("url", result)
        log = self.log("g")
        self.assertTrue(log.startswith("[specloop] GitHub gave no result: "), log)
        self.assertIn("HTTP 502", log.splitlines()[0])
        self.assertIn("from here", log)

    def test_local_fails_the_phase_when_gh_is_missing_and_the_command_fails(self):
        self.start_fallback({"g": self.remote_gate(command="echo boom; exit 1")})
        with mock.patch.object(workflow, "GH", NO_GH):
            out = self.stop()
        self.assertEqual("block", out["decision"])
        self.assertIn("boom", out["reason"])
        result = self.results_of_gates()["g"]
        self.assertEqual(("fail", "local"), (result["result"], result["ranOn"]))
        self.assertIn(NO_GH[0], result["githubReason"])

    def test_local_runs_after_the_waiting_for_the_other_gates(self):
        record = self.github_run(5, [job("a", "cancelled"), job("b", None)])
        self.jobs(5, [job("a", "cancelled"), job("b", None)], [job("a", "cancelled"), job("b")])
        self.runs([], [record])
        self.start_fallback({"a": self.remote_gate("a", command="exit 0"), "b": self.remote_gate("b")})
        self.stop()
        results = self.results_of_gates()
        self.assertEqual(("pass", "local"), (results["a"]["result"], results["a"]["ranOn"]))
        self.assertIn("cancelled", results["a"]["githubReason"])
        self.assertEqual(("pass", "github"), (results["b"]["result"], results["b"]["ranOn"]))
        self.assertIn(record["html_url"], self.log("a"))

    def test_local_does_not_run_after_a_failure_with_fail_fast(self):
        record = self.github_run(5, [job("a", "cancelled"), job("b", "failure")], conclusion="failure")
        self.runs([], [record])
        self.fake.answer("GET actions/jobs/1/logs", {"text": "boom\n"})
        self.start_fallback({"a": self.remote_gate("a", command=self.marking()), "b": self.remote_gate("b")},
                            failFast=True)
        self.stop()
        self.assertFalse(self.exists(".claude/ran"))
        self.assertNotIn("a", self.results_of_gates())

    def assert_broken_for_both(self, cause):
        self.assertEqual("paused", self.state()["status"])
        result = self.results_of_gates()["g"]
        self.assertEqual("broken", result["result"])
        self.assertIn("HTTP 502", result["reason"])
        self.assertIn(cause, result["reason"])

    def test_local_with_no_time_left_is_broken_and_names_both_causes(self):
        self.broken_gh()
        self.start_fallback({"g": self.remote_gate(command=self.marking())})
        with mock.patch.object(workflow, "_sleep", lambda seconds: self.clock.sleep(100000)):
            self.stop()
        self.assert_broken_for_both("is exhausted")
        self.assertFalse(self.exists(".claude/ran"))

    def test_local_with_a_broken_command_names_both_causes(self):
        self.broken_gh()
        self.start_fallback({"g": self.remote_gate(command="exit 127")})
        self.stop()
        self.assert_broken_for_both("command not found")

    def test_pause_does_not_run_the_command(self):
        self.broken_gh()
        self.start({"g": self.remote_gate(command=self.marking())})
        self.stop()
        self.assertEqual("paused", self.state()["status"])
        self.assertFalse(self.exists(".claude/ran"))

    def test_missing_consent_stays_broken_with_local(self):
        self.start_fallback({"g": self.remote_gate(command=self.marking())})
        self.write_json("config.local.json", {})
        self.stop()
        self.assertEqual("paused", self.state()["status"])
        self.assertFalse(self.exists(".claude/ran"))

    def test_a_refused_prefix_stays_broken_with_local(self):
        self.start_fallback({"g": self.remote_gate(command=self.marking())}, github={
            "workflow": "ci.yml", "branchPrefix": "m", "onUnavailable": "local"})
        self.run_git("branch", "-m", "ain")
        self.stop()
        self.assertIn("branchPrefix", self.results_of_gates()["g"]["reason"])
        self.assertFalse(self.exists(".claude/ran"))

    def test_a_fallback_pass_is_reused_here_but_not_as_a_github_pass(self):
        self.broken_gh()
        self.start_fallback({"g": self.remote_gate(command=self.marking())})
        self.stop()
        self.rerun()
        result = self.results_of_gates()["g"]
        self.assertEqual((True, "local"), (result["reused"], result["ranOn"]))
        self.assertEqual(1, self.log("g").count("GitHub gave no result"))
        self.assertEqual("ran\n", self.read(os.path.join(self.root, ".claude", "ran")))
        self.github_passes()
        self.rerun()
        result = self.results_of_gates()["g"]
        self.assertEqual(("github", None), (result["ranOn"], result.get("reused")))

    def test_a_reused_fallback_pass_keeps_cleanup_notes_out_of_its_output(self):
        self.runs([])  # pushed, then no run in time, so there is a branch to delete
        self.start_fallback({"g": self.remote_gate(command="exit 0")})
        with mock.patch.object(workflow, "delete_snapshot", lambda *args: "branch was not deleted"):
            self.stop()
            self.rerun()
        self.assertTrue(self.results_of_gates()["g"]["reused"])
        self.assertTrue(self.log("g").endswith("[specloop] the command, run here:\n"), self.log("g"))

    def test_fail_fast_cancels_the_run_and_keeps_earlier_results(self):
        record = self.github_run(5, [job("a", "failure"), job("b", None)])
        self.runs([], [record])
        self.fake.answer("GET actions/jobs/0/logs", {"text": "boom\n"})
        self.start({"a": self.remote_gate("a"), "b": self.remote_gate("b")}, failFast=True)
        self.earlier("b")
        self.stop()
        self.assertEqual([5], self.cancelled())
        self.assertEqual("fail", self.results_of_gates()["a"]["result"])
        self.assertEqual("old", self.results_of_gates()["b"]["key"])

    def test_a_failing_local_gate_with_fail_fast_cancels_the_run(self):
        record = self.github_run(5, [job("a", None)])
        self.runs([record])
        self.start({"a": self.remote_gate(), "local": {"command": "exit 1"}}, failFast=True)
        self.earlier("a")
        self.stop()
        self.assertEqual([5], self.cancelled())
        self.assertEqual("old", self.results_of_gates()["a"]["key"])

    def test_gates_decided_when_one_breaks_keep_their_records(self):
        record = self.github_run(5, [job("a", "cancelled"), job("b"), job("c", None)])
        self.runs([], [record])
        self.start({"a": self.remote_gate("a"), "b": self.remote_gate("b"), "c": self.remote_gate("c")})
        self.stop()
        results = self.results_of_gates()
        self.assertEqual({"a": "broken", "b": "pass"}, {n: r["result"] for n, r in results.items()})
        self.assertEqual("a", self.state()["pausedFor"]["gate"])

    def check_a_failure_beside_no_result(self, *order):
        record = self.github_run(5, [job("a", "failure"), job("b", "cancelled")], conclusion="failure")
        self.runs([], [record])
        self.fake.answer("GET actions/jobs/0/logs", {"text": "boom\n"})
        self.start({name: self.remote_gate(name) for name in order}, failFast=True)
        self.earlier("b")
        self.write(os.path.relpath(self.run_path("quality", "b.log"), self.root), "earlier log\n")
        before = self.state()["iter"]
        out = self.stop()
        state = self.state()
        self.assertEqual("block", out["decision"])
        self.assertEqual((before + 1, "implement"), (state["iter"], state["phase"]))
        self.assertNotEqual("paused", state["status"])
        self.assertEqual("fail", state["qualityResults"]["a"]["result"])
        self.assertEqual("old", state["qualityResults"]["b"]["key"])
        self.assertEqual("earlier log\n", self.log("b"))

    def test_fail_fast_a_failure_wins_over_a_later_gate_without_a_result(self):
        self.check_a_failure_beside_no_result("a", "b")

    def test_fail_fast_a_failure_wins_over_an_earlier_gate_without_a_result(self):
        self.check_a_failure_beside_no_result("b", "a")

    def test_a_protection_failure_with_fail_fast_ends_the_checks(self):
        self.protected(failFast=True)

        def hits(root, config, state, gate):
            if gate.get("forbid"):
                raise OSError("boom")
            return []

        with mock.patch.object(workflow, "forbid_hits", hits):
            out = self.stop()
        self.assertEqual("block", out["decision"])
        self.assertEqual(["guarded"], list(self.results_of_gates()))

    def test_the_time_runs_out(self):
        record = self.github_run(5, [job("a", None)])
        self.runs([], [record])
        self.start({"g": self.remote_gate(), "local": {"command": "exit 0"}}, timeoutSec=1000)
        began = self.clock.now
        timeouts = []
        original = workflow.run_quality_gate

        def spy(*args, **kwargs):
            timeouts.append(args[5])
            return original(*args, **kwargs)

        with mock.patch.object(workflow, "run_quality_gate", spy):
            self.stop()
        self.assertEqual([940], timeouts)
        self.assertLessEqual(self.clock.now, began + 1000)
        self.assertEqual(1, len(self.pushed()))
        self.assertEqual([5], self.cancelled())
        self.assertNotIn(self.BRANCH, self.refs())
        self.assertIn("quality.timeoutSec", self.results_of_gates()["g"]["reason"])

    def test_the_notes_of_the_cleanup_are_in_the_log(self):
        record = self.github_run(5, [job("a", None)])
        self.runs([], [record])
        self.fake.answer("POST *", {"code": 1, "stderr": "gh: Forbidden (HTTP 403)"})
        self.start({"g": self.remote_gate(timeoutSec=1)})
        self.stop()
        self.assertIn("was not cancelled", self.log("g"))

    def test_close_runs_after_an_exception(self):
        self.runs([])
        self.start({"g": self.remote_gate(), "local": {"command": "exit 0"}})
        with mock.patch.object(workflow, "run_quality_gate", side_effect=KeyError("boom")):
            with self.assertRaises(KeyError):
                self.stop()
        self.assertNotIn(self.BRANCH, self.refs())

    def long_log_of_two_failed_jobs(self, **gate):
        record = self.github_run(5, [job("a", "failure"), job("b", "failure")], conclusion="failure")
        self.runs([], [record])
        self.fake.answer("GET actions/jobs/0/logs", {"text": "long line\n" * 150 + "END OF A\n"})
        self.fake.answer("GET actions/jobs/1/logs", {"text": "boom in b\n"})
        self.start({"g": self.remote_gate("*", **gate)})
        config = self.read(os.path.join(self.base, "config.json"))
        self.write_json("config.json", dict(json.loads(config), maxOutputChars=600))
        return record

    def test_a_long_job_log_cannot_hide_another_failed_job(self):
        record = self.long_log_of_two_failed_jobs()
        reason = self.stop()["reason"]
        for text in (record["html_url"], "### Job a", "END OF A", "### Job b", "boom in b"):
            self.assertIn(text, reason)
        details = reason[reason.index("Quality gates failed"):reason.index("\n\nKeep working")]
        self.assertLessEqual(len(details), 600)
        self.assertLess(details.count("long line"), 60)
        full = self.read(self.run_path("last-failure.md"))
        self.assertEqual(150, full.count("long line"))
        self.assertEqual(150, self.log("g").count("long line"))

    def test_a_log_that_starts_at_log_from_keeps_its_start_when_it_is_cut(self):
        self.long_log_of_two_failed_jobs(github={"jobs": ["*"], "logFrom": "^FAILED"})
        self.fake.answer("GET actions/jobs/0/logs", {"text": "noise\nFAILED: test_a\n" + "trace\n" * 150 + "END OF A\n"})
        reason = self.stop()["reason"]
        for text in ("### Job a\nFAILED: test_a\ntrace", "...(truncated)", "### Job b", "boom in b"):
            self.assertIn(text, reason)
        for text in ("noise", "END OF A"):
            self.assertNotIn(text, reason)
        details = reason[reason.index("Quality gates failed"):reason.index("\n\nKeep working")]
        self.assertLessEqual(len(details), 600)
        self.assertIn("END OF A", self.log("g"))

    def test_a_warning_in_the_report_shows_every_failed_job(self):
        self.long_log_of_two_failed_jobs(level="warn")
        self.stop()
        report = self.read(self.run_path("quality.md"))
        warning = report[report.index("## Warning: g"):]
        for text in ("### Job a", "END OF A", "### Job b", "boom in b"):
            self.assertIn(text, warning)
        self.assertLess(warning.count("long line"), 60)

    def test_the_report_status_and_overview_name_where_each_gate_ran(self):
        record = self.github_passes()
        self.start({"remote": self.remote_gate(), "local": {"command": "exit 0"}})
        self.stop()
        url = record["html_url"]
        report = self.read(self.run_path("quality.md"))
        self.assertIn("| Gate | Result | Duration | Metric | Ran on |", report)
        self.assertRegex(report, r"\| remote \| pass \|.*\| GitHub, %s \|" % url)
        self.assertRegex(report, r"\| local \| pass \|.*\| local \|")
        status = workflow.cmd_status(self.root)
        self.assertRegex(status, r"quality: remote pass .*ran on GitHub, last GitHub run %s" % url)
        self.assertRegex(status, r"quality: local pass .*ran locally")
        overview = workflow.quality_overview(self.root, self.config())
        self.assertRegex(overview, r"remote: .*runs on GitHub, .*ran on GitHub, last GitHub run %s" % url)
        self.assertRegex(overview, r"local: .*runs locally, .*ran locally")
        # a later local run keeps the address of the last GitHub run
        workflow.update_state(self.root, lambda s: s.update(qualityMode="local"))
        self.rerun()
        self.assertIn("ran locally, last GitHub run %s" % url, workflow.cmd_status(self.root))
        overview = workflow.quality_overview(self.root, self.config())
        self.assertRegex(overview, r"remote: .*runs locally, .*ran locally, last GitHub run %s" % url)

    def test_a_fallback_is_noted_in_the_report_and_status(self):
        record = self.github_run(5, [job("a", "cancelled")], conclusion="cancelled")
        self.runs([], [record])
        self.start_fallback({"g": self.remote_gate(command="exit 0")})
        self.stop()
        report = self.read(self.run_path("quality.md"))
        self.assertIn("| local; GitHub gave no result: ", report)
        status = workflow.cmd_status(self.root)
        self.assertIn("ran locally, last GitHub run %s, GitHub gave no result: " % record["html_url"], status)
        self.assertIn("cancelled", status)

    def test_a_fallback_that_ran_nothing_keeps_its_note_in_the_report(self):
        record = {"name": "g", "result": "broken", "githubReason": "no run found"}
        config = {"quality": {"gates": {"g": self.remote_gate()}}}
        report = workflow.quality_report(config, {"phase": "implement"}, [record], {})
        self.assertIn("| -; GitHub gave no result: no run found |", report)

    def test_without_github_blocks_the_texts_are_as_before(self):
        self.start({"g": {"command": "exit 0"}})
        self.stop()
        report = self.read(self.run_path("quality.md"))
        self.assertIn("| Gate | Result | Duration | Metric |\n|------|--------|----------|--------|\n", report)
        self.assertIn("quality: g pass (phase implement)\n", workflow.cmd_status(self.root) + "\n")
        self.assertIn("steps each, last result: pass\n",
                      workflow.quality_overview(self.root, self.config()) + "\n")
        self.assertIn("- `g` (block): `exit 0`", workflow.quality_gates_text(self.config(), dict(self.state(), phase="implement")))

    def test_the_agent_text_marks_the_gates_that_run_on_github(self):
        self.start({"remote": self.remote_gate(), "local": {"command": "exit 0"}})
        text = workflow.quality_gates_text(self.config(), self.state())
        self.assertIn("- `remote` (block, runs on GitHub): `exit 1`", text)
        self.assertIn("- `local` (block): `exit 0`", text)
        state = dict(self.state(), qualityMode="local")
        self.assertNotIn("GitHub", workflow.quality_gates_text(self.config(), state))

    def test_without_a_github_gate_gh_is_never_called(self):
        self.start({"g": {"command": "exit 0"}})
        with mock.patch.object(workflow, "GithubSession") as session:
            self.stop()
        session.assert_not_called()
        self.assertEqual(([], []), (self.fake.calls(), self.reads()))


class ManualRunTest(SessionProject, GateProject):
    """`quality run`, with --local and --github."""

    GATES = {"remote": {"command": "echo here > remote-ran", "runOn": "github", "github": {"jobs": ["a"]}},
             "local": {"command": "echo here > local-ran"}}

    def setUp(self):
        super().setUp()
        self.write_json("config.local.json", CONSENT)
        self.reads = self.record_pushes()
        quiet = mock.patch.object(sys, "stdout", io.StringIO())  # the announcement of a push
        quiet.start()
        self.addCleanup(quiet.stop)

    def start(self, gates=None, mode="mixed", **github):
        self.configure(gates or self.GATES,
                       {"mode": mode, "github": dict({"workflow": "ci.yml", "pollSec": 100}, **github)})

    def quality(self, args):
        return workflow.cmd_quality(self.root, "run " + args)

    def passes(self):
        record = self.github_run(5, [job("a")], conclusion="success")
        self.runs([], [record])
        return record

    def log(self, name):
        return self.read(self.run_path("quality-manual", name + ".log"))

    def pushed(self):
        return [local for local, _ in self.reads() if local != "0" * 40]

    def assert_nothing_left_this_machine(self):
        self.assertEqual(([], []), (self.fake.calls(), self.reads()))

    def test_the_typed_line_runs_no_gate(self):
        self.start()
        out = workflow.cmd_quality(self.root, "--typed run --github")
        self.assertIn("Bash tool", out)
        self.assertNotIn("\n", out)
        self.assertEqual((False, False), (self.exists("remote-ran"), self.exists("local-ran")))
        self.assert_nothing_left_this_machine()

    def test_the_typed_line_without_arguments_shows_the_overview(self):
        self.start()
        self.assertEqual(workflow.cmd_quality(self.root, ""), workflow.cmd_quality(self.root, "--typed "))

    def test_without_a_flag_each_gate_follows_the_mode_and_the_state_is_not_written(self):
        self.configure({"seed": {"command": "exit 0"}})
        self.start_implement()
        self.start()
        record = self.passes()
        with open(os.path.join(self.base, "state.json"), "rb") as f:
            before = f.read()
        out = self.quality("")
        with open(os.path.join(self.base, "state.json"), "rb") as f:
            self.assertEqual(before, f.read())
        self.assertIn("remote: pass, ", out)
        self.assertIn("ran on GitHub, last GitHub run %s" % record["html_url"], out)
        self.assertIn("ran locally", out)
        self.assertEqual((False, True), (self.exists("remote-ran"), self.exists("local-ran")))
        self.assertEqual(1, len(self.pushed()))
        self.assertNotIn(self.BRANCH, self.refs())
        self.assertIn(record["html_url"], self.log("remote"))
        self.assertIn("spec.md", self.log("remote"))  # left out of the snapshot, as the state says
        self.assertFalse(os.path.exists(self.run_path("quality", "remote.log")))

    def test_local_makes_no_gh_call_and_no_push(self):
        self.start(mode="github")
        out = self.quality("--local")
        self.assertIn("remote: pass", out)
        self.assertEqual((True, True), (self.exists("remote-ran"), self.exists("local-ran")))
        self.assert_nothing_left_this_machine()

    def test_github_works_in_mode_local(self):
        self.start(mode="local")
        self.passes()
        out = self.quality("--github")
        self.assertIn("ran on GitHub", out)
        self.assertEqual((False, True), (self.exists("remote-ran"), self.exists("local-ran")))
        self.assertEqual(1, len(self.pushed()))

    def test_github_refuses_a_named_gate_without_a_block(self):
        self.start()
        out = self.quality("--github remote local")
        self.assertIn("Nothing ran: gate local has no github block", out)
        self.assertFalse(self.exists("local-ran"))
        self.assert_nothing_left_this_machine()

    def test_a_github_block_that_is_not_an_object_breaks_the_gates(self):
        os.remove(os.path.join(self.base, "config.local.json"))  # its object would replace the value
        for block in ("origin", None):
            self.configure(self.GATES, {"github": block})
            out = self.quality("")
            for name in self.GATES:
                self.assertIn("%s: broken (invalid definition: quality.github must be an object" % name, out, block)
        self.assert_nothing_left_this_machine()

    def test_bad_flags_print_the_usage(self):
        self.start()
        for args in ("--local --github", "--remote", "-x local"):
            self.assertIn("Usage:", self.quality(args), args)
        self.assertFalse(self.exists("local-ran"))
        self.assert_nothing_left_this_machine()

    def test_the_push_is_announced_and_flushed_before_it(self):
        self.start()
        self.passes()
        seen, reads = [], self.reads

        class Out:
            text = ""

            def write(self, text):
                self.text += text

            def flush(self):
                seen.append((self.text, reads()))

        with mock.patch.object(sys, "stdout", Out()):
            self.quality("remote")
        text, pushes = seen[0]
        self.assertIn("Pushing a snapshot to the branch specloop-ci/main on the remote origin", text)
        self.assertEqual([], pushes)

    def test_without_consent_nothing_runs(self):
        os.remove(os.path.join(self.base, "config.local.json"))
        for mode, args, source in (("mixed", "", "config.json"), ("local", "--github", "--github")):
            self.start(mode=mode)
            out = self.quality(args)
            self.assertIn("Nothing ran:", out)
            self.assertIn("from %s) needs quality.github.allowPush" % source, out)
        self.assertFalse(self.exists("local-ran"))
        self.assert_nothing_left_this_machine()

    def test_a_failed_job_is_shown(self):
        record = self.github_run(5, [job("a", "failure")], conclusion="failure")
        self.runs([], [record])
        self.fake.answer("GET actions/jobs/0/logs", {"text": "FAILED: boom\n"})
        self.start()
        out = self.quality("remote")
        for text in ("remote: fail", "failed on GitHub", "### Job a", "FAILED: boom"):
            self.assertIn(text, out)
        self.assertIn("FAILED: boom", self.log("remote"))

    def test_no_result_is_broken_or_runs_here(self):
        self.start()
        with mock.patch.object(workflow, "GH", [sys.executable, "-c", "import sys; sys.exit(1)"]):
            self.fake.answer("*", {"code": 1, "stderr": "gh: HTTP 502"})
            out = self.quality("remote")
            self.assertIn("remote: broken", out)
            self.assertIn("no result from GitHub", out)
            self.assertFalse(self.exists("remote-ran"))
            self.start(onUnavailable="local")
            out = self.quality("remote")
        self.assertIn("remote: pass", out)
        self.assertIn("ran locally, GitHub gave no result", out)
        self.assertTrue(self.exists("remote-ran"))
        self.assertTrue(self.log("remote").startswith("[specloop] GitHub gave no result"))

    def test_output_that_the_console_cannot_encode_is_still_printed(self):
        self.write("tick.py", "import sys\nsys.stdout.buffer.write(b'tick \\xe2\\x9c\\x93')\nsys.exit(1)\n")
        self.configure({"tick": {"command": '"%s" tick.py' % sys.executable.replace("\\", "/")}})
        env = dict(os.environ, CLAUDE_PROJECT_DIR=self.root, PYTHONIOENCODING="ascii")
        proc = subprocess.run([sys.executable, workflow.__file__, "quality", "run"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn(b"tick ?", proc.stdout)

    def test_a_refused_prefix_is_broken_and_the_other_gates_run(self):
        self.start(branchPrefix="m", onUnavailable="local")
        self.run_git("branch", "-m", "ain")
        out = self.quality("")
        self.assertIn("remote: broken", out)
        self.assertIn("local: pass", out)
        self.assertFalse(self.exists("remote-ran"))
        self.assertEqual([], self.reads())


if __name__ == "__main__":
    unittest.main()
