"""BadCat: review protocol, merge gate, watcher, state, lock, packaging."""
import contextlib
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import misscat
from badcat import cli
from badcat.github import GhClient, OpenPR, TransientGhError
from badcat.protocol import (BLOCKED, INVALID, PLUS1, READY, WAITING, Review, evaluate,
                             parse_header)

A, B = "a" * 40, "b" * 40
ME = frozenset({"me"})


def body(marker, sha, evidence="looks fine"):
    return f"{marker}\nHEAD: {sha}\n\n{evidence}"


_ids = iter(range(1, 10_000))


def rev(marker, sha, commit=None, state="COMMENTED", login="me", at="2026-01-01T00:00:00Z", text=None):
    return Review(next(_ids), login, state, text if text is not None else body(marker, sha),
                  commit or sha, at)


def seq(*reviews):
    """Give reviews increasing submission times in the order given."""
    return [r.__class__(r.id, r.login, r.state, r.body, r.commit_id, f"2026-01-01T00:00:{i:02d}Z")
            for i, r in enumerate(reviews)]


class ProtocolTests(unittest.TestCase):
    def test_effective_sequence_supersedes_history_and_resets_stage_two(self):
        for markers, expected in [
            (("-1",), BLOCKED), (("-1", "+1"), PLUS1),
            (("-1", "+1", "+2"), READY), (("+1", "+2", "-1"), BLOCKED),
            (("+1", "+2", "-1", "+1"), PLUS1),
            (("+1", "+2", "-1", "+1", "+2"), READY),
            (("+1", "+2", "-1", "+2"), INVALID),
            (("+1", "+2", "+1"), PLUS1),
        ]:
            with self.subTest(markers=markers):
                reviews = seq(*(rev(marker, A) for marker in markers))
                result = evaluate(list(reversed(reviews)), A, ME)
                self.assertEqual(result.stage, expected)
                if expected in (PLUS1, READY):
                    self.assertEqual(result.plus1_review_id,
                                     [r.id for r in reviews if r.body.startswith("+1\n")][-1])
                else:
                    self.assertIsNone(result.plus1_review_id)

    def test_clean_sequence_supersedes_resolved_invalid_reviews(self):
        for invalid in (rev(None, A, text="-1: FAIL"), rev("+1", B, commit=A),
                        rev("+1", A, text=body("+1", A, "")),
                        rev("+1", A, state="CHANGES_REQUESTED")):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.stage(seq(invalid, rev("+1", A), rev("+2", A))), READY)
                self.assertEqual(self.stage(seq(rev("+1", A), rev("+2", A), invalid)), INVALID)
                self.assertNotEqual(self.stage(seq(invalid, rev("+2", A))), READY)

    def stage(self, reviews, head=A, trusted=ME):
        return evaluate(reviews, head, trusted).stage

    def test_pr287_history(self):
        self.assertEqual(self.stage(seq(rev("+1", A), rev("-1", A))), BLOCKED)
        old = seq(rev("+1", A), rev("-1", A))
        self.assertEqual(self.stage(old, head=B), WAITING)  # new HEAD clears old passes
        self.assertEqual(self.stage(seq(rev("-1", A), rev("+1", B), rev("+2", B)), head=B), READY)

    def test_pr288_invalid_first_line(self):
        r = rev(None, A, text=f"-1 : FAIL (blocker found)\nHEAD: {A}\n\nevidence")
        self.assertEqual(self.stage([r]), INVALID)
        self.assertEqual(self.stage(seq(rev("+1", A), r, rev("+2", A))), INVALID)

    def test_header_strictness_never_authorizes(self):
        bad = [
            "\n+1\nHEAD: %s\n\nx" % A,
            " +1\nHEAD: %s\n\nx" % A,
            "**+1**\nHEAD: %s\n\nx" % A,
            "+1\n\nHEAD: %s\n\nx" % A,
            "+1\nHEAD: %s\n\nx" % A.upper(),
            "+1\nHEAD: %s\n\nx" % A[:7],
            "+1\nHEAD: %s\n" % A,
            "+1\nHEAD: %s\n  \n" % A,
            "Review\n+1\nHEAD: %s\n\nx" % A,
            "+1\nHEAD: %s" % A,
        ]
        for text in bad:
            with self.subTest(text=text):
                self.assertNotEqual(self.stage(seq(rev(None, A, text=text), rev("+2", A))), READY)
        self.assertIsNone(parse_header("+3\nHEAD: %s\n\nx" % A))
        self.assertEqual(parse_header("+1\r\nHEAD: %s\r\n\r\nx" % A)[0], "+1")

    def test_sha_and_state_mismatches(self):
        self.assertNotEqual(self.stage(seq(rev("+1", A, commit=B), rev("+2", A, commit=B))), READY)
        self.assertEqual(self.stage(seq(rev("+1", B, commit=A))), INVALID)  # contradictory
        self.assertEqual(self.stage(seq(rev("+1", A, state="APPROVED"), rev("+2", A, state="APPROVED"))), WAITING)
        self.assertEqual(self.stage([rev("+1", A, at="")]), WAITING)  # not submitted

    def test_ordering_and_conflicts(self):
        self.assertEqual(self.stage(seq(rev("+2", A))), INVALID)
        self.assertEqual(self.stage(seq(rev("+2", A), rev("+1", A))), PLUS1)
        self.assertEqual(self.stage(seq(rev("+1", A))), PLUS1)
        self.assertEqual(self.stage(seq(rev("+1", A), rev("+2", A), rev("-1", A))), BLOCKED)
        self.assertEqual(self.stage(seq(rev("+1", A), rev("+2", A))), READY)

    def test_non_pass_reviews_after_pass_hold_the_head(self):
        passes = [rev("+1", A), rev("+2", A)]
        for state, text in (("COMMENTED", "## 1차 리뷰 — 변경 요청"), ("CHANGES_REQUESTED", "## 1차 리뷰 — 변경 요청"),
                            ("COMMENTED", ""), ("CHANGES_REQUESTED", body("+2", A))):
            with self.subTest(state=state, text=text[:8]):
                self.assertEqual(self.stage(seq(*passes, rev(None, A, state=state, text=text))), INVALID)
        # before the first +1, on an old HEAD, from APPROVE, or from an untrusted user: no hold
        self.assertEqual(self.stage(seq(rev(None, A, text="hi"), *passes)), READY)
        self.assertEqual(self.stage(seq(*passes, rev(None, B, state="CHANGES_REQUESTED", text="x"))), READY)
        self.assertEqual(self.stage(seq(*passes, rev(None, A, state="APPROVED", text="x"))), READY)
        self.assertEqual(self.stage(seq(*passes, rev(None, A, login="eve", text="x"))), READY)

    def test_tie_break_by_id(self):
        same = "2026-01-01T00:00:00Z"
        r1 = Review(1, "me", "COMMENTED", body("+1", A), A, same)
        r2 = Review(2, "me", "COMMENTED", body("+2", A), A, same)
        self.assertEqual(evaluate([r2, r1], A, ME).stage, READY)

    def test_untrusted_reviewer(self):
        reviews = seq(rev("+1", A, login="eve"), rev("+2", A, login="eve"))
        v = evaluate(reviews, A, ME)
        self.assertEqual(v.stage, WAITING)
        self.assertIn("eve", v.detail)
        self.assertEqual(evaluate(reviews, A, frozenset()).stage, WAITING)  # fail closed
        self.assertEqual(evaluate(reviews, A, frozenset({"eve"})).stage, READY)
        shared = seq(rev("+1", A, login="Me"), rev("+2", A, login="me"))  # same account is fine
        self.assertEqual(evaluate(shared, A, ME).stage, READY)


def run(name, head=A, conclusion="success", status="completed", app="github-actions", id=1):
    return {"name": name, "head_sha": head, "status": status, "conclusion": conclusion,
            "id": id, "app": {"slug": app}}


class FakeClient:
    def __init__(self, head=A, draft=False, reviews=None, labels=()):
        self.head, self.draft, self.labels = head, draft, frozenset(labels)
        self.review_list = reviews if reviews is not None else seq(rev("+1", A), rev("+2", A))
        self.raw = {"state": "open", "merged": False, "mergeable": True, "mergeable_state": "clean",
                    "draft": draft, "head": {"sha": head},
                    "labels": [{"name": label} for label in self.labels]}
        self.runs = [run("Validate and test Typewriter", head)]
        self.workflows = []
        self.status = {"state": "pending", "total_count": 0, "sha": head}
        self.calls, self.fail = [], {}
        self.merge_error = None
        self.rerun_error = None
        self.open = True

    def _maybe_fail(self, name):
        if name in self.fail:
            raise misscat.GhError(self.fail[name])

    def open_prs(self):
        self._maybe_fail("open_prs")
        return [OpenPR(7, self.head, self.draft, "u", "t", self.labels)] if self.open else []

    def pr(self, n):
        self._maybe_fail("pr")
        return self.raw

    def reviews(self, n):
        self._maybe_fail("reviews")
        return self.review_list

    def check_runs(self, sha):
        return self.runs

    def workflow_runs(self, sha):
        self._maybe_fail("workflow_runs")
        return self.workflows

    def combined_status(self, sha):
        return self.status

    def merge(self, n, sha):
        self.calls.append(("merge", n, sha))
        if isinstance(self.merge_error, Exception):
            raise self.merge_error
        if self.merge_error:
            raise misscat.GhError(self.merge_error)
        self.raw["merged"] = True
        self.open = False

    def rerun_workflow(self, run_id):
        self.calls.append(("rerun", run_id))
        if self.rerun_error:
            raise self.rerun_error


class WatcherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def watcher(self, client, merge=False):
        return cli.Watcher("o/r", client, cli.NotifyState(self.dir / "s.json"), ME, merge,
                           sleep=lambda s: None)

    def run_cycle(self, w):
        with self.assertLogs("badcat", level="DEBUG") as cm:
            logging_marker()
            delay = w.cycle()
        return delay, [m for m in cm.output if "dummy" not in m]

    def test_notify_only_never_writes_even_when_eligible(self):
        c = FakeClient()
        w = self.watcher(c)
        _, out = self.run_cycle(w)
        self.assertEqual(c.calls, [])
        self.assertTrue(any("ready to merge (notify only)" in m for m in out))

    def test_merge_mode_squash_with_head_guard_once(self):
        c = FakeClient()
        w = self.watcher(c, merge=True)
        _, out = self.run_cycle(w)
        self.assertEqual(c.calls, [("merge", 7, A)])
        self.assertTrue(any("merged (squash" in m for m in out))
        self.assertEqual(w.state.prs, {})

    def test_merge_level_one_accepts_plus_one_and_plus_two(self):
        for reviews in (
            seq(rev("+1", A)),
            seq(rev("+1", A), rev("+2", A)),
        ):
            with self.subTest(reviews=len(reviews)):
                c = FakeClient(reviews=reviews)
                _, out = self.run_cycle(self.watcher(c, merge=1))
                self.assertEqual(c.calls, [("merge", 7, A)])
                self.assertTrue(any("merged (squash" in message for message in out))

    def test_merge_level_two_and_bare_legacy_boolean_still_wait_for_plus_two(self):
        for merge in (2, True):
            with self.subTest(merge=merge):
                c = FakeClient(reviews=seq(rev("+1", A)))
                w = self.watcher(c, merge=merge)
                self.run_cycle(w)
                self.assertEqual(c.calls, [])
                self.assertFalse(any(entry.get("gate") == "ok" for entry in w.state.prs.values()))
                c.review_list = seq(rev("+1", A), rev("+2", A))
                self.run_cycle(w)
                self.assertEqual(c.calls, [("merge", 7, A)])

    def test_batch_label_merges_at_plus_one_only_in_merge_two(self):
        for merge in (2, True):
            for labels, expected in (
                (("batch",), True),
                (("Batch",), False),
                (("urgent",), False),
                (("batch", "urgent"), False),
                ((), False),
            ):
                with self.subTest(merge=merge, labels=labels):
                    c = FakeClient(reviews=seq(rev("+1", A)), labels=labels)
                    self.run_cycle(self.watcher(c, merge=merge))
                    self.assertEqual(c.calls, [("merge", 7, A)] if expected else [])
        c = FakeClient(reviews=seq(rev("+1", A)), labels=("batch",))
        self.run_cycle(self.watcher(c))  # notify-only remains +2
        self.assertEqual(c.calls, [])
        c = FakeClient(reviews=seq(rev("+1", A)), labels=("batch", "urgent"))
        self.run_cycle(self.watcher(c, merge=1))  # explicit +1 mode is unchanged
        self.assertEqual(c.calls, [("merge", 7, A)])

    def test_batch_merge_rereads_labels_before_write(self):
        c = FakeClient(reviews=seq(rev("+1", A)), labels=("batch",))
        raw = c.raw
        reads = 0
        def pr(number):
            nonlocal reads
            reads += 1
            return raw if reads == 1 else {**raw, "labels": []}
        c.pr = pr
        self.run_cycle(self.watcher(c, merge=2))
        self.assertEqual(reads, 2)
        self.assertEqual(c.calls, [], "batch removal before merge must revoke +1 access")

    def test_no_review_label_blocks_merge_at_every_stage_and_beats_batch_urgent(self):
        for merge in (1, 2):
            for labels in (("no-review",), ("no-review", "batch"), ("no-review", "urgent"),
                           ("no-review", "batch", "urgent")):
                for reviews in (seq(rev("+1", A)), seq(rev("+1", A), rev("+2", A))):
                    with self.subTest(merge=merge, labels=labels, n=len(reviews)):
                        c = FakeClient(reviews=reviews, labels=labels)
                        w = self.watcher(c, merge=merge)
                        self.run_cycle(w)
                        self.assertEqual(c.calls, [])
                        self.assertFalse(any(e.get("gate") for e in w.state.prs.values()))

    def test_no_review_merges_with_approved_plus1(self):
        approval = lambda text="+1", **kw: rev(None, A, state="APPROVED", text=text, **kw)
        for merge in (1, 2):
            for reviews in (seq(approval()), seq(rev("-1", A), approval("+1\r\n\r\nok")),
                            seq(rev("+1", A), approval("")), seq(approval(""), rev("+1", A))):
                with self.subTest(merge=merge, reviews=[r.body for r in reviews]):
                    c = FakeClient(reviews=reviews, labels=("no-review",))
                    c.raw["labels"] = [{"name": "no-review"}]
                    self.run_cycle(self.watcher(c, merge=merge))
                    self.assertEqual(c.calls, [("merge", 7, A)])

    def test_no_review_approval_needs_plus1_trust_head_and_no_later_hold(self):
        approval = lambda text="+1", sha=A, **kw: rev(None, sha, state="APPROVED", text=text, **kw)
        for reviews in (seq(approval("lgtm")), seq(approval("+10")), seq(approval(sha=B)),
                        seq(approval(login="eve")), seq(approval(body("+1", B))),
                        seq(rev(None, A, state="DISMISSED", text="+1")),
                        seq(approval(), rev("-1", A)),
                        seq(approval(), rev(None, A, state="CHANGES_REQUESTED", text="x")),
                        seq(approval(), rev(None, A, text="wait"))):
            with self.subTest(reviews=[(r.state, r.body[:5], r.login) for r in reviews]):
                c = FakeClient(reviews=reviews, labels=("no-review",))
                c.raw["labels"] = [{"name": "no-review"}]
                self.run_cycle(self.watcher(c, merge=1))
                self.assertEqual(c.calls, [])

    def test_no_review_label_is_exact_and_removal_restores_eligibility(self):
        c = FakeClient(reviews=seq(rev("+1", A), rev("+2", A)), labels=("No-Review",))
        self.run_cycle(self.watcher(c, merge=2))
        self.assertEqual(c.calls, [("merge", 7, A)])
        c = FakeClient(reviews=seq(rev("+1", A), rev("+2", A)), labels=("no-review",))
        w = self.watcher(c, merge=2)
        self.run_cycle(w)
        self.assertEqual(c.calls, [])
        c.labels = frozenset()
        c.raw["labels"] = []
        self.run_cycle(w)
        self.assertEqual(c.calls, [("merge", 7, A)])

    def test_no_review_label_added_after_listing_blocks_merge(self):
        c = FakeClient(reviews=seq(rev("+1", A), rev("+2", A)))
        raw = c.raw
        reads = 0
        def pr(number):
            nonlocal reads
            reads += 1
            return raw if reads == 1 else {**raw, "labels": [{"name": "no-review"}]}
        c.pr = pr
        self.run_cycle(self.watcher(c, merge=2))
        self.assertEqual(reads, 2)
        self.assertEqual(c.calls, [])

    def test_no_review_label_added_after_listing_gives_no_ready_state(self):
        for merge in (False, 2):
            with self.subTest(merge=merge):
                c = FakeClient(reviews=seq(rev("+1", A), rev("+2", A)))
                c.raw["labels"] = [{"name": "no-review"}]  # listing had no label; pr() does
                w = self.watcher(c, merge=merge)
                with self.assertLogs("badcat", level="INFO") as logs:
                    logging.getLogger("badcat").info("start")  # assertLogs needs at least one record
                    self.run_cycle(w)
                self.assertFalse(any("ready to merge" in m for m in logs.output))
                self.assertEqual(c.calls, [])
                self.assertFalse(any(e.get("gate") for e in w.state.prs.values()))
                c.raw["labels"] = []
                self.run_cycle(w)
                self.assertEqual(c.calls, [("merge", 7, A)] if merge else [])
                if not merge:
                    self.assertTrue(any(e.get("gate") == "ok" for e in w.state.prs.values()))

    def test_batch_merge_keeps_protocol_and_ci_gates(self):
        cases = (
            (seq(rev("+1", A), rev("-1", A)), None),
            (seq(rev("+1", A), rev(None, A, text="invalid review")), None),
            (seq(rev("+1", B)), None),
            (seq(rev("+1", A, login="other")), None),
            (seq(rev("+1", A)), lambda c: c.runs.clear()),
            (seq(rev("+1", A)), lambda c: c.runs.__setitem__(0, run("CI", conclusion="failure"))),
            (seq(rev("+1", A)), lambda c: c.raw.update(head={"sha": B})),
        )
        for reviews, mutate in cases:
            with self.subTest(reviews=[r.body[:2] for r in reviews], mutate=mutate):
                c = FakeClient(reviews=reviews, labels=("batch",))
                if mutate:
                    mutate(c)
                self.run_cycle(self.watcher(c, merge=2))
                self.assertEqual(c.calls, [])

    def test_merge_level_one_preserves_blockers_and_all_external_gates(self):
        invalid = [
            seq(rev("+2", A)),
            seq(rev("+1", A), rev("-1", A)),
            seq(rev("+1", A), rev(None, A, text="-1 : FAIL\\nHEAD: %s\\n\\nx" % A)),
            seq(rev("+1", A), rev(None, A, text="unresolved review")),
            seq(rev("+1", B)),
            seq(rev("+1", A, login="untrusted")),
            seq(rev("+1", A, commit=B)),
            seq(rev("+1", A, state="APPROVED")),
        ]
        for reviews in invalid:
            with self.subTest(review=[r.body.splitlines()[0] for r in reviews]):
                c = FakeClient(reviews=reviews)
                self.run_cycle(self.watcher(c, merge=1))
                self.assertEqual(c.calls, [])
        for configure in (
            lambda c: c.runs.clear(),
            lambda c: c.runs.__setitem__(0, run("CI", conclusion="failure")),
            lambda c: c.raw.update(mergeable=False, mergeable_state="dirty"),
            lambda c: c.raw.update(mergeable=None),
        ):
            with self.subTest(configure=configure):
                c = FakeClient(reviews=seq(rev("+1", A)))
                configure(c)
                self.run_cycle(self.watcher(c, merge=1))
                self.assertEqual(c.calls, [])

    def test_merge_level_one_rereads_reviews_and_ci_before_the_write(self):
        c = FakeClient(reviews=seq(rev("+1", A)))
        first = list(c.review_list)
        calls = 0
        def reviews(number):
            nonlocal calls
            calls += 1
            return first if calls == 1 else seq(rev("+1", A), rev("-1", A))
        c.reviews = reviews
        self.run_cycle(self.watcher(c, merge=1))
        self.assertGreaterEqual(calls, 2)
        self.assertEqual(c.calls, [], "a fresh blocker on the same HEAD prevents a merge")

        c = FakeClient(reviews=seq(rev("+1", A)))
        ci_calls = iter([[run("CI")], [run("CI", conclusion="failure")]])
        c.check_runs = lambda head: next(ci_calls)
        self.run_cycle(self.watcher(c, merge=1))
        self.assertEqual(c.calls, [], "CI is rechecked after the review gate")

    def test_superseded_blocker_uses_effective_threshold_and_final_read(self):
        for level in (1, 2):
            c = FakeClient(reviews=seq(rev("-1", A), rev("+1", A), rev("+2", A)))
            self.run_cycle(self.watcher(c, merge=level))
            self.assertEqual(c.calls, [("merge", 7, A)])
            c = FakeClient(reviews=seq(rev("+1", A), rev("+2", A), rev("-1", A), rev("+1", A)))
            self.run_cycle(self.watcher(c, merge=level))
            self.assertEqual(c.calls, [("merge", 7, A)] if level == 1 else [])
            c = FakeClient(reviews=seq(rev("-1", A), rev("+1", A), rev("+2", A)))
            initial = c.review_list
            calls = []
            def reviews(n):
                calls.append(n)
                return initial if len(calls) == 1 else seq(*initial, rev("-1", A))
            c.reviews = reviews
            self.run_cycle(self.watcher(c, merge=level))
            self.assertEqual(c.calls, [])

    def test_non_draft_rejection_reported_once(self):
        c = FakeClient()
        c.raw["mergeable_state"] = "clean"
        c.merge_error = "Branch protection (HTTP 405)"
        w = self.watcher(c, merge=True)
        _, out = self.run_cycle(w)
        self.assertTrue(any("merge rejected" in m for m in out))
        with self.assertLogs("badcat", level="DEBUG"):
            logging_marker()
            w.cycle()
            w.cycle()
        self.assertEqual(len(c.calls), 1)  # no repeated requests while unchanged
        c.raw["mergeable_state"] = "has_hooks"  # state change -> one more attempt
        with self.assertLogs("badcat", level="DEBUG"):
            logging_marker()
            w.cycle()
        self.assertEqual(len(c.calls), 2)

    def test_draft_is_never_merged_until_ready(self):
        c = FakeClient(draft=True)
        c.raw["mergeable_state"] = "draft"
        w = self.watcher(c, merge=True)
        self.run_cycle(w)
        w.cycle()
        self.assertEqual(c.calls, [])  # no merge request for a draft
        c.raw["draft"] = False  # marked ready for review
        c.raw["mergeable_state"] = "clean"
        w.cycle()
        self.assertEqual(len(c.calls), 1)

    def test_non_ready_never_merges(self):
        cases = {
            "plus2_only": seq(rev("+2", A)),
            "plus1_only": seq(rev("+1", A)),
            "blocked": seq(rev("+1", A), rev("+2", A), rev("-1", A)),
            "old_head": seq(rev("+1", B), rev("+2", B)),
            "untrusted": seq(rev("+1", A, login="eve"), rev("+2", A, login="eve")),
            "invalid": seq(rev("+1", A), rev(None, A, text="-1 : FAIL\nHEAD: %s\n\nx" % A), rev("+2", A)),
        }
        for name, reviews in cases.items():
            with self.subTest(name):
                c = FakeClient(reviews=reviews)
                self.run_cycle(self.watcher(c, merge=True))
                self.assertEqual(c.calls, [])

    def test_ci_and_mergeability_gates_fail_closed(self):
        def run(mutate):
            c = FakeClient()
            mutate(c)
            self.run_cycle(self.watcher(c, merge=True))
            return c.calls

        pending = lambda c: c.runs.__setitem__(0, {**c.runs[0], "status": "in_progress", "conclusion": None})
        failed = lambda c: c.runs.__setitem__(0, {**c.runs[0], "conclusion": "failure"})
        stale = lambda c: c.runs.__setitem__(0, {**c.runs[0], "head_sha": B})
        skipped = lambda c: c.runs.__setitem__(0, {**c.runs[0], "conclusion": "skipped"})
        missing = lambda c: c.runs.clear()
        bad_status = lambda c: c.status.update(state="failure", total_count=1)
        unknown = lambda c: c.raw.update(mergeable=None)
        conflict = lambda c: c.raw.update(mergeable=False, mergeable_state="dirty")
        blocked = lambda c: c.raw.update(mergeable_state="blocked")
        moved = lambda c: c.raw.update(head={"sha": B})
        for name, fn in dict(pending=pending, failed=failed, stale=stale, skipped=skipped,
                             missing=missing, bad_status=bad_status, unknown=unknown,
                             conflict=conflict, blocked=blocked, moved=moved).items():
            with self.subTest(name):
                self.assertEqual(run(fn), [])

    def test_head_race_merge_rejection_is_logged_and_watching_continues(self):
        c = FakeClient()
        c.merge_error = "Head branch was modified (HTTP 409)"
        w = self.watcher(c, merge=True)
        _, out = self.run_cycle(w)
        self.assertTrue(any("merge rejected" in m for m in out))
        self.assertIn("7", w.state.prs)

    def test_timeout_after_merge_is_not_a_failure_or_retry(self):
        c = FakeClient()
        c.merge_error = "timed out"
        orig = c.merge
        def merge_then_fail(n, sha):
            c.raw["merged"] = True
            orig(n, sha)
        c.merge = merge_then_fail
        w = self.watcher(c, merge=True)
        _, out = self.run_cycle(w)
        self.assertEqual(len(c.calls), 1)
        self.assertTrue(any("merged" in m for m in out))
        self.assertNotIn("7", w.state.prs)

    def test_transient_merge_failure_retries_same_head_on_next_poll(self):
        c = FakeClient()
        c.merge_error = TransientGhError("gh: Server Error (HTTP 502)")
        w = self.watcher(c, merge=True)
        with self.assertLogs("badcat", level="DEBUG") as cm:
            logging_marker()
            d1 = w.cycle()
            d2 = w.cycle()  # still failing: retried, but logged once
        warnings = [m for m in cm.output if "WARNING" in m]
        self.assertEqual(len(warnings), 1)
        self.assertIn("merge failed temporarily, will re-verify and retry", warnings[0])
        self.assertIn("HTTP 502", warnings[0])
        self.assertNotIn("merge rejected", warnings[0])
        self.assertGreaterEqual(d1, cli.POLL_INTERVAL)
        self.assertGreaterEqual(d2, d1)
        self.assertEqual(len(c.calls), 2)
        self.assertEqual(w.rejected, {})
        c.merge_error = None  # GitHub recovers; same PR, HEAD, labels and state
        _, out = self.run_cycle(w)
        self.assertEqual(c.calls, [("merge", 7, A)] * 3)
        self.assertTrue(any("merged (squash" in m for m in out))
        self.assertNotIn("7", w.state.prs)
        self.assertEqual(w.errors, 0)
        self.run_cycle(w)
        self.assertEqual(len(c.calls), 3)  # merged once, never again

    def test_transient_failure_after_github_merged_is_success_without_duplicate(self):
        c = FakeClient()
        def merged_but_502(n, sha):
            c.calls.append(("merge", n, sha))
            c.raw["merged"] = True
            raise TransientGhError("gh: Server Error (HTTP 502)")
        c.merge = merged_but_502
        w = self.watcher(c, merge=True)
        _, out = self.run_cycle(w)
        self.assertTrue(any("PR #7: merged" in m for m in out))
        self.assertFalse(any("WARNING" in m for m in out))
        self.assertNotIn("7", w.state.prs)
        self.run_cycle(w)
        self.assertEqual(len(c.calls), 1)

    def test_retry_after_transient_failure_rechecks_every_gate(self):
        def blocker(c):
            c.review_list = seq(rev("+1", A), rev("+2", A), rev("-1", A))
        def no_review(c):
            c.raw["labels"] = [{"name": "no-review"}]
        def ci_failure(c):
            c.runs[0] = {**c.runs[0], "conclusion": "failure"}
        def head_moved(c):
            c.raw["head"] = {"sha": B}
        def closed(c):
            c.raw["state"] = "closed"
        def merged_elsewhere(c):
            c.raw["merged"] = True
            c.open = False
        def not_mergeable(c):
            c.raw.update(mergeable=False, mergeable_state="dirty")
        for change in (blocker, no_review, ci_failure, head_moved, closed, merged_elsewhere,
                       not_mergeable):
            with self.subTest(change.__name__):
                c = FakeClient()
                c.merge_error = TransientGhError("gh: Server Error (HTTP 502)")
                w = self.watcher(c, merge=True)
                with self.assertLogs("badcat", level="WARNING"):
                    w.cycle()
                c.merge_error = None
                change(c)
                self.run_cycle(w)
                self.assertEqual(len(c.calls), 1)

    def test_transient_failure_on_one_pr_does_not_stop_others(self):
        c = FakeClient()
        c.open_prs = lambda: [OpenPR(7, A, False, "u", "t"), OpenPR(8, A, False, "u", "t")]
        merged = []
        def merge(n, sha):
            c.calls.append(("merge", n, sha))
            if n == 7:
                raise TransientGhError("gh: Server Error (HTTP 502)")
            merged.append(n)
        c.merge = merge
        w = self.watcher(c, merge=True)
        _, out = self.run_cycle(w)
        self.assertEqual(merged, [8])
        self.assertTrue(any("PR #8: merged" in m for m in out))
        self.assertTrue(any("PR #7: merge failed temporarily" in m for m in out))

    def test_first_sight_records_history_then_announces_new_reviews_by_first_line(self):
        first = seq(rev("+1", A))
        c = FakeClient(reviews=first)
        w = self.watcher(c)
        _, out1 = self.run_cycle(w)
        self.assertTrue(any("new (aaaaaaa)" in m for m in out1))
        self.assertFalse(any("+1" in m for m in out1))  # history is not replayed
        c.review_list = first + [
            Review(900, "me", "COMMENTED", body("+2", A), A, "2026-01-02T00:00:00Z")]
        _, out2 = self.run_cycle(w)
        self.assertEqual([m for m in out2 if "dummy" not in m and "ready" not in m],
                         ["INFO:badcat:PR #7: +2"])
        _, out3 = self.run_cycle(w)
        self.assertFalse(any("PR #7: +2" in m for m in out3))  # once only

    def test_nonconforming_reviews_print_literal_first_line_without_labels(self):
        c = FakeClient(reviews=[])
        w = self.watcher(c)
        self.run_cycle(w)
        extra = [
            Review(1, "me", "COMMENTED", f"-1 : FAIL (blocker found)\nHEAD: {A}\n\nx", A, "2026-01-01T00:00:01Z"),
            Review(2, "me", "CHANGES_REQUESTED", "## 1차 리뷰 — 변경 요청\n\n상세", A, "2026-01-01T00:00:02Z"),
            Review(3, "me", "COMMENTED", "", A, "2026-01-01T00:00:03Z"),
            Review(4, "me", "COMMENTED", "+1\r\nHEAD: x\r\n", A, "2026-01-01T00:00:04Z"),
        ]
        c.review_list = extra
        _, out = self.run_cycle(w)
        lines = [m for m in out if "dummy" not in m]
        self.assertEqual(lines, [
            "INFO:badcat:PR #7: -1 : FAIL (blocker found)",
            "INFO:badcat:PR #7: ## 1차 리뷰 — 변경 요청",
            "INFO:badcat:PR #7: ",
            "INFO:badcat:PR #7: +1",
        ])
        self.assertFalse(any("INVALID" in m.upper() for m in lines))
        self.assertEqual(c.calls, [])

    def test_reviews_after_the_passes_hold_the_merge_but_print_their_first_line(self):
        later = {
            "COMMENTED": ("COMMENTED", "## 1차 리뷰 — 변경 요청\n\n상세"),
            "CHANGES_REQUESTED": ("CHANGES_REQUESTED", "## 1차 리뷰 — 변경 요청\n\n상세"),
            "empty": ("COMMENTED", ""),
            "marker_as_changes_requested": ("CHANGES_REQUESTED", body("+2", A)),
        }
        for name, (state, text) in later.items():
            with self.subTest(name):
                passes = seq(rev("+1", A), rev("+2", A))
                last = Review(950, "me", state, text, A, "2026-01-03T00:00:00Z")
                c = FakeClient(reviews=passes)
                w = self.watcher(c, merge=True)
                c.open = True
                # first sight records history; the late review is then announced and holds the PR
                with self.assertLogs("badcat", level="DEBUG"):
                    logging_marker()
                    w.state.set(7, {"head": A, "reviews": [r.id for r in passes], "note": "", "gate": "ok"})
                c.review_list = passes + [last]
                _, out = self.run_cycle(w)
                self.assertEqual(c.calls, [])
                first = text.split("\n")[0]
                self.assertIn(f"INFO:badcat:PR #7: {first}", out)
                self.assertFalse(any("INVALID" in m.upper() for m in out))

    def test_approval_and_earlier_comment_do_not_hold(self):
        c = FakeClient(reviews=seq(rev(None, A, text="context for reviewers"), rev("+1", A),
                                   rev("+2", A), rev(None, A, state="APPROVED", text="ok")))
        self.run_cycle(self.watcher(c, merge=True))
        self.assertEqual(len(c.calls), 1)

    def test_merge_needs_no_required_check_option(self):
        cli.Watcher("o/r", FakeClient(), cli.NotifyState(self.dir / "x.json"), ME, merge=True)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["o/r", "--merge", "--required-check", "x"])

    def blocked_by(self, mutate):
        c = FakeClient()
        mutate(c)
        _, out = self.run_cycle(self.watcher(c, merge=True))
        self.assertEqual(c.calls, [])
        return out

    def test_any_actions_check_name_with_success_is_eligible(self):
        for name in ("Validate and test Typewriter", "unittest (3.9)", "build"):
            with self.subTest(name):
                c = FakeClient()
                c.runs = [run(name), run("unittest (3.12)", id=2)]
                self.run_cycle(self.watcher(c, merge=True))
                self.assertEqual(c.calls, [("merge", 7, A)])

    def test_no_or_unproven_ci_never_merges(self):
        self.blocked_by(lambda c: c.runs.clear())
        self.blocked_by(lambda c: c.runs.__setitem__(slice(None), [run("test", conclusion="skipped")]))
        # a green check from another app, or a green commit status, is not proof CI executed
        self.blocked_by(lambda c: c.runs.__setitem__(slice(None), [run("lint", app="other-ci")]))
        self.blocked_by(lambda c: (c.runs.clear(), c.status.update(state="success", total_count=1)))

    def test_multiple_checks_all_must_pass(self):
        for bad in (dict(conclusion="failure"), dict(conclusion="cancelled"),
                    dict(conclusion="timed_out"), dict(conclusion="action_required"),
                    dict(status="in_progress", conclusion=None), dict(head=B)):
            with self.subTest(bad):
                self.blocked_by(lambda c: c.runs.append(run("other", id=2, **bad)))
        c = FakeClient()
        c.runs.append(run("lint", id=2, conclusion="skipped"))
        c.runs.append(run("ext", id=3, app="other-ci"))
        self.run_cycle(self.watcher(c, merge=True))
        self.assertEqual(len(c.calls), 1)

    def test_workflow_runs_gate_even_without_check_runs_for_them(self):
        for bad in (dict(conclusion="action_required"), dict(status="queued", conclusion=None),
                    dict(conclusion="failure"), dict(head=B)):
            with self.subTest(bad):
                self.blocked_by(lambda c: c.workflows.append(run("CI", id=9, **bad)))
        c = FakeClient()
        c.workflows.append(run("CI", id=9))
        self.run_cycle(self.watcher(c, merge=True))
        self.assertEqual(len(c.calls), 1)

    def test_ci_read_error_blocks_and_rerun_recovers(self):
        c = FakeClient()
        c.fail["workflow_runs"] = "HTTP 502"
        w = self.watcher(c, merge=True)
        delay, out = self.run_cycle(w)
        self.assertEqual((c.calls, w.errors), ([], 1))
        del c.fail["workflow_runs"]
        c.runs[0] = run("test", conclusion="failure")
        self.run_cycle(w)
        self.assertEqual(c.calls, [])
        c.runs[0] = run("test")  # re-run succeeded on the same HEAD
        self.run_cycle(w)
        self.assertEqual(c.calls, [("merge", 7, A)])

    def test_ci_is_reread_immediately_before_merge(self):
        c = FakeClient()
        w = self.watcher(c, merge=True)
        calls = iter([[run("test")], [run("test", conclusion="failure")]])
        c.check_runs = lambda sha: next(calls)
        self.run_cycle(w)
        self.assertEqual(c.calls, [])

    def test_branch_protection_refusal_is_reported_once(self):
        c = FakeClient()
        c.merge_error = "Required status check is expected (HTTP 405)"
        w = self.watcher(c, merge=True)
        _, out = self.run_cycle(w)
        self.assertTrue(any("merge rejected" in m for m in out))
        with self.assertLogs("badcat", level="DEBUG"):
            logging_marker()
            w.cycle()
        self.assertEqual(len(c.calls), 1)

    def test_changes_requested_never_counts_toward_merge(self):
        c = FakeClient(reviews=seq(rev("+1", A), rev("+2", A, state="CHANGES_REQUESTED")))
        self.run_cycle(self.watcher(c, merge=True))
        self.assertEqual(c.calls, [])

    def test_new_head_reported_and_old_reviews_not_replayed(self):
        c = FakeClient(reviews=seq(rev("+1", A)))
        w = self.watcher(c)
        self.run_cycle(w)
        c.head, c.raw["head"] = B, {"sha": B}
        _, out = self.run_cycle(w)
        self.assertTrue(any("new HEAD (bbbbbbb)" in m for m in out))
        self.assertFalse(any("PR #7: +1" in m for m in out))

    def test_restart_does_not_repeat_notifications(self):
        first = seq(rev("+1", A))
        c = FakeClient(reviews=first)
        self.run_cycle(self.watcher(c))
        c.review_list = first + [Review(901, "me", "COMMENTED", body("+2", A), A, "2026-01-02T00:00:00Z")]
        self.run_cycle(self.watcher(c))
        _, out = self.run_cycle(self.watcher(c))  # a third process: nothing new
        self.assertFalse(any("PR #7: +" in m or "new" in m for m in out))

    def test_api_errors_backoff_dedupe_and_recover(self):
        c = FakeClient()
        c.fail["open_prs"] = "HTTP 403 forbidden"
        w = self.watcher(c)
        with self.assertLogs("badcat", level="WARNING") as cm:
            d1 = w.cycle()
            d2 = w.cycle()
        self.assertEqual(len(cm.output), 1)  # same error reported once
        self.assertGreater(d2, d1 - 1)
        self.assertEqual(c.calls, [])
        del c.fail["open_prs"]
        _, _ = self.run_cycle(w)
        self.assertEqual(w.errors, 0)
        c.fail["reviews"] = "timed out"
        with self.assertLogs("badcat", level="WARNING"):
            self.assertGreater(w.cycle(), cli.POLL_INTERVAL - 1)
        self.assertEqual(c.calls, [])

    def test_closed_or_merged_elsewhere_is_idempotent(self):
        c = FakeClient(reviews=seq(rev("+1", A)))
        w = self.watcher(c)
        self.run_cycle(w)
        c.open, c.raw["merged"] = False, True
        _, out = self.run_cycle(w)
        self.assertTrue(any("PR #7: merged" in m for m in out))
        self.assertEqual(w.state.prs, {})

    def test_corrupt_or_incompatible_state_is_ignored(self):
        for text in ("{not json", json.dumps({"version": 99, "prs": {}}), "[]"):
            p = self.dir / "s.json"
            p.write_text(text)
            with self.assertLogs("badcat", level="WARNING"):
                self.assertEqual(cli.NotifyState(p).prs, {})


NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def stamp(seconds_ago):
    return (NOW - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def startup(age=3600, attempt=1, head=A, conclusion="startup_failure", status="completed", id=9):
    return {**run("CI", head, conclusion, status, id=id), "run_attempt": attempt,
            "updated_at": stamp(age)}


class RerunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.clock = NOW

    def watcher(self, client, merge=True):
        return cli.Watcher("o/r", client, cli.NotifyState(self.dir / "s.json"), ME, merge,
                           now=lambda: self.clock)

    def cycle(self, w):
        with self.assertLogs("badcat", level="DEBUG") as cm:
            logging_marker()
            w.cycle()
        return [m for m in cm.output if "dummy" not in m]

    def reruns(self, *workflows, merge=True, **kwargs):
        c = FakeClient(**kwargs)
        c.workflows = list(workflows)
        self.cycle(self.watcher(c, merge))
        return c.calls

    def test_startup_failure_is_rerun_once_and_logged(self):
        for state in ("clean", "unstable"):
            with self.subTest(state):
                c = FakeClient()
                c.raw["mergeable_state"] = state
                c.workflows = [startup(attempt=3)]
                out = self.cycle(self.watcher(c))
                self.assertEqual(c.calls, [("rerun", 9)])
                self.assertIn("INFO:badcat:PR #7: re-running workflow CI "
                              "(startup_failure, attempt 4)", out)

    def test_notify_only_never_reruns(self):
        self.assertEqual(self.reruns(startup(), merge=False), [])

    def test_unreviewed_pr_is_not_rerun(self):
        self.assertEqual(self.reruns(startup(), reviews=seq(rev("+1", A))
                                     + [rev("-1", A, at="2026-01-02T00:00:00Z")]), [])
        self.assertEqual(self.reruns(startup(), reviews=[]), [])

    def test_only_completed_startup_failure_of_this_head_is_rerun(self):
        for bad in (dict(conclusion="failure"), dict(conclusion="cancelled"),
                    dict(conclusion="timed_out"), dict(head=B),
                    dict(status="in_progress")):
            with self.subTest(bad):
                self.assertEqual(self.reruns(startup(**bad)), [])

    def test_closed_or_moved_pr_is_not_rerun(self):
        for change in (dict(state="closed"), dict(merged=True), dict(head={"sha": B})):
            with self.subTest(change):
                c = FakeClient()
                c.raw.update(change)
                c.workflows = [startup()]
                self.cycle(self.watcher(c))
                self.assertEqual(c.calls, [])

    def test_no_rerun_while_stopping(self):
        c = FakeClient()
        c.workflows = [startup()]
        w = self.watcher(c)
        w.stop = threading.Event()
        w.stop.set()
        self.cycle(w)
        self.assertEqual(c.calls, [])

    def test_backoff_doubles_and_caps_at_thirty_minutes(self):
        self.assertEqual([cli.rerun_delay(n) for n in (1, 2, 3, 5, 6, 1000)],
                         [60, 120, 240, 960, 1800, 1800])
        for attempt, age, expected in ((1, 59, False), (1, 61, True), (2, 119, False),
                                       (2, 121, True), (10, 1799, False), (10, 1801, True),
                                       (500, 1801, True)):
            with self.subTest(attempt=attempt, age=age):
                calls = self.reruns(startup(age=age, attempt=attempt))
                self.assertEqual(calls, [("rerun", 9)] if expected else [])

    def test_missing_or_bad_completion_time_waits_thirty_minutes(self):
        for value in (None, "yesterday", "2026-01-01T00:00:00"):
            with self.subTest(value=value):
                self.clock = NOW
                c = FakeClient()
                c.workflows = [{**startup(), "updated_at": value}]
                w = self.watcher(c)
                self.cycle(w)
                self.clock = NOW + timedelta(seconds=1799)
                self.cycle(w)
                self.assertEqual(c.calls, [])
                self.clock = NOW + timedelta(seconds=1800)
                self.cycle(w)
                self.assertEqual(c.calls, [("rerun", 9)])

    def test_refused_rerun_warns_once_and_retries_after_thirty_minutes(self):
        c = FakeClient()
        c.workflows = [startup()]
        c.rerun_error = misscat.GhError("cannot be rerun (HTTP 403)")
        w = self.watcher(c)
        out = self.cycle(w)
        self.assertEqual(len([m for m in out if "refused" in m]), 1)
        self.assertEqual(w.errors, 0)
        self.clock = NOW + timedelta(seconds=1799)
        self.cycle(w)
        self.assertEqual(len(c.calls), 1)
        for n in (1, 2):  # never gives up, never repeats the same warning
            self.clock = NOW + timedelta(seconds=1800 * n)
            out = self.cycle(w)
            self.assertEqual(len(c.calls), n + 1)
            self.assertFalse(any("refused" in m for m in out))

    def test_transient_rerun_failure_raises_and_retries_next_cycle(self):
        c = FakeClient()
        c.workflows = [startup()]
        c.rerun_error = TransientGhError("gh: Server Error (HTTP 502)")
        w = self.watcher(c)
        out = self.cycle(w)
        self.assertTrue(any("PR #7: workflow rerun failed temporarily" in m for m in out))
        self.assertEqual((w.errors, w.rerun_refused), (1, {}))
        c.rerun_error = None
        self.cycle(w)
        self.assertEqual(c.calls, [("rerun", 9)] * 2)
        self.assertEqual(w.errors, 0)


def logging_marker():
    import logging
    logging.getLogger("badcat").info("dummy")


class LockAndIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.root = root
        for mod, name, value in ((cli, "LOCK_ROOT", root / "badlocks"), (cli, "CONFIG_DIR", root / "badconf"),
                                 (misscat, "LOCK_ROOT", root / "misslocks"),
                                 (misscat, "CONFIG_DIR", root / "missconf")):
            p = mock.patch.object(mod, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_two_badcats_conflict_but_misscat_runs_alongside(self):
        with cli.merger_lock("o/r"):
            with self.assertRaises(cli.BadCatError):
                with cli.merger_lock("o/r"):
                    pass
            with misscat.repository_lock("o/r"):  # concurrent MissCat on the same repo
                pass
            with cli.merger_lock("o/other"):
                pass
        with cli.merger_lock("o/r"):  # released after exit, file may remain
            pass

    def test_state_and_lock_paths_are_separate_from_misscat(self):
        self.assertNotEqual(cli.state_path("o/r").parent, misscat.state_path("o/r").parent)
        with cli.merger_lock("o/r"):
            cli.NotifyState(cli.state_path("o/r")).set(1, {"head": A})
        self.assertFalse((self.root / "missconf").exists())
        self.assertFalse((self.root / "misslocks").exists())

    def test_cli_repo_errors_exit_2_without_side_effects(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["bad repo"]), 2)
        self.assertFalse((self.root / "badlocks").exists())

    def test_main_default_is_notify_only_and_uses_viewer_as_trusted(self):
        seen = {}
        class W:
            def __init__(self, repo, client, state, trusted, merge):
                seen.update(trusted=trusted, merge=merge)
            def run_forever(self):
                pass
        with mock.patch.object(cli, "Watcher", W), \
             mock.patch.object(cli.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(cli.GhClient, "viewer", return_value="Luna"):
            self.assertEqual(cli.main(["o/r"]), 0)
            self.assertEqual(seen, {"trusted": frozenset({"luna"}), "merge": None})
            self.assertEqual(cli.main(["o/r", "--merge", "--trusted-reviewer", "A"]), 0)
            self.assertEqual(seen, {"trusted": frozenset({"a"}), "merge": 1})
            self.assertEqual(cli.main(["o/r", "--merge=1"]), 0)
            self.assertEqual(seen, {"trusted": frozenset({"luna"}), "merge": 1})
            self.assertEqual(cli.main(["o/r", "--merge=2"]), 0)
            self.assertEqual(seen, {"trusted": frozenset({"luna"}), "merge": 2})

    def test_merge_level_rejects_invalid_values(self):
        for value in ("--merge=0", "--merge=3", "--merge=foo"):
            with self.subTest(value=value):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                    cli.main(["o/r", value])
                self.assertEqual(cm.exception.code, 2)


class GhClientTests(unittest.TestCase):
    def test_open_prs_carries_exact_labels(self):
        client = GhClient("o/r")
        data = {"number": 4, "head": {"sha": A}, "draft": False,
                "html_url": "u", "title": "t", "labels": [{"name": "batch"}, {"name": "urgent"}]}
        with mock.patch.object(client, "_pages", return_value=[data]):
            self.assertEqual(client.open_prs()[0].labels, frozenset({"batch", "urgent"}))
        with mock.patch.object(client, "_pages", return_value=[{**data, "labels": []}]):
            self.assertEqual(client.open_prs()[0].labels, frozenset())

    def test_merge_request_is_squash_with_sha_guard(self):
        client = GhClient("o/r")
        done = subprocess.CompletedProcess([], 0, "HTTP/2.0 200 OK\n\n{}", "")
        with mock.patch("badcat.github.subprocess.run", return_value=done) as run_:
            client.merge(3, A)
        cmd = run_.call_args.args[0]
        self.assertEqual(cmd[:3], ["gh", "api", "--include"])
        self.assertEqual(cmd[-1], "repos/o/r/pulls/3/merge")
        for arg in ("PUT", "merge_method=squash", f"sha={A}"):
            self.assertIn(arg, cmd)

    def test_merge_failures_are_classified_by_http_status_not_message(self):
        def fail(stdout, code=1, stderr="gh: whatever (HTTP 999)"):
            return subprocess.CompletedProcess([], code, stdout, stderr)
        head = lambda status, *headers: "\n".join(
            [f"HTTP/2.0 {status} X", "Content-Type: application/json", *headers, "", "{}"])
        cases = {
            "502": (fail(head(502)), True),
            "503 http1.1": (fail(head(503).replace("HTTP/2.0", "HTTP/1.1")), True),
            "429": (fail(head(429)), True),
            "403 rate limit": (fail(head(403, "X-Ratelimit-Remaining: 0")), True),
            "403 secondary limit": (fail(head(403, "Retry-After: 60")), True),
            "no response (connection reset)": (fail("", stderr="read: connection reset by peer"), True),
            "403 forbidden": (fail(head(403, "X-Ratelimit-Remaining: 4000")), False),
            "405 draft/protection": (fail(head(405)), False),
            "409 stale sha": (fail(head(409)), False),
            "422": (fail(head(422)), False),
            "auth required (exit 4)": (fail("", code=4), False),
        }
        for name, (proc, transient) in cases.items():
            with self.subTest(name):
                client = GhClient("o/r")
                with mock.patch("badcat.github.subprocess.run", return_value=proc):
                    with self.assertRaises(misscat.GhError) as cm:
                        client.merge(3, A)
                self.assertEqual(isinstance(cm.exception, TransientGhError), transient)
        sp = sys.modules["badcat.github"].subprocess
        with mock.patch("badcat.github.subprocess.run", side_effect=sp.TimeoutExpired("gh", 1)):
            with self.assertRaises(TransientGhError):
                GhClient("o/r").merge(3, A)
        with mock.patch("badcat.github.subprocess.run", side_effect=FileNotFoundError("gh")):
            with self.assertRaises(misscat.GhError) as cm:
                GhClient("o/r").merge(3, A)
            self.assertNotIsInstance(cm.exception, TransientGhError)

    def test_rerun_request_posts_and_classifies_failures(self):
        client = GhClient("o/r")
        done = subprocess.CompletedProcess([], 0, "HTTP/2.0 201 Created\n\n{}", "")
        with mock.patch("badcat.github.subprocess.run", return_value=done) as run_:
            client.rerun_workflow(9)
        self.assertEqual(run_.call_args.args[0], ["gh", "api", "--include", "-X", "POST",
                                                  "repos/o/r/actions/runs/9/rerun"])
        for status, transient in ((502, True), (403, False)):
            proc = subprocess.CompletedProcess([], 1, f"HTTP/2.0 {status} X\n\n{{}}", "")
            with self.subTest(status), mock.patch("badcat.github.subprocess.run", return_value=proc):
                with self.assertRaises(misscat.GhError) as cm:
                    client.rerun_workflow(9)
                self.assertEqual(isinstance(cm.exception, TransientGhError), transient)

    def test_timeout_and_nonzero_become_gherror(self):
        client = GhClient("o/r")
        with mock.patch.object(sys.modules["badcat.github"].subprocess, "run",
                               side_effect=sys.modules["badcat.github"].subprocess.TimeoutExpired("gh", 1)):
            with self.assertRaises(misscat.GhError):
                client.pr(1)

    def test_pagination_fails_closed_on_truncation(self):
        client = GhClient("o/r")
        with mock.patch.object(client, "_api", return_value=[{}] * 100), \
             mock.patch("badcat.github.MAX_PAGES", 2):
            with self.assertRaises(misscat.GhError):
                client._pages("x")


class PackagingTests(unittest.TestCase):
    def test_wheel_contains_badcat_and_entry_points(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as out:
            proc = subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation",
                                   "-q", "-w", out, str(root)], capture_output=True, text=True)
            if proc.returncode != 0:
                self.skipTest(f"cannot build wheel offline: {proc.stderr[-200:]}")
            wheel = next(Path(out).glob("misscat-*.whl"))
            with zipfile.ZipFile(wheel) as z:
                names = z.namelist()
                self.assertIn("badcat/cli.py", names)
                self.assertIn("badcat/protocol.py", names)
                eps = z.read(next(n for n in names if n.endswith("entry_points.txt"))).decode()
            self.assertIn("badcat = badcat.cli:main", eps)
            self.assertIn("misscat = misscat:main", eps)


class LabelTests(unittest.TestCase):
    def columns(self, color):
        repos = ["n/typewriter", "n/three-kingdoms-gis", "n/x"]
        cols = []
        for repo, prefix in cli.repo_labels(repos, color).items():
            line = cli.ANSI_RE.sub("", f"15:56:08 INFO {prefix}PR #1: new")
            cols.append(line.index("PR #"))
        return cols

    def test_pr_column_is_aligned_with_and_without_color(self):
        for color in (False, True):
            with self.subTest(color=color):
                self.assertEqual(len(set(self.columns(color))), 1)
        plain = cli.repo_labels(["n/typewriter", "n/three-kingdoms-gis"])
        self.assertEqual(plain["n/typewriter"], "[typewriter]" + " " * 9)
        self.assertEqual(plain["n/three-kingdoms-gis"], "[three-kingdoms-gis] ")

    def test_default_color_is_blue_on_the_label_only(self):
        repos = ["n/typewriter", "n/three-kingdoms-gis"]
        labels = cli.repo_labels(repos, True)
        self.assertEqual(labels["n/typewriter"], "\x1b[34m[typewriter]\x1b[0m" + " " * 9)
        self.assertEqual(labels["n/three-kingdoms-gis"], "\x1b[34m[three-kingdoms-gis]\x1b[0m ")
        self.assertNotIn("\x1b", cli.repo_labels(["n/typewriter"], False)["n/typewriter"])

    def test_override_colors_only_that_repo_and_keeps_alignment(self):
        repos = ["n/typewriter", "n/three-kingdoms-gis", "n/x"]
        ov = {"n/typewriter": "green", "n/x": "bright-red"}
        labels = cli.repo_labels(repos, True, ov)
        self.assertTrue(labels["n/typewriter"].startswith("\x1b[32m[typewriter]\x1b[0m"))
        self.assertTrue(labels["n/three-kingdoms-gis"].startswith("\x1b[34m["))
        self.assertTrue(labels["n/x"].startswith("\x1b[91m[x]\x1b[0m"))
        cols = {cli.ANSI_RE.sub("", f"t I {p}PR #1").index("PR #") for p in labels.values()}
        self.assertEqual(len(cols), 1)
        plain = cli.repo_labels(repos, False, ov)
        self.assertNotIn("\x1b", "".join(plain.values()))

    def test_split_color(self):
        self.assertEqual(cli.split_color("o/r"), ("o/r", None))
        self.assertEqual(cli.split_color("o/r:green"), ("o/r", "green"))
        self.assertEqual(cli.split_color("~/x:bright-cyan"), ("~/x", "bright-cyan"))
        with self.assertRaises(cli.BadCatError) as ctx:
            cli.split_color("o/r:purple")
        self.assertIn("bright-white", str(ctx.exception))
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "a:green"
            d.mkdir()
            self.assertEqual(cli.split_color(str(d)), (str(d), None))

    def test_name_collision_uses_owner_repo_for_those_only(self):
        labels = cli.repo_labels(["a/x", "b/x", "c/y"])
        self.assertEqual(labels["a/x"], "[a/x] ")
        self.assertEqual(labels["b/x"], "[b/x] ")
        self.assertEqual(labels["c/y"], "[y]   ")

    def test_color_needs_tty_and_no_no_color(self):
        with mock.patch.object(cli.sys.stderr, "isatty", create=True, return_value=True), \
             mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NO_COLOR", None)
            self.assertTrue(cli.color_enabled())
            os.environ["NO_COLOR"] = "1"
            self.assertFalse(cli.color_enabled())
        with mock.patch.object(cli.sys.stderr, "isatty", create=True, return_value=False):
            os.environ.pop("NO_COLOR", None)
            self.assertFalse(cli.color_enabled())


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class ResolveTargetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name, origin in (("one", "https://github.com/Me/One.git"), ("two", "git@github.com:me/two.git")):
            d = self.root / name
            d.mkdir()
            _git(d, "init", "-q")
            _git(d, "remote", "add", "origin", origin)

    def test_paths_resolve_without_changing_cwd(self):
        cwd = os.getcwd()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.resolve_target(str(self.root / "one")), "me/one")
            os.chdir(self.root)
            try:
                self.assertEqual(cli.resolve_target("./two"), "me/two")
            finally:
                os.chdir(cwd)
            self.assertEqual(cli.resolve_target("Me/One"), "me/one")
        self.assertEqual(os.getcwd(), cwd)
        self.assertIn("resolved", out.getvalue())

    def test_main_dedups_and_single_result_uses_single_path(self):
        seen = {}
        class W:
            def __init__(self, repo, client, state, trusted, merge):
                seen["repo"] = repo
            def run_forever(self):
                pass
        with mock.patch.object(cli, "Watcher", W), mock.patch.object(cli, "watch_many") as many, \
             mock.patch.object(cli.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(cli.GhClient, "viewer", return_value="me"), \
             mock.patch.object(cli, "LOCK_ROOT", self.root / "locks"), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([str(self.root / "one"), "ME/ONE", "me/one"]), 0)
            many.assert_not_called()
            self.assertEqual(seen["repo"], "me/one")
            many.return_value = 0
            cli.main([str(self.root / "one"), "me/two", "me/one", "ME/TWO", "--merge"])
            many.assert_called_once_with(["me/one", "me/two"], 1, [], {})

    def test_colors_are_collected_per_repository(self):
        with mock.patch.object(cli, "watch_many", return_value=0) as many, \
             mock.patch.object(cli.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(cli, "LOCK_ROOT", self.root / "locks"), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([f"{self.root / 'one'}:green", "ME/ONE", "me/two"]), 0)
            many.assert_called_once_with(["me/one", "me/two"], None, [], {"me/one": "green"})
            many.reset_mock()
            cli.main(["me/a:red", "me/a:red", "me/b"])
            many.assert_called_once_with(["me/a", "me/b"], None, [], {"me/a": "red"})

    def test_bad_or_conflicting_colors_exit_2_before_any_lock(self):
        for argv in (["o/r:purple", "o/s"], ["o/r:green", "o/r:red", "o/s"], ["o/r:purple"]):
            with self.subTest(argv=argv), \
                 mock.patch.object(cli, "LOCK_ROOT", self.root / "locks"), \
                 contextlib.redirect_stdout(io.StringIO()), \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.main(argv), 2)
                self.assertTrue("unknown color" in err.getvalue()
                                or "conflicting colors" in err.getvalue())
        self.assertFalse((self.root / "locks").exists())

    def test_directory_with_colon_is_a_path(self):
        d = self.root / "we:ird"
        d.mkdir()
        _git(d, "init", "-q")
        _git(d, "remote", "add", "origin", "https://github.com/me/weird.git")
        with contextlib.redirect_stdout(io.StringIO()):
            target, color = cli.split_color(str(d))
            self.assertEqual((target, color), (str(d), None))
            self.assertEqual(cli.resolve_target(target), "me/weird")

    def test_bad_path_exits_2_before_any_lock(self):
        plain = self.root / "plain"
        plain.mkdir()
        with mock.patch.object(cli, "LOCK_ROOT", self.root / "locks"), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["me/ok", str(plain)]), 2)
            for bad in (str(self.root / "missing"), str(self.root / "one" / ".git" / "HEAD")):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(cli.main([bad]), 2)
                self.assertIn("is not a directory", err.getvalue())
                self.assertNotIn("git is not available", err.getvalue())
        self.assertFalse((self.root / "locks").exists())


class WatchManyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, value in (("LOCK_ROOT", self.root / "locks"), ("CONFIG_DIR", self.root / "conf"),
                            ("POLL_INTERVAL", 0.02), ("ERROR_BACKOFF", (0.02,))):
            p = mock.patch.object(cli, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.stream = io.StringIO()
        handler = logging.StreamHandler(self.stream)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
        cli.log.addHandler(handler)
        old = cli.log.level
        cli.log.setLevel(logging.INFO)
        self.addCleanup(cli.log.removeHandler, handler)
        self.addCleanup(cli.log.setLevel, old)
        p = mock.patch.object(cli.shutil, "which", return_value="/usr/bin/gh")
        p.start()
        self.addCleanup(p.stop)

    def run_many(self, clients, until, merge=1, release=None, timeout=10):
        import _thread
        done = threading.Event()
        def interrupter():
            end = time.time() + timeout
            while time.time() < end and not until() and not done.is_set():
                time.sleep(0.01)
            if done.is_set():
                return
            _thread.interrupt_main()
            time.sleep(0.2)
            if release:
                release.set()
        t = threading.Thread(target=interrupter, daemon=True)
        t.start()
        with mock.patch.object(cli, "GhClient", side_effect=lambda repo: clients[repo]), \
             mock.patch.object(cli, "color_enabled", return_value=False), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.watch_many(list(clients), merge, ["me"])
        done.set()
        t.join()
        self.err = err.getvalue()
        return code

    def lock_free(self, repo):
        with cli.merger_lock(repo):
            return True

    def test_same_pr_number_merge_targets_stay_isolated(self):
        a, b = FakeClient(), FakeClient(reviews=[])
        code = self.run_many({"o/alpha": a, "o/beta-long": b},
                             lambda: bool(a.calls) and "[beta-long] PR #7: new" in self.stream.getvalue())
        self.assertEqual(code, 130)
        self.assertEqual(a.calls, [("merge", 7, A)])
        self.assertEqual(b.calls, [])
        self.assertEqual(cli.NotifyState(cli.state_path("o/alpha")).prs, {})
        self.assertIn("7", cli.NotifyState(cli.state_path("o/beta-long")).prs)
        self.assertTrue(self.lock_free("o/alpha") and self.lock_free("o/beta-long"))
        out = self.stream.getvalue()
        cols = {line.index("PR #") for line in out.splitlines()
                if "PR #" in line and " INFO " in line}
        self.assertEqual(len(cols), 1)
        self.assertIn("[alpha]     PR #7: merged (squash", out)
        self.assertIn("[beta-long] PR #7: new", out)

    def test_slow_repository_does_not_block_another(self):
        a, b = FakeClient(), FakeClient()
        gate = threading.Event()
        def slow():
            gate.wait(10)
            return []
        b.open_prs = slow
        code = self.run_many({"o/a": a, "o/b": b}, lambda: bool(a.calls), release=gate)
        self.assertEqual(code, 130)
        self.assertEqual(a.calls, [("merge", 7, A)])

    def test_gh_error_is_labelled_and_isolated(self):
        a, b = FakeClient(), FakeClient()
        b.fail["open_prs"] = "boom"
        code = self.run_many({"o/aa": a, "o/b": b}, lambda: bool(a.calls))
        self.assertEqual(code, 130)
        self.assertRegex(self.stream.getvalue(), r"WARNING \[b\]  +cannot list PRs: boom")
        self.assertEqual(a.calls, [("merge", 7, A)])

    def test_unexpected_error_ends_only_that_worker(self):
        a, b = FakeClient(), FakeClient()
        def bad():
            raise RuntimeError("kaboom")
        b.open_prs = bad
        code = self.run_many({"o/aa": a, "o/b": b}, lambda: bool(a.calls))
        self.assertEqual(code, 130)
        self.assertRegex(self.stream.getvalue(), r"ERROR \[b\]  +worker stopped")
        self.assertIn("kaboom", self.stream.getvalue())

    def test_all_workers_crashing_exits_1(self):
        a, b = FakeClient(), FakeClient()
        def bad():
            raise RuntimeError("kaboom")
        a.open_prs = b.open_prs = bad
        self.assertEqual(self.run_many({"o/a": a, "o/b": b}, lambda: False), 1)

    def test_unavailable_lock_fails_everything_and_releases_others(self):
        a, b = FakeClient(), FakeClient()
        with cli.merger_lock("o/b"):
            code = self.run_many({"o/a": a, "o/b": b}, lambda: False)
        self.assertEqual(code, 2)
        self.assertEqual(self.err.count("o/b"), 1)
        self.assertEqual(a.calls, [])
        self.assertTrue(self.lock_free("o/a"))

    def test_ctrl_c_stops_workers_and_releases_locks(self):
        a, b = FakeClient(reviews=[]), FakeClient(reviews=[])
        code = self.run_many({"o/a": a, "o/b": b}, lambda: self.stream.getvalue().count("new") >= 2)
        self.assertEqual(code, 130)
        self.assertIn("stopped", self.stream.getvalue())
        self.assertTrue(self.lock_free("o/a") and self.lock_free("o/b"))
        self.assertFalse([t for t in threading.enumerate() if t.name.startswith("badcat-")])


class SignalKilledMergeTests(unittest.TestCase):
    def test_merge_killed_by_signal_is_transient(self):
        proc = subprocess.CompletedProcess([], -2, stdout="", stderr="")
        with mock.patch("badcat.github.subprocess.run", return_value=proc):
            with self.assertRaises(TransientGhError):
                GhClient("o/r").merge(1, A)


class StopMergeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def watcher(self, client, stop=None):
        return cli.Watcher("o/r", client, cli.NotifyState(self.dir / "s.json"), ME, 1,
                           sleep=lambda s: None, stop=stop)

    def test_no_merge_is_started_while_stopping(self):
        client, stop = FakeClient(), threading.Event()
        stop.set()
        self.watcher(client, stop).cycle()
        self.assertEqual(client.calls, [])

    def test_interrupted_merge_records_nothing_and_is_retried_later(self):
        stop = threading.Event()
        class Client(FakeClient):
            def merge(self, n, sha):
                stop.set()
                raise misscat.GhError("killed")
        w = self.watcher(Client(), stop)
        with self.assertLogs("badcat", "WARNING") as logs:
            w.cycle()
        self.assertTrue(any("merge interrupted; outcome unknown" in m for m in logs.output))
        self.assertFalse(any("rejected" in m for m in logs.output))
        self.assertEqual(w.rejected, {})
        self.assertIn("7", w.state.prs)
        again = FakeClient()
        self.watcher(again).cycle()
        self.assertEqual(again.calls, [("merge", 7, A)])

    def test_interrupted_but_actually_merged_is_reported_merged(self):
        stop = threading.Event()
        class Client(FakeClient):
            def merge(self, n, sha):
                stop.set()
                self.raw["merged"] = True
                raise misscat.GhError("timeout")
        w = self.watcher(Client(), stop)
        w.cycle()
        self.assertNotIn("7", w.state.prs)

    def test_single_mode_log_has_no_prefix(self):
        with self.assertLogs("badcat", "INFO") as logs:
            self.watcher(FakeClient(reviews=[])).cycle()
        self.assertEqual(logs.output[0], f"INFO:badcat:PR #7: new ({A[:7]})")


if __name__ == "__main__":
    unittest.main()
