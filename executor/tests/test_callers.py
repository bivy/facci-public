"""Who adds a job and what it belongs to (docs/spec.md, Job record)."""
import subprocess
import tempfile
import unittest
from pathlib import Path

import support

callers = support.load_module("callers", support.EXECUTOR / "callers.py")


class WhoTest(unittest.TestCase):
    def test_claude_codex_and_a_plain_shell_are_told_apart(self) -> None:
        claude = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "a1", "PATH": "/bin"}
        codex = {"CODEX_THREAD_ID": "b2", "PATH": "/bin"}
        self.assertEqual([callers.who(env)["agent"] for env in (claude, codex, {"PATH": "/bin"})], ["Claude", "Codex", None])
        self.assertEqual(callers.who(dict(claude, **codex))["agent"], "Codex")  # a Codex started from a Claude session

    def test_no_agent_gives_a_session_name_and_an_option_wins(self) -> None:
        self.assertEqual(callers.who({"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "a1"}), {"agent": "Claude", "session": None})
        self.assertEqual(callers.who({"CLAUDECODE": "1"}, "Sam", "night checks"), {"agent": "Sam", "session": "night checks"})


def git(folder: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


class LabelsTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        git(self.dir, "init", "-q", "-b", "ticket/8671")
        git(self.dir, "commit", "-q", "--allow-empty", "-m", "first")

    def test_the_repository_and_branch_are_read_after_what_was_given(self) -> None:
        git(self.dir, "remote", "add", "origin", "git@example.com:sam/shop-app.git")
        given = [{"name": "ticket", "text": "Ticket 8671", "url": "not even a link"}]
        self.assertEqual(callers.labels(str(self.dir), given), given + [
            {"name": "repository", "text": "sam/shop-app", "url": "https://example.com/sam/shop-app"},
            {"name": "branch", "text": "ticket/8671", "url": None}])

    def test_a_given_name_is_not_read_over(self) -> None:
        git(self.dir, "remote", "add", "origin", "git@example.com:sam/shop-app.git")
        given = [{"name": "Branch", "text": "mine", "url": None}, {"name": "repository", "text": "theirs", "url": None}]
        self.assertEqual(callers.labels(str(self.dir), given), given)

    def test_an_address_keeps_no_user_or_password(self) -> None:
        shown = callers.repository("https://sam:secret@example.com/sam/shop-app.git")
        self.assertEqual(shown, {"name": "repository", "text": "sam/shop-app", "url": "https://example.com/sam/shop-app"})
        self.assertEqual(callers.repository("ssh://git@example.com:22/sam/shop-app")["url"], "https://example.com/sam/shop-app")
        self.assertEqual(callers.repository("work-alias:sam/shop-app"), {"name": "repository", "text": "sam/shop-app", "url": None})
        self.assertIsNone(callers.repository("/srv/git/shop-app.git"))

    def test_no_remote_a_detached_head_or_no_checkout_says_less(self) -> None:
        git(self.dir, "checkout", "-q", "--detach")
        self.assertEqual(callers.labels(str(self.dir), []), [])
        self.assertEqual(callers.labels("/", []), [])


if __name__ == "__main__":
    unittest.main()
