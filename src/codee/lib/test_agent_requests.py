import unittest
from datetime import datetime
from unittest.mock import patch

from codee_agent_abstract.provider import PeepEntry
from codee_agent_codex.provider import CodexAgent

from codee.lib import agent_requests


class StepsTest(unittest.TestCase):
    """The steps of one message, out of a session that holds several."""

    REQUEST = agent_requests.AgentRequest(
        id="r1", owner="ann", message="hi", provider="codex", model="",
        session_id="s1", resume=True, status="succeeded", response="",
        error="", job_id=None)
    SINCE = datetime.fromisoformat("2026-12-10T12:00:00+00:00")
    UNTIL = datetime.fromisoformat("2026-12-10T12:05:00+00:00")
    ENTRIES = [
        PeepEntry("text", "earlier message", "2026-12-10T11:59:59.999Z"),
        PeepEntry("thinking", "hm", "2026-12-10T12:01:00Z"),
        PeepEntry("tool", "Bash: ls", "2026-12-10T12:01:00Z"),
        PeepEntry("text", "no time"),
        PeepEntry("text", "x" * 5000, "2026-12-10T12:05:00Z"),
        PeepEntry("text", "later message", "2026-12-10T12:05:00.001Z")]

    def steps(self, until: datetime | None) -> list[tuple[str, str]]:
        with patch.object(CodexAgent, "peep", return_value=self.ENTRIES):
            found = agent_requests.steps(self.REQUEST, self.SINCE, until)
        return [(step.kind, step.text[:13]) for step in found]

    def test_an_ended_message_has_only_its_own_steps(self) -> None:
        self.assertEqual(self.steps(self.UNTIL), [
            ("tool", "Bash: ls"), ("text", "x" * 13)])

    def test_a_running_message_has_all_steps_since_its_start(self) -> None:
        self.assertEqual(self.steps(None), [
            ("tool", "Bash: ls"), ("text", "no time"), ("text", "x" * 13),
            ("text", "later message")])

    def test_steps_are_cut_short(self) -> None:
        with patch.object(CodexAgent, "peep", return_value=self.ENTRIES):
            found = agent_requests.steps(self.REQUEST, self.SINCE, self.UNTIL)
        self.assertLess(len(found[-1].text), 310)

    def test_a_session_that_cannot_be_read_has_no_steps(self) -> None:
        for broken in ({"return_value": None}, {"side_effect": OSError("x")}):
            with patch.object(CodexAgent, "peep", **broken):
                self.assertEqual(agent_requests.steps(
                    self.REQUEST, self.SINCE, self.UNTIL), [])


if __name__ == "__main__":
    unittest.main()
