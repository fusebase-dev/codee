import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codee_agent_claude_code.provider import ClaudeCodeAgent
from codee_agent_codex.provider import CodexAgent
from codee_agent_github_copilot.provider import GitHubCopilotAgent
from codee_main_context.context import (
    CodingAgent, Settings, TasksProvider, save_settings)
from codee_tasks_azure_devops.provider import AzureDevOpsTasksProvider
from codee_tasks_jira.provider import JiraTasksProvider

from codee_tasks_abstract.provider import Task

from codee import executor, tasks_providers
from codee.lib import runs_db
from codee.lib.trigger_issue_skills import IssueTriggeredSkill


class DebugEnvironmentLoggingTest(unittest.TestCase):
    def test_enabled_debug_flags_are_logged_at_startup(self) -> None:
        with patch.dict(os.environ, {
            "COPILOT_DEBUG": "TRUE",
            "CODEE_DEBUG": "1",
        }, clear=True), patch.object(executor.log, "info") as info:
            executor._log_debug_environment()

        info.assert_any_call(
            "COPILOT_DEBUG=true (Copilot CLI debug logs enabled)")
        info.assert_any_call("CODEE_DEBUG=1 (Codee debug logging enabled)")

    def test_disabled_debug_flags_are_not_logged(self) -> None:
        with patch.dict(os.environ, {
            "COPILOT_DEBUG": "false",
            "CODEE_DEBUG": "true",
        }, clear=True), patch.object(executor.log, "info") as info:
            executor._log_debug_environment()

        info.assert_not_called()


class RefreshConfigTest(unittest.TestCase):
    """The executor re-reads settings.json each poll, so edits need no restart."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.data_dir = Path(self._temporary.name)
        # The Azure DevOps provider resolves its token store from the ambient
        # data dir at construction, so point that at the temp dir too.
        environment = patch.dict(os.environ,
                                 {"CODEE_DATA_DIR": str(self.data_dir)})
        environment.start()
        self.addCleanup(environment.stop)

        original_data_dir = executor.context.data_dir
        original_settings = executor.context.settings
        original_provider = executor.tasks_provider
        original_agent = executor.coding_agent

        def restore() -> None:
            executor.context.data_dir = original_data_dir
            executor.context.settings = original_settings
            executor.tasks_provider = original_provider
            executor.coding_agent = original_agent

        self.addCleanup(restore)

        executor.context.data_dir = self.data_dir
        executor.context.settings = Settings()
        executor.tasks_provider = executor.build_tasks_provider(Settings())

    def _save(self, **overrides) -> Settings:
        settings = Settings(**overrides)
        save_settings(self.data_dir, settings)
        return settings

    def test_switching_provider_rebuilds_it(self) -> None:
        self._save(
            tasks_provider=TasksProvider.AZURE_DEVOPS,
            credentials={TasksProvider.AZURE_DEVOPS.value: {
                "organization_url": "https://dev.azure.com/acme",
                "tenant_id": "tenant-1",
                "client_id": "client-1",
                "client_secret": "secret-1",
            }},
        )

        executor._refresh_config()

        self.assertIsInstance(executor.tasks_provider,
                              AzureDevOpsTasksProvider)
        self.assertEqual(executor.context.settings.tasks_provider,
                         TasksProvider.AZURE_DEVOPS)

    def test_new_credentials_reach_the_provider(self) -> None:
        self._save(credentials={TasksProvider.JIRA.value: {
            "base_url": "https://acme.atlassian.net",
            "account_email": "bot@acme.test",
            "api_token": "rotated-token",
            "project": "NIM",
        }})

        executor._refresh_config()

        provider = executor.tasks_provider
        self.assertIsInstance(provider, JiraTasksProvider)
        self.assertTrue(provider.is_configured())
        self.assertIn("NIM", provider.describe())

    def test_a_new_task_filter_reaches_the_provider(self) -> None:
        # The filter is captured at construction like the credentials are, so
        # without a rebuild the poll keeps running the query it started with.
        self._save(credentials={TasksProvider.JIRA.value: {
            "base_url": "https://acme.atlassian.net",
            "account_email": "bot@acme.test",
            "api_token": "token",
            "project": "NIM",
        }}, task_filters={TasksProvider.JIRA.value: 'labels = "codee"'})

        executor._refresh_config()

        self.assertIn('AND (labels = "codee") ',
                      executor.tasks_provider._build_jql(
                          executor.tasks_provider._work_items[0], ["Ready"]))

    def test_unchanged_settings_keep_the_live_provider(self) -> None:
        self._save()
        executor._refresh_config()
        provider = executor.tasks_provider

        executor._refresh_config()

        self.assertIs(executor.tasks_provider, provider)

    def test_broken_provider_settings_keep_polling_with_the_old_one(self) -> None:
        self._save(credentials={TasksProvider.JIRA.value: {
            "base_url": "https://acme.atlassian.net",
            "account_email": "bot@acme.test",
            "api_token": "token",
            "project": "NIM",
        }})
        executor._refresh_config()
        provider = executor.tasks_provider

        self._save(
            tasks_provider=TasksProvider.AZURE_DEVOPS,
            credentials={TasksProvider.AZURE_DEVOPS.value: {
                "organization_url": "https://dev.azure.com/acme"}},
        )
        with patch.dict(tasks_providers.TASKS_PROVIDERS,
                        {TasksProvider.AZURE_DEVOPS: _Exploding}):
            executor._refresh_config()

        self.assertIs(executor.tasks_provider, provider)

    def test_switching_coding_agent_rebuilds_it(self) -> None:
        self._save(coding_agent=CodingAgent.CLAUDE_CODE)
        executor._refresh_config()

        self._save(coding_agent=CodingAgent.GITHUB_COPILOT)
        executor._refresh_config()

        self.assertIsInstance(executor.coding_agent, GitHubCopilotAgent)
        self.assertEqual(executor.context.settings.coding_agent,
                         CodingAgent.GITHUB_COPILOT)

    def test_changing_copilot_prompt_prefix_rebuilds_the_default_agent(self) -> None:
        self._save(coding_agent=CodingAgent.GITHUB_COPILOT)
        executor._refresh_config()
        original = executor.coding_agent

        self._save(
            coding_agent=CodingAgent.GITHUB_COPILOT,
            github_copilot_prompt_prefix="Follow repository policy.",
        )
        executor._refresh_config()

        self.assertIsNot(executor.coding_agent, original)
        completed = Mock(
            returncode=0,
            stdout=(
                '{"type":"assistant.message","data":{"content":"ok"}}\n'
                '{"type":"result","exitCode":0}\n'
            ),
            stderr="",
        )
        issue_prompt = (
            "Read .claude/skills/story-qa/SKILL.md and follow its "
            "instructions exactly. STORY_ID = 92146"
        )
        with patch("codee_agent_github_copilot.provider.subprocess.run",
                   return_value=completed) as run:
            executor._agent_for_skill("").run(issue_prompt, "session-1")

        command = run.call_args.args[0]
        self.assertEqual(
            command[command.index("-p") + 1],
            f"Follow repository policy.\n\n{issue_prompt}",
        )

    def test_broken_coding_agent_settings_keep_polling_with_the_old_one(self) -> None:
        self._save(coding_agent=CodingAgent.CLAUDE_CODE)
        executor._refresh_config()
        agent = executor.coding_agent

        # An agent that can't be built must not take down the poll loop.
        self._save(coding_agent=CodingAgent.GITHUB_COPILOT)
        with patch.dict(executor._CODING_AGENTS,
                        {CodingAgent.GITHUB_COPILOT: _Exploding}):
            executor._refresh_config()

        self.assertIs(executor.coding_agent, agent)


class AgentForSkillTest(unittest.TestCase):
    """``x-codee-agent`` picks the agent; everything else gets the default one."""

    def setUp(self) -> None:
        original_settings = executor.context.settings
        original_agent = executor.coding_agent
        self.addCleanup(
            lambda: setattr(executor.context, "settings", original_settings))
        self.addCleanup(lambda: setattr(executor, "coding_agent",
                                        original_agent))
        executor.context.settings = Settings(
            coding_agent=CodingAgent.CLAUDE_CODE)
        executor.coding_agent = executor._build_coding_agent(
            executor.context.settings)

    def test_a_skill_that_names_no_agent_runs_on_the_default_one(self) -> None:
        self.assertIs(executor._agent_for_skill(""), executor.coding_agent)

    def test_a_skill_that_names_the_default_agent_reuses_it(self) -> None:
        self.assertIs(executor._agent_for_skill("claude_code"),
                      executor.coding_agent)

    def test_a_skill_that_names_another_agent_gets_that_one(self) -> None:
        self.assertIsInstance(executor._agent_for_skill("codex"), CodexAgent)

    def test_an_agent_codee_cannot_run_falls_back_to_the_default(self) -> None:
        # A typo in frontmatter must not fail the poll forever; the work still
        # gets done by the configured agent.
        self.assertIs(executor._agent_for_skill("cursor"),
                      executor.coding_agent)


class SkillPromptTest(unittest.TestCase):
    """The invocation a skill gets is phrased by the agent that will run it."""

    SKILL = Path("/repo/.claude/skills/story-code-reviewer/SKILL.md")

    def test_claude_code_gets_the_slash_command(self) -> None:
        agent = ClaudeCodeAgent(Settings(), Path("/repo"))

        self.assertEqual(
            agent.skill_prompt("story-code-reviewer", self.SKILL, "90939",
                               "STORY_ID"),
            "/story-code-reviewer 90939",
        )

    def test_copilot_gets_told_to_read_the_skill_file(self) -> None:
        # `copilot` resolves no slash command and the skill hides itself with
        # disable-model-invocation, so the path has to be spelled out.
        agent = GitHubCopilotAgent(Settings(), Path("/repo"))

        self.assertEqual(
            agent.skill_prompt("story-code-reviewer", self.SKILL, "90939",
                               "STORY_ID"),
            "Read .claude/skills/story-code-reviewer/SKILL.md and follow its "
            "instructions exactly. STORY_ID = 90939",
        )

    def test_codex_gets_told_to_read_the_skill_file(self) -> None:
        agent = CodexAgent(Settings(), Path("/repo"))
        read = ("Read .claude/skills/story-code-reviewer/SKILL.md and follow "
                "its instructions exactly.")

        for arguments, wanted in (
                ((), read),
                (("90939", "STORY_ID"), f"{read} STORY_ID = 90939"),
                (("90939",), f"{read} ARGUMENT = 90939")):
            self.assertEqual(
                agent.skill_prompt("story-code-reviewer", self.SKILL,
                                   *arguments), wanted)


class RunAgentSelectionTest(unittest.TestCase):
    """The agent a run lands on is the one the triggering skill asked for."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        original_data_dir = executor.context.data_dir
        self.addCleanup(
            lambda: setattr(executor.context, "data_dir", original_data_dir))
        executor.context.data_dir = Path(self._temporary.name)

    def test_the_skills_agent_and_model_reach_the_agent(self) -> None:
        agent = Mock()
        agent.run.return_value = "done"
        agent.describe.return_value = "CodexAgent"

        with patch.object(executor, "_agent_for_skill",
                          return_value=agent) as chosen:
            reply = executor._run_agent("/nightly", "sid-1", "gpt-6-astra",
                                        "codex", effort="xhigh",
                                        context_tier="long_context")

        self.assertEqual(reply, "done")
        chosen.assert_called_once_with("codex")
        self.assertEqual(agent.run.call_args.args[:3],
                         ("/nightly", "sid-1", "gpt-6-astra"))
        self.assertEqual(agent.run.call_args.args[4:], ("xhigh", "long_context"))
        # Only the agents that take a note have this parameter.
        self.assertEqual(agent.run.call_args.kwargs, {})

    def test_a_note_reaches_the_agent(self) -> None:
        agent = Mock()

        with patch.object(executor, "_agent_for_skill", return_value=agent):
            executor._run_agent("/nightly", "sid-2", system_note="From Ann")

        self.assertEqual(agent.run.call_args.kwargs,
                         {"system_note": "From Ann"})

    def test_an_issue_skills_effort_reaches_its_worker(self) -> None:
        with patch.object(executor, "_max_parallel_agents", return_value=1), \
                patch.object(executor, "is_paused", return_value=False), \
                patch.object(executor.threading, "Thread") as thread:
            launched = executor._submit_task(
                "NIM-9", "/skill NIM-9", "sid-9", "skill", "claude-opus-5",
                "", "/skill NIM-9", "max", "long_context")
        executor._inflight.discard("NIM-9")

        self.assertTrue(launched)
        self.assertEqual(thread.call_args.kwargs["args"][-2:],
                         ("max", "long_context"))


class ResumeInterruptedJobsTest(unittest.TestCase):
    """Runs a restart stopped continue under their sessions, for every agent."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        original_data_dir = executor.context.data_dir
        self.addCleanup(
            lambda: setattr(executor.context, "data_dir", original_data_dir))
        executor.context.data_dir = Path(temporary.name)
        self.addCleanup(executor._inflight.clear)

    def _start(self, session: str, message: str, agent: str,
               task_key: str = "") -> int:
        return runs_db.start_job(session, message, agent=agent, model="m",
                                 task_key=task_key, effort="high",
                                 main_context=executor.context)

    def test_tasks_and_messages_continue_when_their_session_exists(self) -> None:
        self._start("thread-1", "/story-developer NIM-1", "Codex", "NIM-1")
        self._start("no-session", "/story-developer NIM-2", "Codex", "NIM-2")
        chat = self._start("sid-3", "hi", "GitHub Copilot")
        with patch.object(CodexAgent, "has_session",
                          side_effect=lambda s, cwd: s != "no-session"), \
                patch.object(GitHubCopilotAgent, "has_session",
                             return_value=True), \
                patch.object(executor, "is_paused", return_value=False), \
                patch.object(executor.threading, "Thread") as thread:
            requests = executor._resume_interrupted_jobs()

        self.assertEqual(list(requests), [chat])
        self.assertEqual(requests[chat]["session_id"], "sid-3")
        [call] = thread.call_args_list
        self.assertEqual(call.kwargs["args"], (
            "NIM-1", runs_db.RESUME_PROMPT, "thread-1", "story-developer",
            "m", "Codex", "/story-developer NIM-1", "high", "", True))
        self.assertEqual(executor._inflight, {"NIM-1"})
        self.assertEqual(runs_db.active_jobs(executor.context), [])

    def test_a_paused_codee_continues_nothing(self) -> None:
        self._start("sid-1", "hi", "Codex")
        with patch.object(CodexAgent, "has_session", return_value=True), \
                patch.object(executor, "is_paused", return_value=True):
            self.assertEqual(executor._resume_interrupted_jobs(), {})

    def test_stop_orphan_stops_the_agent_process_group(self) -> None:
        process = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(process.kill)
        executor._stop_orphan(process.pid, "claude")  # not the agent's CLI
        self.assertIsNone(process.poll())
        with patch.object(executor, "ORPHAN_STOP_SECONDS", 1):
            executor._stop_orphan(process.pid, "sleep")
        self.assertEqual(process.wait(5), -15)


class RunTaskLoggingTest(unittest.TestCase):
    """Issue-triggered coding runs land in the runs table like the other triggers."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        original_data_dir = executor.context.data_dir
        self.addCleanup(
            lambda: setattr(executor.context, "data_dir", original_data_dir))
        executor.context.data_dir = Path(self._temporary.name)

    def _runs(self) -> list[dict]:
        return runs_db.recent_runs(main_context=executor.context)

    def test_successful_run_is_recorded(self) -> None:
        with patch.object(executor, "_run_agent", return_value="done"):
            executor._run_task("NIM-1", "/story-developer NIM-1",
                               "sid-1", "story-developer")

        run, = self._runs()
        self.assertEqual(run["skill_name"], "story-developer")
        self.assertEqual(run["trigger_type"], "issue")
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(run["session_id"], "sid-1")
        self.assertEqual(run["message"], "/story-developer NIM-1")
        self.assertEqual(run["user_message"], "/story-developer NIM-1")
        self.assertEqual(run["response"], "done")

    def test_failed_run_is_recorded_with_the_error(self) -> None:
        with patch.object(executor, "_run_agent", side_effect=RuntimeError("over limit")):
            executor._run_task("NIM-2", "/story-developer NIM-2",
                               "sid-2", "story-developer")

        run, = self._runs()
        self.assertEqual(run["status"], "failed")
        self.assertIn("over limit", run["error"])

    def test_a_killed_run_is_logged_as_killed(self) -> None:
        with patch.object(executor, "_run_agent",
                          side_effect=runs_db.JobKilled()):
            executor._run_task("NIM-2", "/story-developer NIM-2",
                               "sid-2", "story-developer")

        run, = self._runs()
        self.assertEqual(run["status"], "killed")
        self.assertEqual(run["error"], runs_db.KILLED_MESSAGE)

    def test_the_history_is_saved_at_the_start_and_at_the_end(self) -> None:
        outcomes = {"succeeded": ["done"], "failed": RuntimeError("over limit"),
                    "killed": runs_db.JobKilled()}
        for status, outcome in outcomes.items():
            with self.subTest(status):
                calls = Mock()
                calls.agent.side_effect = outcome
                with patch.object(executor, "_run_agent", calls.agent), \
                        patch.object(executor.history_worker, "add", calls.add):
                    executor._run_task("NIM-1", "/story-developer NIM-1",
                                       "sid-1", "story-developer")

                self.assertEqual([call[0] for call in calls.mock_calls],
                                 ["add", "agent", "add"])
                calls.add.assert_called_with("NIM-1")
                self.assertEqual(self._runs()[0]["status"], status)

    def test_an_agent_exit_after_a_kill_reads_as_killed(self) -> None:
        def run(*args, **kwargs):
            job, = runs_db.active_jobs(executor.context)
            runs_db.kill_job(job["id"], main_context=executor.context)
            raise RuntimeError("Claude CLI exited -15")

        with patch.object(executor.coding_agent, "run", side_effect=run):
            with self.assertRaises(runs_db.JobKilled):
                executor._run_agent("/nightly", "sid-3")

        self.assertEqual(runs_db.active_jobs(executor.context), [])

    def test_an_agent_failure_without_a_kill_still_fails(self) -> None:
        with patch.object(executor.coding_agent, "run",
                          side_effect=RuntimeError("over limit")):
            with self.assertRaisesRegex(RuntimeError, "over limit") as caught:
                executor._run_agent("/nightly", "sid-4")

        self.assertNotIsInstance(caught.exception, runs_db.JobKilled)

    def test_a_jobs_agent_process_is_recorded_in_its_own_group(self) -> None:
        def run(*args, **kwargs):
            process = executor._JobPopen(["sleep", "30"])
            try:
                job, = runs_db.active_jobs(executor.context)
                self.assertTrue(runs_db.kill_job(
                    job["id"], main_context=executor.context))
                self.assertEqual(os.getpgid(process.pid), process.pid)
                process.wait(timeout=5)
            finally:
                process.kill()
            raise RuntimeError(f"exited {process.returncode}")

        with patch.object(executor.coding_agent, "run", side_effect=run):
            with self.assertRaises(runs_db.JobKilled):
                executor._run_agent("/nightly", "sid-5")

    def test_a_process_spawned_outside_a_job_is_left_alone(self) -> None:
        with patch.object(runs_db, "set_job_pid") as set_pid:
            process = executor._JobPopen(["true"])
            process.wait(timeout=5)

        set_pid.assert_not_called()
        self.assertNotEqual(os.getpgid(0), process.pid)

    def test_bookkeeping_failure_does_not_sink_a_finished_run(self) -> None:
        # finish_job runs in _run_agent's finally; if it raises (a stale call
        # signature, an unwritable db) it must not replace the agent's reply,
        # which would mark a completed run "failed" and leave the cron slot due.
        with patch.object(executor.coding_agent, "run", return_value="done"), \
                patch.object(runs_db, "finish_job",
                             side_effect=TypeError("missing 1 required positional argument")):
            self.assertEqual(executor._run_agent("/story-developer NIM-4", "sid-4"),
                             "done")

    def test_the_run_log_shows_the_command_not_the_agents_wording(self) -> None:
        # A Copilot run is prompted with the skill's file path, but the run log
        # is still the slash command, so both agents' runs read the same.
        prompt = ("Read .claude/skills/story-developer/SKILL.md and follow its "
                  "instructions exactly. STORY_ID = 4124")

        with patch.object(executor, "_run_agent", return_value="done") as run:
            executor._run_task("NIM-5", prompt, "sid-5", "story-developer",
                               label="/story-developer 4124")

        run_record, = self._runs()
        self.assertEqual(run_record["message"], "/story-developer 4124")
        self.assertEqual(run_record["user_message"], prompt)
        # The agent still gets the wording it can act on.
        self.assertEqual(run.call_args.args[0], prompt)

    def test_a_failed_run_is_logged_under_the_command_too(self) -> None:
        with patch.object(executor, "_run_agent", side_effect=RuntimeError("boom")):
            executor._run_task("NIM-6", "Read .claude/skills/x/SKILL.md ...",
                               "sid-6", "story-developer",
                               label="/story-developer 4124")

        run_record, = self._runs()
        self.assertEqual(run_record["message"], "/story-developer 4124")

    def test_the_live_job_row_carries_the_command(self) -> None:
        with patch.object(executor.coding_agent, "run", return_value="done"), \
                patch.object(runs_db, "start_job",
                             return_value="job-1") as started:
            executor._run_agent("Read .claude/skills/x/SKILL.md ...", "sid-7",
                                label="/story-developer 4124")

        self.assertEqual(started.call_args.args[1], "/story-developer 4124")

    def test_only_the_run_of_a_task_gives_its_key_to_the_live_job(self) -> None:
        with patch.object(executor.coding_agent, "run", return_value="done"), \
                patch.object(runs_db, "start_job",
                             return_value="job-1") as started:
            executor._run_task("4124", "Read .claude/skills/x/SKILL.md ...",
                               "sid-9", "story-developer",
                               label="/story-developer 4124")
            executor._run_agent("/story-qa 4124", "sid-10")

        self.assertEqual([c.kwargs["task_key"] for c in started.call_args_list],
                         ["4124", ""])

    def test_a_run_with_no_label_is_shown_as_its_prompt(self) -> None:
        # Cron, email and SQS hand over a skill body and have no command to show.
        with patch.object(executor, "_run_agent", return_value="done"):
            executor._run_task("NIM-7", "Do the nightly sweep", "sid-8",
                               "nightly")

        run_record, = self._runs()
        self.assertEqual(run_record["message"], "Do the nightly sweep")

    def test_counts_include_issue_runs(self) -> None:
        with patch.object(executor, "_run_agent", return_value="done"):
            executor._run_task("NIM-3", "/story-developer NIM-3",
                               "sid-3", "story-developer")

        counts = runs_db.counts(executor.context)
        self.assertEqual(counts, {"total": 1, "last_24h": 1})


class MaxParallelAgentsTest(unittest.TestCase):
    """The cap is read per launch, so a settings edit needs no restart."""

    def setUp(self) -> None:
        original_settings = executor.context.settings
        self.addCleanup(
            lambda: setattr(executor.context, "settings", original_settings))
        executor.context.settings = Settings(max_parallel_agents=2)
        with executor._inflight_lock:
            self.addCleanup(executor._inflight.clear)
            executor._inflight.clear()

    def _submit(self, task_id: str) -> bool:
        # Patch the worker, not the thread: a launched task must really claim
        # its slot, which is what the cap is counting.
        with patch.object(executor, "_run_task") as worker:
            launched = executor._submit_task(task_id, f"/skill {task_id}",
                                             f"sid-{task_id}", "skill")
        if launched:
            worker.assert_called_once()
        return launched

    def test_launches_up_to_the_configured_cap(self) -> None:
        self.assertTrue(self._submit("NIM-1"))
        self.assertTrue(self._submit("NIM-2"))
        self.assertFalse(self._submit("NIM-3"))

    def test_a_raised_cap_applies_without_a_restart(self) -> None:
        self._submit("NIM-1")
        self._submit("NIM-2")

        executor.context.settings = Settings(max_parallel_agents=3)

        self.assertTrue(self._submit("NIM-3"))

    def test_a_lowered_cap_applies_without_a_restart(self) -> None:
        executor.context.settings = Settings(max_parallel_agents=4)
        self._submit("NIM-1")

        executor.context.settings = Settings(max_parallel_agents=1)

        # The one already running is left alone; nothing new starts.
        self.assertFalse(self._submit("NIM-2"))
        self.assertEqual(executor._inflight, {"NIM-1"})

    def test_a_task_already_in_flight_is_not_launched_twice(self) -> None:
        self.assertTrue(self._submit("NIM-1"))
        self.assertFalse(self._submit("NIM-1"))

    def test_a_finished_task_frees_its_slot(self) -> None:
        self._submit("NIM-1")
        self._submit("NIM-2")

        with patch.object(executor, "_run_agent", return_value="done"), \
                patch.object(runs_db, "record_run"):
            executor._run_task("NIM-1", "/skill NIM-1", "sid-1", "skill")

        self.assertEqual(executor._inflight, {"NIM-2"})
        self.assertTrue(self._submit("NIM-3"))

    def test_a_nonsense_cap_still_leaves_one_slot(self) -> None:
        executor.context.settings = Settings(max_parallel_agents=0)
        self.assertEqual(executor._max_parallel_agents(), 1)
        self.assertTrue(self._submit("NIM-1"))
        self.assertFalse(self._submit("NIM-2"))


class _Exploding:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("bad credentials")


if __name__ == "__main__":
    unittest.main()


def _polled_task(key: str, issue_type: str = "task",
                 parent_type: str | None = None) -> Task:
    """One task as a provider hands it over, optionally under a parent.

    ``codee_work_item_types`` is what every provider fills in from the type
    rows in Settings; here it stands for the default mapping, `story` pointed
    at "Story" and `task` at "Task".
    """
    parent = None
    if parent_type is not None:
        parent = Task(key=f"{key}-parent", summary="The parent",
                      status="Active", issue_type=parent_type.casefold(),
                      priority="High", work_item_type=parent_type)
    return Task(key=key, summary="Some work", status="Ready",
                issue_type=issue_type, priority="High",
                work_item_type=issue_type.capitalize(), parent=parent,
                codee_work_item_types=frozenset({"story", "task"}))


class ParentWorkItemSkipTest(unittest.TestCase):
    """A poll leaves an item whose parent Codee polls to that parent's run."""

    def setUp(self) -> None:
        self.provider = Mock()
        self.provider.is_configured.return_value = True
        self.skills = [
            IssueTriggeredSkill(name="Task developer", slug="task-developer",
                                path=Path(
                                    "/repo/.claude/skills/task/SKILL.md"),
                                statuses=("Ready",), issue_type="task"),
            IssueTriggeredSkill(name="Story developer", slug="story-developer",
                                path=Path(
                                    "/repo/.claude/skills/story/SKILL.md"),
                                statuses=("Ready",), issue_type="story"),
        ]
        for name in ("trigger_cron_skills", "trigger_aws_sqs_skills",
                     "trigger_email_skills", "_refresh_config"):
            patcher = patch.object(executor, name)
            self.addCleanup(patcher.stop)
            patcher.start()
        for name, result in (("_pull_latest_code", True),
                             ("_load_sessions", {}),
                             ("find_issue_triggered_skills", self.skills)):
            patcher = patch.object(executor, name, return_value=result)
            self.addCleanup(patcher.stop)
            patcher.start()
        threads = patch.dict(executor._trigger_threads, clear=True)
        self.addCleanup(threads.stop)
        threads.start()
        provider = patch.object(executor, "tasks_provider", self.provider)
        self.addCleanup(provider.stop)
        provider.start()

    def _submitted(self, *tasks: Task) -> list[str]:
        """The task ids a poll over ``tasks`` actually launched an agent for."""
        self.provider.get_tasks.return_value = list(tasks)
        with patch.object(executor, "_submit_task") as submit:
            executor.run_once()
        return [call.args[0] for call in submit.call_args_list]

    def test_paused_executor_starts_no_trigger_or_issue_work(self) -> None:
        with patch.object(executor, "is_paused", return_value=True), \
                patch.object(executor, "_start_trigger") as start:
            executor.run_once()

        start.assert_not_called()
        self.provider.get_tasks.assert_not_called()

    def test_a_running_trigger_holds_up_nothing_else(self) -> None:
        names = {"cron": "trigger_cron_skills",
                 "aws-sqs": "trigger_aws_sqs_skills",
                 "email": "trigger_email_skills"}
        self.provider.get_tasks.return_value = [_polled_task("NIM-5")]
        for slow in names:
            with self.subTest(slow=slow), \
                    patch.dict(executor._trigger_threads, clear=True), \
                    patch.object(executor, "_submit_task") as submit:
                release = threading.Event()
                triggers = {name: getattr(executor, attribute)
                            for name, attribute in names.items()}
                for trigger in triggers.values():
                    trigger.reset_mock(side_effect=True)
                triggers[slow].side_effect = (
                    lambda *args, **kwargs: release.wait(10))
                try:
                    for _ in range(2):
                        executor.run_once()
                        for name in names:
                            if name != slow:
                                executor._trigger_threads[name].join(5)
                    self.assertTrue(executor._trigger_threads[slow].is_alive())
                    self.assertEqual(submit.call_count, 2)
                    # The slow one is not started again, the others are.
                    self.assertEqual(
                        {name: trigger.call_count
                         for name, trigger in triggers.items()},
                        {name: 1 if name == slow else 2 for name in names})
                finally:
                    release.set()
                    executor._trigger_threads[slow].join(5)
                executor.run_once()
                for thread in executor._trigger_threads.values():
                    thread.join(5)
                self.assertEqual(triggers[slow].call_count, 2)

    def test_a_failed_pass_does_not_stop_the_next_one(self) -> None:
        trigger = Mock(side_effect=OSError("no state file"))
        for _ in range(2):
            executor._start_trigger("cron", trigger)
            executor._trigger_threads["cron"].join(5)
        self.assertEqual(trigger.call_count, 2)

    def test_pause_while_polling_prevents_issue_launch(self) -> None:
        with patch.object(executor, "is_paused", return_value=True), \
                patch.object(executor, "_run_task") as run_task:
            launched = executor._submit_task(
                "NIM-4", "prompt", "session", "Task developer")

        self.assertFalse(launched)
        run_task.assert_not_called()

    def test_an_item_under_a_mapped_parent_is_left_to_that_parents_run(self) -> None:
        self.assertEqual(
            self._submitted(_polled_task("NIM-1", parent_type="Story")), [])

    def test_a_parent_mapped_to_any_work_item_counts(self) -> None:
        # Not only the story: a task under a task is worked by the parent's
        # own run just the same.
        self.assertEqual(
            self._submitted(_polled_task("NIM-2", parent_type="Task")), [])

    def test_a_story_under_a_mapped_parent_is_skipped_too(self) -> None:
        # The rule is about the parent, not about what the child is.
        self.assertEqual(
            self._submitted(_polled_task("NIM-3", issue_type="story",
                                         parent_type="Story")), [])

    def test_an_item_under_an_unmapped_parent_is_worked(self) -> None:
        # An Epic is nothing Codee polls, so nothing else will do this work.
        self.assertEqual(
            self._submitted(_polled_task("NIM-4", parent_type="Epic")),
            ["NIM-4"])

    def test_an_item_with_no_parent_is_worked(self) -> None:
        self.assertEqual(self._submitted(_polled_task("NIM-5")), ["NIM-5"])
