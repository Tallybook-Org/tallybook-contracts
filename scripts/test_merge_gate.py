#!/usr/bin/env python3
"""Tests for scripts/merge_gate.py, run by the gate-selftest CI job.

They replace the gate's one network function, api(), with an in-memory
GitHub, so they need no token and no network. Each test builds a pull
request, its reviews, comments, files and checks, runs evaluate(), and
asserts which status the gate set and whether it merged.

Standard library only: python3 -I scripts/test_merge_gate.py
"""

from __future__ import annotations

import os
import re
import sys
import unittest

os.environ.setdefault("GITHUB_REPOSITORY", "Tallybook-Org/example")
os.environ.setdefault("GH_TOKEN", "test-token")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import merge_gate  # noqa: E402

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
OLD = "1111111111111111111111111111111111111111"
CONFIG = {
    "maintainers": ["ciscokwiz"],
    "required_checks": ["malware-audit", "build"],
    "status_context": "auto-merge",
    "merge_method": "merge",
}


class FakeGitHub:
    def __init__(self):
        self.reviews: list[dict] = []
        self.comments: list[dict] = []
        self.files = ["internal/x_test.go"]
        self.runs = [
            {"id": 1, "name": "malware-audit", "status": "completed", "conclusion": "success"},
            {"id": 2, "name": "build", "status": "completed", "conclusion": "success"},
        ]
        self.statuses: list[dict] = []
        self.roles = {"ciscokwiz": "admin", "someone": "write"}
        self.merges: list[dict] = []

    def __call__(self, method, path, body=None):
        p = path.split("?")[0]
        found = re.search(r"[?&]page=(\d+)", path)
        page = int(found.group(1)) if found else 1
        if method == "GET" and page > 1:
            return 200, []
        if method == "GET" and p.endswith("/reviews"):
            return 200, self.reviews
        if method == "GET" and p.endswith("/comments"):
            return 200, self.comments
        if method == "GET" and p.endswith("/files"):
            return 200, [{"filename": f} for f in self.files]
        if method == "GET" and p.endswith("/check-runs"):
            return 200, {"check_runs": self.runs}
        if method == "GET" and p.endswith("/statuses"):
            return 200, list(self.statuses)
        if method == "GET" and "/collaborators/" in p:
            login = p.split("/collaborators/")[1].split("/")[0]
            return 200, {"role_name": self.roles.get(login, "read")}
        if method == "POST" and "/statuses/" in p:
            entry = dict(body)
            entry["id"] = len(self.statuses) + 100
            entry["created_at"] = "2026-12-23T12:00:%02dZ" % len(self.statuses)
            self.statuses.append(entry)
            return 201, entry
        if method == "PUT" and p.endswith("/merge"):
            self.merges.append(body)
            return 200, {"merged": True, "sha": "f" * 40}
        raise AssertionError(f"unexpected call {method} {path}")


def pr(draft=False):
    return {
        "number": 7,
        "title": "test: something",
        "draft": draft,
        "head": {"sha": HEAD, "label": "someone:branch"},
        "base": {"ref": "main", "repo": {"default_branch": "main"}},
    }


class MergeGateTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self._api = merge_gate.api
        merge_gate.api = self.gh

    def tearDown(self):
        merge_gate.api = self._api

    def run_gate(self, draft=False):
        merge_gate.evaluate(pr(draft), CONFIG, {})
        return self.gh.statuses[-1]

    def test_waits_without_an_approval(self):
        st = self.run_gate()
        self.assertEqual(st["state"], "pending")
        self.assertIn("Waiting for @ciscokwiz", st["description"])
        self.assertEqual(self.gh.merges, [])

    def test_draft_waits(self):
        self.gh.reviews = [{"user": {"login": "ciscokwiz"}, "state": "APPROVED", "commit_id": HEAD}]
        self.assertEqual(self.run_gate(draft=True)["state"], "pending")
        self.assertEqual(self.gh.merges, [])

    def test_review_on_latest_commit_merges_pinned_to_it(self):
        self.gh.reviews = [{"user": {"login": "ciscokwiz"}, "state": "APPROVED", "commit_id": HEAD}]
        st = self.run_gate()
        self.assertEqual(st["state"], "success")
        self.assertEqual(len(self.gh.merges), 1)
        self.assertEqual(self.gh.merges[0]["sha"], HEAD)
        self.assertEqual(self.gh.merges[0]["merge_method"], "merge")

    def test_review_on_an_older_commit_does_not_count(self):
        self.gh.reviews = [{"user": {"login": "ciscokwiz"}, "state": "APPROVED", "commit_id": OLD}]
        self.assertEqual(self.run_gate()["state"], "pending")
        self.assertEqual(self.gh.merges, [])

    def test_approval_from_a_non_maintainer_does_not_count(self):
        self.gh.reviews = [{"user": {"login": "someone"}, "state": "APPROVED", "commit_id": HEAD}]
        self.gh.comments = [{"user": {"login": "someone"}, "body": "/approve " + HEAD[:7], "created_at": "2026-12-23T13:00:00Z"}]
        self.assertEqual(self.run_gate()["state"], "pending")
        self.assertEqual(self.gh.merges, [])

    def test_listed_maintainer_without_admin_or_maintain_role_does_not_count(self):
        self.gh.roles["ciscokwiz"] = "write"
        self.gh.reviews = [{"user": {"login": "ciscokwiz"}, "state": "APPROVED", "commit_id": HEAD}]
        self.assertEqual(self.run_gate()["state"], "pending")
        self.assertEqual(self.gh.merges, [])

    def test_changes_requested_blocks_an_approval(self):
        self.gh.reviews = [{"user": {"login": "ciscokwiz"}, "state": "CHANGES_REQUESTED", "commit_id": HEAD}]
        self.gh.comments = [{"user": {"login": "ciscokwiz"}, "body": "/approve " + HEAD[:7], "created_at": "2026-12-23T13:00:00Z"}]
        self.assertEqual(self.run_gate()["state"], "pending")
        self.assertEqual(self.gh.merges, [])

    def test_approve_comment_naming_the_latest_commit_merges(self):
        self.gh.comments = [{"user": {"login": "ciscokwiz"}, "body": "/approve " + HEAD[:7], "created_at": "2026-12-23T13:00:00Z"}]
        self.assertEqual(self.run_gate()["state"], "success")
        self.assertEqual(len(self.gh.merges), 1)

    def test_approve_comment_naming_another_commit_does_not_count(self):
        self.gh.comments = [{"user": {"login": "ciscokwiz"}, "body": "/approve " + OLD[:7], "created_at": "2026-12-23T13:00:00Z"}]
        self.assertEqual(self.run_gate()["state"], "pending")

    def test_bare_approve_after_the_gate_saw_the_commit_merges(self):
        self.gh.statuses = [{"id": 1, "context": "auto-merge", "state": "pending", "created_at": "2026-12-23T12:00:00Z"}]
        self.gh.comments = [{"user": {"login": "ciscokwiz"}, "body": "/approve", "created_at": "2026-12-23T12:30:00Z"}]
        self.assertEqual(self.run_gate()["state"], "success")
        self.assertEqual(len(self.gh.merges), 1)

    def test_bare_approve_from_before_the_latest_push_does_not_count(self):
        self.gh.statuses = [{"id": 1, "context": "auto-merge", "state": "pending", "created_at": "2026-12-23T12:00:00Z"}]
        self.gh.comments = [{"user": {"login": "ciscokwiz"}, "body": "/approve", "created_at": "2026-12-23T11:00:00Z"}]
        self.assertEqual(self.run_gate()["state"], "pending")
        self.assertEqual(self.gh.merges, [])

    def test_bare_approve_before_the_gate_ever_ran_does_not_count(self):
        self.gh.comments = [{"user": {"login": "ciscokwiz"}, "body": "/approve", "created_at": "2026-12-23T12:30:00Z"}]
        self.assertEqual(self.run_gate()["state"], "pending")

    def test_approved_but_a_check_failed(self):
        self.gh.reviews = [{"user": {"login": "ciscokwiz"}, "state": "APPROVED", "commit_id": HEAD}]
        self.gh.runs[1]["conclusion"] = "failure"
        st = self.run_gate()
        self.assertEqual(st["state"], "failure")
        self.assertIn("build", st["description"])
        self.assertEqual(self.gh.merges, [])

    def test_approved_but_a_check_still_running(self):
        self.gh.reviews = [{"user": {"login": "ciscokwiz"}, "state": "APPROVED", "commit_id": HEAD}]
        self.gh.runs[1].update(status="in_progress", conclusion=None)
        self.assertEqual(self.run_gate()["state"], "pending")
        self.assertEqual(self.gh.merges, [])

    def test_missing_required_check_counts_as_waiting(self):
        self.gh.reviews = [{"user": {"login": "ciscokwiz"}, "state": "APPROVED", "commit_id": HEAD}]
        self.gh.runs = self.gh.runs[:1]
        self.assertEqual(self.run_gate()["state"], "pending")
        self.assertEqual(self.gh.merges, [])

    def test_workflow_changes_are_never_merged_by_the_gate(self):
        self.gh.files = [".github/workflows/ci.yml"]
        self.gh.reviews = [{"user": {"login": "ciscokwiz"}, "state": "APPROVED", "commit_id": HEAD}]
        st = self.run_gate()
        self.assertEqual(st["state"], "success")
        self.assertIn("merge by hand", st["description"])
        self.assertEqual(self.gh.merges, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
