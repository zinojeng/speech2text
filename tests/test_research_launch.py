"""Offline checks for scripts/research_launch.py.

No Claude session is ever started: every subprocess call goes to a fake
runner that records argv.

    python3 -m pytest tests/test_research_launch.py
"""

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import research_launch as rl  # noqa: E402

QUESTION = "Does word-level timestamp accuracy degrade on long audio?"
RUN_ID = "rw-20261212-abc123"


class FakeProc(object):
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeClaude(object):
    """Stands in for subprocess.run; records every call."""

    def __init__(self, live=None, fail_role=None):
        self.calls = []
        self.envs = []
        self.live = live or []
        self.fail_role = fail_role

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.envs.append(kwargs.get("env"))
        if argv[1:3] == ["agents", "--json"]:
            return FakeProc(stdout=json.dumps(self.live))
        if argv[1:2] == ["agents"]:
            return FakeProc(stdout="--cwd --json --all")
        if "--version" in argv:
            return FakeProc(stdout="2.1.341 (Claude Code)")
        if "--help" in argv:
            return FakeProc(stdout="--bg --name --agent --model --fallback-model "
                                   "--permission-mode --add-dir --settings "
                                   "--disallowedTools")
        if "--bg" in argv:
            name = argv[argv.index("--name") + 1]
            if self.fail_role and name.endswith(self.fail_role):
                return FakeProc(returncode=1, stderr="boom")
            return FakeProc(stdout="started %s" % name)
        return FakeProc(returncode=1, stderr="unexpected call")

    @property
    def launches(self):
        return [c for c in self.calls if "--bg" in c]


def make_project(tmp):
    project = Path(tmp)
    agents = project / ".claude" / "agents"
    agents.mkdir(parents=True)
    for spec in rl.ROLES.values():
        (agents / ("%s.md" % spec["agent"])).write_text("---\nname: x\n---\n")
    return project


def run_main(argv, runner, env=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rl.main(argv, runner=runner, env=env if env is not None else {})
    return code, out.getvalue(), err.getvalue()


class PlanChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = make_project(self.tmp.name)
        # Any path works for planning; launch() needs it to exist.
        self.bin = sys.executable

    def plan(self, **kw):
        return rl.build_plan(QUESTION, self.project, run_id=RUN_ID,
                             claude_bin=self.bin, **kw)

    def test_run_ids_are_unique_and_well_formed(self):
        ids = {rl.new_run_id() for _ in range(50)}
        self.assertEqual(len(ids), 50)
        for run_id in ids:
            self.assertRegex(run_id, rl.RUN_ID_RE)

    def test_peer_names_are_run_scoped_and_distinct(self):
        plan = self.plan()
        names = [s["name"] for s in plan["sessions"]]
        self.assertEqual(len(set(names)), len(names))
        for name in names:
            self.assertTrue(name.startswith(RUN_ID + "-"))
        other = rl.build_plan(QUESTION, self.project, run_id="rw-20261212-ffffff")
        self.assertFalse(set(names) & {s["name"] for s in other["sessions"]})

    def test_argv_shape(self):
        for session in self.plan()["sessions"]:
            argv = session["argv"]
            self.assertEqual(argv[:2], [self.bin, "--bg"])
            self.assertEqual(argv[argv.index("--name") + 1], session["name"])
            self.assertEqual(argv[argv.index("--agent") + 1], session["agent"])
            self.assertEqual(argv[argv.index("--model") + 1], rl.PREFERRED_MODEL)
            self.assertEqual(argv[argv.index("--fallback-model") + 1], rl.ALTERNATE_MODEL)
            # The prompt is last and fenced off from variadic options.
            self.assertEqual(argv[-2], "--")
            self.assertIn(session["name"], argv[-1])
            self.assertIn(session["prompt_file"], argv[-1])

    def test_no_permission_bypass_and_no_session_spawning(self):
        self.assertNotIn("bypassPermissions", rl.PERMISSION_MODES)
        with self.assertRaises(rl.LaunchError):
            self.plan(permission_mode="bypassPermissions")
        for session in self.plan()["sessions"]:
            argv = session["argv"]
            self.assertNotIn("--dangerously-skip-permissions", argv)
            denied = argv[argv.index("--disallowedTools") + 1].split(",")
            for tool in ("Bash(claude *)", "CronCreate", "ScheduleWakeup"):
                self.assertIn(tool, denied)

    def test_preferred_and_alternate_models(self):
        self.assertEqual(rl.PREFERRED_MODEL, "claude-fable-5-2")
        self.assertEqual(rl.ALTERNATE_MODEL, "claude-opus-5-5")
        plan = self.plan(role_models={"critic": rl.ALTERNATE_MODEL})
        by_role = {s["role"]: s for s in plan["sessions"]}
        self.assertEqual(by_role["critic"]["model_requested"], rl.ALTERNATE_MODEL)
        # No fallback to the model the session already runs on.
        self.assertNotIn("--fallback-model", by_role["critic"]["argv"])
        self.assertEqual(by_role["scout"]["model_requested"], rl.PREFERRED_MODEL)

    def test_role_validation(self):
        for bad in ("", "scout,nope", "scout,scout,critic"):
            with self.assertRaises(rl.LaunchError):
                rl.parse_roles(bad)
        self.assertEqual(rl.parse_roles("evidence, critic"), ["evidence", "critic"])
        # The user chooses the roles: no role is mandatory.
        self.assertEqual(rl.parse_roles("scout,evidence"), ["scout", "evidence"])
        self.assertEqual(rl.parse_roles("evidence"), ["evidence"])
        with self.assertRaises(rl.LaunchError):
            rl.parse_role_models(["critic"], ["critic", "scout"])

    def test_empty_question_and_bad_run_id_rejected(self):
        with self.assertRaises(rl.LaunchError):
            rl.build_plan("   ", self.project)
        with self.assertRaises(rl.LaunchError):
            rl.build_plan(QUESTION, self.project, run_id="../../etc")

    def test_prompt_scopes_messaging_to_the_run(self):
        plan = self.plan()
        for role in plan["roster"]:
            text = rl.render_prompt(plan, role)
            self.assertIn(QUESTION, text)
            self.assertIn("ListAgents", text)
            self.assertIn("SendMessage", text)
            self.assertIn("notify_when_idle", text)
            self.assertIn("Never message any other session", text)
            for field in ("source:", "locator:", "quote:", "retrieved:", "read:"):
                self.assertIn(field, text)
            for other, name in plan["roster"].items():
                if other != role:
                    self.assertIn(name, text)
            # Every peer name the prompt mentions belongs to this run.
            for name in re.findall(r"rw-\d{8}-[0-9a-f]{6}-\w+", text):
                self.assertIn(name, plan["roster"].values())

    def test_sessions_skip_worktree_isolation_for_this_invocation_only(self):
        for session in self.plan()["sessions"]:
            argv = session["argv"]
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertEqual(settings, {"worktree": {"bgIsolation": "none"}})
            self.assertEqual(argv[argv.index("--add-dir") + 1],
                             str(self.project.resolve() / rl.RUN_ROOT_NAME / RUN_ID))

    def test_no_fixed_round_ceiling(self):
        text = rl.render_prompt(self.plan(), "evidence")
        self.assertNotIn("two substantive rounds", text)
        self.assertIn("stop when a", text)

    def test_synthesis_is_labelled_provisional_or_final(self):
        text = rl.render_prompt(self.plan(), "synthesizer")
        self.assertIn("Status: PROVISIONAL", text)
        self.assertIn("Status: FINAL", text)
        self.assertIn("FINAL requires the critic", text)
        no_critic = self.plan(roles=["evidence", "synthesizer"])
        self.assertIn("no independent critique",
                      rl.render_prompt(no_critic, "synthesizer"))

    def test_synthesis_state_reads_the_first_line(self):
        path = Path(self.tmp.name) / "HANDOFF.md"
        self.assertEqual(rl.synthesis_state(path), "missing")
        for body, want in (("Status: PROVISIONAL\nmissing: critic\n", "PROVISIONAL"),
                           ("Status: FINAL\n", "FINAL"),
                           ("# Answer\nStatus: FINAL\n", "unlabelled"),
                           ("", "unlabelled")):
            path.write_text(body)
            self.assertEqual(rl.synthesis_state(path), want)

    def test_role_specific_instructions(self):
        plan = self.plan()
        self.assertIn(plan["codex_handoff"], rl.render_prompt(plan, "synthesizer"))
        self.assertNotIn("HANDOFF.md", rl.render_prompt(plan, "scout"))
        self.assertIn("You do not write or edit the synthesis",
                      rl.render_prompt(plan, "critic"))

    def test_subset_of_roles_only_names_selected_peers(self):
        plan = self.plan(roles=["evidence", "critic"])
        text = rl.render_prompt(plan, "evidence")
        self.assertNotIn(rl.peer_name(RUN_ID, "scout"), text)
        self.assertNotIn(rl.peer_name(RUN_ID, "synthesizer"), text)


class LaunchChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = make_project(self.tmp.name)
        self.base = ["--project", str(self.project), "--claude-bin", sys.executable]
        self.run_dir = self.project / rl.RUN_ROOT_NAME / RUN_ID

    def args(self, command, *extra):
        return self.base + [command, QUESTION, "--run-id", RUN_ID] + list(extra)

    def test_plan_writes_nothing_and_calls_nothing(self):
        fake = FakeClaude()
        code, out, _ = run_main(self.args("plan"), fake)
        self.assertEqual(code, 0)
        self.assertEqual(fake.calls, [])
        self.assertFalse((self.project / rl.RUN_ROOT_NAME).exists())
        self.assertIn("claude agents --cwd", out)

    def test_plan_json_is_a_manifest(self):
        code, out, _ = run_main(self.args("plan", "--json"), FakeClaude())
        self.assertEqual(code, 0)
        plan = json.loads(out)
        self.assertEqual(plan["run_id"], RUN_ID)
        self.assertEqual(len(plan["sessions"]), 4)

    def test_old_execute_flag_is_still_accepted(self):
        fake = FakeClaude()
        code, _, _ = run_main(self.args("launch", "--execute"), fake)
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.launches), 4)

    def test_launch_writes_no_git_or_settings_files(self):
        run_main(self.args("launch"), FakeClaude())
        written = sorted(str(p.relative_to(self.project))
                         for p in self.project.rglob("*") if p.is_file())
        outside = [p for p in written
                   if not p.startswith(rl.RUN_ROOT_NAME + "/")
                   and not p.startswith(".claude/agents/")]
        self.assertEqual(outside, [])

    def test_launch_starts_each_role_once(self):
        fake = FakeClaude()
        code, _, _ = run_main(self.args("launch"), fake)
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.launches), 4)
        names = [c[c.index("--name") + 1] for c in fake.launches]
        self.assertEqual(len(set(names)), 4)
        manifest = json.loads((self.run_dir / "manifest.json").read_text())
        self.assertEqual({s["launch"]["status"] for s in manifest["sessions"]},
                         {"started_unverified"})
        for session in manifest["sessions"]:
            self.assertTrue(Path(session["prompt_file"]).is_file())
        self.assertEqual((self.run_dir.parent / ".gitignore").read_text(), "*\n")
        # Children are marked so a launcher run inside one refuses.
        launch_envs = [e for c, e in zip(fake.calls, fake.envs) if "--bg" in c]
        self.assertTrue(all(e[rl.RECURSION_ENV] == RUN_ID for e in launch_envs))

    def test_refuses_to_launch_from_inside_a_run(self):
        fake = FakeClaude()
        code, _, err = run_main(self.args("launch"), fake,
                                env={rl.RECURSION_ENV: "rw-20261212-000000"})
        self.assertEqual(code, 2)
        self.assertEqual(fake.calls, [])
        self.assertIn("refusing", err)

    def test_refuses_duplicate_session_names(self):
        fake = FakeClaude(live=[{"name": rl.peer_name(RUN_ID, "critic")}])
        code, _, err = run_main(self.args("launch"), fake)
        self.assertEqual(code, 2)
        self.assertEqual(fake.launches, [])
        self.assertFalse(self.run_dir.exists())
        self.assertIn("already in use", err)

    def test_refuses_existing_run_directory(self):
        self.run_dir.mkdir(parents=True)
        fake = FakeClaude()
        code, _, _ = run_main(self.args("launch"), fake)
        self.assertEqual(code, 2)
        self.assertEqual(fake.launches, [])

    def test_refuses_when_agent_definition_missing(self):
        (self.project / ".claude" / "agents" / "research-critic.md").unlink()
        fake = FakeClaude()
        code, _, err = run_main(self.args("launch"), fake)
        self.assertEqual(code, 2)
        self.assertEqual(fake.launches, [])
        self.assertIn("research-critic.md", err)

    def test_failure_stops_without_retry(self):
        fake = FakeClaude(fail_role="evidence")
        code, _, _ = run_main(self.args("launch"), fake)
        self.assertEqual(code, 1)
        self.assertEqual(len(fake.launches), 2)  # scout, then evidence fails
        manifest = json.loads((self.run_dir / "manifest.json").read_text())
        statuses = {s["role"]: s["launch"]["status"] for s in manifest["sessions"]}
        self.assertEqual(statuses, {
            "scout": "started_unverified", "evidence": "failed",
            "critic": "skipped_after_failure", "synthesizer": "skipped_after_failure",
        })

    def test_status_is_a_single_snapshot(self):
        run_main(self.args("launch"), FakeClaude())
        (self.run_dir / "handoff" / "scout.md").write_text("x")
        fake = FakeClaude(live=[{"name": rl.peer_name(RUN_ID, "scout"),
                                 "state": "idle", "id": "abcd1234"}])
        code, out, _ = run_main(self.base + ["status", RUN_ID], fake)
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(json.loads(out)["synthesis"], "missing")
        rows = {r["role"]: r for r in json.loads(out)["sessions"]}
        self.assertTrue(rows["scout"]["registered"])
        self.assertTrue(rows["scout"]["handoff_written"])
        self.assertFalse(rows["critic"]["registered"])

    def test_status_rejects_path_like_run_id(self):
        code, _, _ = run_main(self.base + ["status", "../x"], FakeClaude())
        self.assertEqual(code, 2)

    def test_doctor_reports_flags(self):
        code, out, _ = run_main(self.base + ["doctor"], FakeClaude())
        self.assertEqual(code, 0)
        self.assertIn("2.1.341", out)
        self.assertNotIn("FAIL", out)


class RepositoryChecks(unittest.TestCase):
    """The shipped agent files match what the launcher asks for."""

    def test_agent_definitions_exist_with_matching_names(self):
        agents = ROOT / ".claude" / "agents"
        wanted = [spec["agent"] for spec in rl.ROLES.values()]
        wanted.append("research-source-verifier")
        for name in wanted:
            text = (agents / ("%s.md" % name)).read_text()
            self.assertTrue(text.startswith("---\n"), name)
            front = text.split("---\n")[1]
            self.assertIn("name: %s\n" % name, front)
            self.assertIn("description: ", front)

    def test_session_agents_do_not_pin_a_model(self):
        # The launcher's --model decides; a pinned model would hide that.
        agents = ROOT / ".claude" / "agents"
        for spec in rl.ROLES.values():
            front = (agents / ("%s.md" % spec["agent"])).read_text().split("---\n")[1]
            self.assertNotIn("model:", front)

    def test_doc_references_official_pages(self):
        doc = (ROOT / "docs" / "research-workflow.md").read_text()
        for needle in ("code.claude.com/docs/en/agent-teams",
                       "code.claude.com/docs/en/sub-agents",
                       "code.claude.com/docs/en/cross-session-messaging",
                       'claude agents --cwd "$PWD"'):
            self.assertIn(needle, doc)


if __name__ == "__main__":
    unittest.main()
