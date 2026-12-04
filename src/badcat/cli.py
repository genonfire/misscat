"""BadCat CLI: watch submitted PR reviews, report transitions, optionally squash-merge."""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Optional

from misscat import GhError, MissCatError, _write_atomic, resolve_repo_arg

from . import __version__
from .github import NO_REVIEW_LABEL, GhClient, OpenPR, TransientGhError, pr_labels
from .protocol import PLUS1, READY, WAITING, Verdict, approved_plus1, evaluate

log = logging.getLogger("badcat")

CONFIG_DIR = Path.home() / ".config" / "badcat"  # separate from MissCat's state
LOCK_ROOT = Path.home() / ".cache" / "badcat" / "locks"
POLL_INTERVAL = 60.0
ERROR_BACKOFF = (60.0, 120.0, 300.0)
STATE_VERSION = 1
# GitHub's own mergeable_state values that do not contradict a merge. "draft" is GitHub's
# literal label, not a BadCat decision: the merge is still attempted and GitHub's rejection
# is reported. Everything else (blocked, behind, dirty, unstable, unknown...) fails closed.
MERGEABLE_STATES = ("clean", "has_hooks", "draft")
PASSING = ("success", "neutral", "skipped")
ACTIONS_APP = "github-actions"  # app slug of check runs created by GitHub Actions workflows


class BadCatError(MissCatError):
    pass


def _stem(repo: str) -> str:
    return repo.replace("/", "__")


def state_path(repo: str) -> Path:
    return CONFIG_DIR / f"{_stem(repo)}.json"


@contextmanager
def merger_lock(repo: str):
    """Nonblocking OS lock for the watcher's lifetime; the file stays on disk (existence != owner)."""
    path = LOCK_ROOT / f"{_stem(repo)}.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
    except OSError as exc:
        raise BadCatError(f"cannot open lock {path}: {exc}") from exc
    acquired = False
    try:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                if not handle.read(1):
                    handle.seek(0)
                    handle.write(bytes([0]))
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError as exc:
            raise BadCatError(
                f"BadCat is already watching {repo}, or its lock is unavailable ({exc})."
            ) from exc
        yield
    finally:
        if acquired:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


class NotifyState:
    """Last reported status per PR. Only dedupes notifications; never authorizes a merge."""

    def __init__(self, path: Path):
        self.path, self.prs = path, {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("version") != STATE_VERSION or not isinstance(raw.get("prs"), dict):
                raise ValueError("incompatible state")
            self.prs = {str(k): dict(v) for k, v in raw["prs"].items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            log.warning("ignoring unreadable notification state %s (%s)", path, exc)

    def get(self, number: int) -> Optional[dict]:
        return self.prs.get(str(number))

    def set(self, number: int, entry: dict) -> None:
        if self.prs.get(str(number)) != entry:
            self.prs[str(number)] = entry
            self._save()

    def drop(self, number: int) -> None:
        if self.prs.pop(str(number), None) is not None:
            self._save()

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _write_atomic(self.path, json.dumps({"version": STATE_VERSION, "prs": self.prs}))
        except OSError as exc:
            log.warning("cannot save notification state: %s", exc)


def first_line(body: Optional[str]) -> str:
    """The review body's first line exactly as written (empty stays empty)."""
    return (body or "").split("\n", 1)[0].rstrip("\r")


def ci_gate(client, head: str) -> Optional[str]:
    """None when exact-HEAD CI passes, else the reason. Fails closed on anything unclear.

    Every reported check run, workflow run and commit status for the HEAD must be complete and
    passing. Evidence that CI really executed is at least one *successful* check run created by
    GitHub Actions: skipped runs, other apps' checks and commit statuses never count as proof.
    The API cannot say which checks a repository requires, so an *absent* CI is only detected
    when nothing successful from Actions exists; GitHub's own mergeability stays authoritative.
    """
    runs = client.check_runs(head)
    workflows = client.workflow_runs(head)
    status = client.combined_status(head)
    executed = 0
    for run in runs:
        name = run.get("name", "?")
        if run.get("head_sha") != head:
            return f"stale check run {name}"
        if run.get("status") != "completed":
            return f"check {name} pending"
        conclusion = run.get("conclusion")
        if conclusion not in PASSING:
            return f"check {name} {conclusion or 'indeterminate'}"
        if conclusion == "success" and (run.get("app") or {}).get("slug") == ACTIONS_APP:
            executed += 1
    for run in workflows:
        name = run.get("name") or run.get("id", "?")
        if run.get("head_sha") != head:
            return f"stale workflow run {name}"
        if run.get("status") != "completed":
            return f"workflow {name} pending"
        conclusion = run.get("conclusion")
        if conclusion not in PASSING:
            return f"workflow {name} {conclusion or 'indeterminate'}"
    if status.get("sha") not in (None, head):
        return "stale commit status"
    if status.get("total_count") and status.get("state") != "success":
        return f"commit status {status.get('state') or 'indeterminate'}"
    if not executed:
        return "no successful GitHub Actions CI reported"
    return None


def merge_gate(client, raw: dict, head: str) -> Optional[str]:
    """None when a merge may be attempted for exactly `head`, else the reason."""
    if raw.get("merged"):
        return "already merged"
    if raw.get("state") != "open":
        return "closed"
    if (raw.get("head") or {}).get("sha") != head:
        return "HEAD moved"
    if raw.get("mergeable") is None:
        return "mergeability not computed yet"
    if raw.get("mergeable") is not True:
        return "not mergeable"
    if raw.get("mergeable_state") not in MERGEABLE_STATES:
        return f"mergeable_state={raw.get('mergeable_state')}"
    return ci_gate(client, head)


class Watcher:
    def __init__(
        self,
        repo: str,
        client,
        state: NotifyState,
        trusted: frozenset,
        merge: bool = False,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.repo, self.client, self.state = repo, client, state
        # Preserve direct callers that pass the old boolean merge=True/False.
        # The CLI now supplies None (notify only), 1 (+1), or 2 (+2).
        if merge is True:
            merge = 2
        elif merge is False:
            merge = None
        if merge not in (None, 1, 2):
            raise BadCatError("merge must be 1, 2, or disabled")
        self.trusted, self.merge_level, self.sleep = trusted, merge, sleep
        self.merge = merge is not None
        self.errors = 0
        self.last_error: Optional[str] = None
        self.rejected: dict = {}  # PR number -> state at the last deterministic merge rejection

    def run_forever(self) -> None:
        while True:
            self.sleep(self.cycle())

    def cycle(self) -> float:
        """One poll; returns the delay before the next one."""
        try:
            prs = self.client.open_prs()
            ok = True
            for pr in sorted(prs, key=lambda p: p.number):
                ok = self._guard(pr.number, self._process, pr) and ok
            open_numbers = {p.number for p in prs}
            for key in list(self.state.prs):
                if int(key) not in open_numbers:
                    ok = self._guard(int(key), self._finished, int(key)) and ok
        except GhError as exc:
            self._error("cannot list PRs", exc)
            ok = False
        if ok:
            self.errors, self.last_error = 0, None
            return POLL_INTERVAL
        delay = ERROR_BACKOFF[min(self.errors, len(ERROR_BACKOFF) - 1)]
        self.errors += 1
        return delay

    def _guard(self, number: int, fn: Callable, *args) -> bool:
        try:
            fn(*args)
            return True
        except GhError as exc:
            self._error(f"PR #{number}", exc)
            return False

    def _error(self, what: str, exc: Exception) -> None:
        message = f"{what}: {exc}"
        if message != self.last_error:  # report a persisting error once
            log.warning("%s", message)
        self.last_error = message

    def _review_ready(self, reviews: list, head: str, verdict: Verdict,
                      labels: frozenset[str]) -> bool:
        # no-review beats every stage and label: only an approved +1 passes it, in either
        # merge level. --merge=2 otherwise permits +1 only for batch; urgent overrides batch.
        if NO_REVIEW_LABEL in labels:
            return approved_plus1(reviews, head, self.trusted)
        stage = verdict.stage
        return stage == READY or (
            stage == PLUS1 and (self.merge_level == 1 or
                                (self.merge_level == 2 and "batch" in labels
                                 and "urgent" not in labels))
        )

    def _process(self, pr: OpenPR) -> None:
        reviews = self.client.reviews(pr.number)
        verdict = evaluate(reviews, pr.head, self.trusted)
        eligible = self._review_ready(reviews, pr.head, verdict, pr.labels)
        gate, labels = None, pr.labels
        if eligible:
            raw = self.client.pr(pr.number)
            labels = pr_labels(raw)  # labels may have changed since the listing
            eligible = self._review_ready(reviews, pr.head, verdict, labels)
            if eligible:
                gate = merge_gate(self.client, raw, pr.head)
        self._report(pr, reviews, verdict, gate, labels)
        if eligible and gate is None and self.merge:
            self._merge(pr)

    def _report(self, pr: OpenPR, reviews: list, verdict: Verdict, gate: Optional[str],
                labels: frozenset[str]) -> None:
        """Log transitions. A review is announced by its literal first line, whatever it says;
        strict protocol validation (evaluate) is separate and never affects what is printed."""
        prev = self.state.get(pr.number)
        if prev is None:
            log.info("PR #%d: new (%s)", pr.number, pr.head[:7])
        elif prev.get("head") != pr.head:
            log.info("PR #%d: new HEAD (%s)", pr.number, pr.head[:7])
        seen = set(prev.get("reviews", [])) if prev is not None else None
        submitted = sorted((r for r in reviews if r.submitted_at),
                           key=lambda r: (r.submitted_at, r.id))
        for review in submitted:
            # a PR seen for the first time only records its history; later reviews are announced
            if seen is not None and review.id not in seen:
                log.info("PR #%d: %s", pr.number, first_line(review.body))
        note = verdict.detail if verdict.stage == WAITING else ""
        if note and (prev is None or prev.get("note") != note):
            log.info("PR #%d: %s", pr.number, note)
        entry = {"head": pr.head, "reviews": [r.id for r in submitted], "note": note, "gate": None}
        if self._review_ready(reviews, pr.head, verdict, labels):
            entry["gate"] = "ok" if gate is None else gate
            if prev is None or prev.get("head") != pr.head or prev.get("gate") != entry["gate"]:
                if gate is None:
                    log.info("PR #%d: ready to merge%s", pr.number,
                             "" if self.merge else " (notify only)")
                else:
                    log.info("PR #%d: waiting: %s", pr.number, gate)
        self.state.set(pr.number, entry)

    def _merge(self, pr: OpenPR) -> None:
        # Re-read everything from GitHub immediately before the only write.
        reviews = self.client.reviews(pr.number)
        verdict = evaluate(reviews, pr.head, self.trusted)
        raw = self.client.pr(pr.number)
        labels = pr_labels(raw)
        if not self._review_ready(reviews, pr.head, verdict, labels):
            log.info("PR #%d: review state or labels changed, not merging", pr.number)
            return
        reason = merge_gate(self.client, raw, pr.head)
        if reason is not None:
            log.info("PR #%d: not merging: %s", pr.number, reason)
            return
        marker = (pr.head, raw.get("draft"), raw.get("mergeable_state"), labels)
        if self.rejected.get(pr.number) == marker:
            return  # same rejected situation: no repeated requests
        try:
            self.client.merge(pr.number, pr.head)
        except TransientGhError as exc:
            if self._merged_now(pr.number):  # e.g. a 502 after GitHub already merged it
                return
            # Outcome unknown or temporarily refused: nothing is recorded, so the next poll
            # re-verifies every gate from GitHub and retries the same HEAD. Raising lets the
            # per-PR guard log it once and apply the usual error backoff.
            raise GhError(f"merge failed temporarily, will re-verify and retry: {exc}") from exc
        except GhError as exc:
            if self._merged_now(pr.number):  # e.g. a timeout after GitHub already merged it
                return
            self.rejected[pr.number] = marker
            log.warning("PR #%d: merge rejected: %s", pr.number, exc)
            return
        self.rejected.pop(pr.number, None)
        log.info("PR #%d: merged (squash, %s)", pr.number, pr.head[:7])
        self.state.drop(pr.number)

    def _merged_now(self, number: int) -> bool:
        try:
            if self.client.pr(number).get("merged"):
                log.info("PR #%d: merged", number)
                self.state.drop(number)
                return True
        except GhError:
            pass
        return False

    def _finished(self, number: int) -> None:
        raw = self.client.pr(number)  # a GhError keeps the entry; retried next poll
        log.info("PR #%d: %s", number, "merged" if raw.get("merged") else "closed")
        self.rejected.pop(number, None)
        self.state.drop(number)


def main(argv: Optional[list] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(
        prog="badcat",
        description="Watch GitHub PR review results; with --merge, squash-merge eligible PRs.",
        epilog=(
            "Default is notify only: BadCat never writes to GitHub without --merge.\n"
            "With --merge (equivalent to --merge=1), require a valid +1.\n"
            "With --merge=2, require +1 then +2 (batch PRs: +1); both modes still require no -1,\n"
            "passing CI and a clean GitHub mergeability state.\n"
            "A no-review PR is eligible only with a trusted +1 and GitHub approval on its HEAD.\n"
            "Trusted reviewers: --trusted-reviewer LOGIN (repeatable), default the `gh` user.\n"
            "CI is discovered automatically: every check run, workflow run and commit status on the\n"
            "HEAD must pass, and at least one GitHub Actions check must have succeeded (skipped\n"
            "does not count). Branch protection stays authoritative for required checks.\n"
            "'.' means the current Git repository's `origin` remote (github.com only).\n"
            "Disable any other automatic merger for the repository when using --merge."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("repo", metavar="owner/repo|.")
    parser.add_argument("--merge", nargs="?", const=1, default=None, type=int,
                        choices=(1, 2), metavar="{1,2}",
                        help="squash-merge after +1 (1) or +1 then +2 (2); bare --merge means 1; omitted: notify only")
    parser.add_argument("--trusted-reviewer", action="append", default=[], metavar="LOGIN",
                        help="GitHub login whose review markers count (repeatable)")
    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    if not argv:
        parser.print_help()
        return 2
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    try:
        repo = resolve_repo_arg(args.repo)
        if shutil.which("gh") is None:
            raise BadCatError("required CLI not found on PATH: gh")
        with merger_lock(repo):
            client = GhClient(repo)
            if args.trusted_reviewer:
                trusted = frozenset(t.lower() for t in args.trusted_reviewer)
            else:
                try:
                    trusted = frozenset({client.viewer().lower()})
                except (GhError, KeyError) as exc:
                    raise BadCatError(f"cannot determine the authenticated gh user: {exc}") from exc
            log.info("Watching %s (%s; trusted reviewers: %s)", repo,
                     f"merge enabled (+{args.merge})" if args.merge is not None else "notify only",
                     ", ".join(sorted(trusted)))
            Watcher(repo, client, NotifyState(state_path(repo)), trusted,
                    args.merge).run_forever()
    except MissCatError as exc:
        print(f"badcat: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        log.info("stopped")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
