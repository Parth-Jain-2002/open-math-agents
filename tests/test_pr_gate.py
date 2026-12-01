"""Run the PR gate against mocked GitHub responses."""

import copy
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import pr_gate


REPO = "owner/repo"
HEAD = "a" * 40
PR = f"repos/{REPO}/pulls/12"
FILES = f"{PR}/files?per_page=2"
COMMENTS = f"repos/{REPO}/issues/12/comments"


def blob(text, truncated=False):
    return {"oid": "oid", "text": text, "isTruncated": truncated}


def lookup(incumbent=None, candidate=None):
    return {"data": {"repository": {
        "main": {"target": {"oid": "base"}},
        "incumbent": incumbent,
        "pullRequest": {"headRepository": {"candidate": candidate}},
    }}}


class GateTest(unittest.TestCase):
    def setUp(self):
        self.pr = {
            "title": "submission", "state": "open", "draft": False, "labels": [],
            "base": {"ref": "main"}, "head": {"sha": HEAD}, "changed_files": 1,
        }

    def run_gate(self, *responses):
        with patch.object(pr_gate, "api", side_effect=[self.pr, *responses]) as api:
            pr_gate.gate(REPO, 12, HEAD)
        return api.call_args_list

    def assert_closed(self, calls, reason):
        comment, close = [call.args for call in calls[-2:]]
        self.assertEqual(comment[:2], (COMMENTS, "-f"))
        self.assertIn(reason, comment[2])
        self.assertEqual(close, (PR, "-X", "PATCH", "-f", "state=closed"))

    def test_exempt_prs_and_stale_events(self):
        for state in (
            {"draft": True}, {"title": "  [INFRA] changes"},
            {"labels": [{"name": "needs-human-review"}]}, {"state": "closed"},
            {"base": {"ref": "staging"}}, {"head": {"sha": "new"}},
        ):
            with self.subTest(state=state):
                orig = self.pr.copy()
                self.pr.update(state)
                self.assertEqual([call.args for call in self.run_gate()], [(PR,)])
                self.pr = orig

    def test_wrong_number_of_files(self):
        for count in (0, 2):
            with self.subTest(count=count):
                self.pr["changed_files"] = count
                calls = self.run_gate(self.pr, {}, {})
                self.assertEqual(len(calls), 4)
                self.assert_closed(calls, pr_gate.ONE_FILE)

    def test_wrong_path_or_change_type(self):
        for path, status in (
            ("tools/oma.sh", "added"), ("proofs/nested/x.lean", "added"),
            ("proofs/x.lean", "removed"), ("proofs/x.lean", "renamed"),
        ):
            with self.subTest(path=path, status=status):
                calls = self.run_gate([{"filename": path, "status": status}], self.pr, {}, {})
                self.assert_closed(calls, pr_gate.FILE_RULE)

    def test_new_allowed_file(self):
        for path in ("statements/x.lean", "reductions/x.R1.lean", "proofs/x.lean"):
            with self.subTest(path=path):
                calls = self.run_gate([{"filename": path, "status": "added"}], lookup())
                self.assertEqual(len(calls), 3)
                self.assertEqual(calls[1].args, (FILES,))
                self.assertIn(f"main=refs/heads/main:{path}", calls[2].args)
                self.assertIn(f"head={HEAD}:{path}", calls[2].args)

    def test_duplicate_statement_and_reduction(self):
        for path, status in (("statements/x.lean", "added"), ("reductions/x.R1.lean", "modified")):
            with self.subTest(path=path):
                calls = self.run_gate(
                    [{"filename": path, "status": status}], lookup({"oid": "old"}), self.pr, {}, {},
                )
                self.assert_closed(calls, f"already on main: `{path}`")

    def test_shorter_proof_thresholds(self):
        for old, new, eligible in ((100, 80, True), (100, 81, False), (1000, 951, False), (1000, 950, True)):
            with self.subTest(old=old, new=new):
                responses = [
                    [{"filename": "proofs/x.lean", "status": "modified"}],
                    lookup(blob("x" * old), blob("x" * new + " -- ignored")),
                ]
                if eligible:
                    self.assertEqual(len(self.run_gate(*responses)), 3)
                else:
                    calls = self.run_gate(*responses, self.pr, {}, {})
                    self.assert_closed(calls, f"yours: {new}, current: {old}")

    def test_uncertain_data_leaves_pr_open(self):
        for result in ({"errors": [{"message": "failed"}]}, lookup(blob("x", truncated=True))):
            with self.subTest(result=result):
                with patch.object(pr_gate, "api", side_effect=[
                    self.pr, [{"filename": "proofs/x.lean", "status": "modified"}], result,
                ]) as api:
                    with self.assertRaises(ValueError):
                        pr_gate.gate(REPO, 12, HEAD)
                    self.assertEqual(api.call_count, 3)
        with patch.object(pr_gate, "api", side_effect=[self.pr, subprocess.TimeoutExpired("gh", 30)]) as api:
            with self.assertRaises(subprocess.TimeoutExpired):
                pr_gate.gate(REPO, 12, HEAD)
            self.assertEqual(api.call_count, 2)

    def test_rechecks_before_mutating(self):
        self.pr["changed_files"] = 2
        for change in (
            {"head": {"sha": "new"}}, {"labels": [{"name": "needs-human-review"}]},
            {"title": "[infra] maintenance"}, {"draft": True}, {"changed_files": 1},
        ):
            with self.subTest(change=change):
                latest = copy.deepcopy(self.pr)
                latest.update(change)
                self.assertEqual(len(self.run_gate(latest)), 2)

    def test_comment_failure_does_not_close(self):
        self.pr["changed_files"] = 2
        with patch.object(pr_gate, "api", side_effect=[
            self.pr, self.pr, subprocess.CalledProcessError(1, "gh"),
        ]) as api:
            with self.assertRaises(subprocess.CalledProcessError):
                pr_gate.gate(REPO, 12, HEAD)
            self.assertEqual(api.call_count, 3)
            self.assertEqual(api.call_args.args[0], COMMENTS)


if __name__ == "__main__":
    unittest.main()
