"""BadCat CLI: watch submitted PR reviews, report transitions, optionally squash-merge."""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import re
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from misscat import (GhError, MissCatError, _write_atomic, canonical_repo, resolve_repo_arg,
                     resolve_repo_dir)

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
# Workflow conclusions BadCat re-runs (with --merge): GitHub failed to start the run at all.
RERUNNABLE = ("startup_failure",)
RERUN_MAX_DELAY = 1800  # seconds; also the wait after a refused rerun request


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

    def __init__(self, path: Path, logger=None):
        self.path, self.prs, self.log = path, {}, logger or log
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("version") != STATE_VERSION or not isinstance(raw.get("prs"), dict):
                raise ValueError("incompatible state")
            self.prs = {str(k): dict(v) for k, v in raw["prs"].items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            self.log.warning("ignoring unreadable notification state %s (%s)", path, exc)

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
            self.log.warning("cannot save notification state: %s", exc)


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


def rerun_delay(run_attempt: int) -> float:
    """Seconds to wait after attempt `run_attempt` finished: 1, 2, 4... minutes, at most 30."""
    return min(60 * 2 ** min(max(run_attempt - 1, 0), 10), RERUN_MAX_DELAY)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value) -> Optional[datetime]:
    """GitHub's ISO-8601 UTC timestamp, or None when absent or unusable."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


class Watcher:
    def __init__(
        self,
        repo: str,
        client,
        state: NotifyState,
        trusted: frozenset,
        merge: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        logger=None,
        stop: Optional[threading.Event] = None,
        now: Callable[[], datetime] = _utc_now,
    ):
        self.repo, self.client, self.state = repo, client, state
        self.log, self.stop = logger or log, stop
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
        self.now = now
        self.rerun_refused: dict = {}  # run id -> (time, message) of the last refused rerun
        self.rerun_undated: dict = {}  # (run id, attempt) -> first seen, if GitHub gave no time

    def run_forever(self) -> None:
        while True:
            self.sleep(self.cycle())

    def run(self, stop: threading.Event) -> None:
        """Poll until `stop` is set (used by the multi-repository supervisor)."""
        self.stop = stop
        while not stop.is_set():
            stop.wait(self.cycle())

    def _stopping(self) -> bool:
        return self.stop is not None and self.stop.is_set()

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
            self.log.warning("%s", message)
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
        if eligible and self.merge and not self._stopping():
            if gate is None:
                self._merge(pr)
            elif (raw.get("state") == "open" and not raw.get("merged")
                  and (raw.get("head") or {}).get("sha") == pr.head):
                self._rerun(pr)

    def _report(self, pr: OpenPR, reviews: list, verdict: Verdict, gate: Optional[str],
                labels: frozenset[str]) -> None:
        """Log transitions. A review is announced by its literal first line, whatever it says;
        strict protocol validation (evaluate) is separate and never affects what is printed."""
        prev = self.state.get(pr.number)
        if prev is None:
            self.log.info("PR #%d: new (%s)", pr.number, pr.head[:7])
        elif prev.get("head") != pr.head:
            self.log.info("PR #%d: new HEAD (%s)", pr.number, pr.head[:7])
        seen = set(prev.get("reviews", [])) if prev is not None else None
        submitted = sorted((r for r in reviews if r.submitted_at),
                           key=lambda r: (r.submitted_at, r.id))
        for review in submitted:
            # a PR seen for the first time only records its history; later reviews are announced
            if seen is not None and review.id not in seen:
                self.log.info("PR #%d: %s", pr.number, first_line(review.body))
        note = verdict.detail if verdict.stage == WAITING else ""
        if note and (prev is None or prev.get("note") != note):
            self.log.info("PR #%d: %s", pr.number, note)
        entry = {"head": pr.head, "reviews": [r.id for r in submitted], "note": note, "gate": None}
        if self._review_ready(reviews, pr.head, verdict, labels):
            entry["gate"] = "ok" if gate is None else gate
            if prev is None or prev.get("head") != pr.head or prev.get("gate") != entry["gate"]:
                if gate is None:
                    self.log.info("PR #%d: ready to merge%s", pr.number,
                             "" if self.merge else " (notify only)")
                else:
                    self.log.info("PR #%d: waiting: %s", pr.number, gate)
        self.state.set(pr.number, entry)

    def _merge(self, pr: OpenPR) -> None:
        # Re-read everything from GitHub immediately before the only write.
        reviews = self.client.reviews(pr.number)
        verdict = evaluate(reviews, pr.head, self.trusted)
        raw = self.client.pr(pr.number)
        labels = pr_labels(raw)
        if not self._review_ready(reviews, pr.head, verdict, labels):
            self.log.info("PR #%d: review state or labels changed, not merging", pr.number)
            return
        reason = merge_gate(self.client, raw, pr.head)
        if reason is not None:
            self.log.info("PR #%d: not merging: %s", pr.number, reason)
            return
        if self._stopping():
            return  # never start a merge write while shutting down
        marker = (pr.head, raw.get("draft"), raw.get("mergeable_state"), labels)
        if self.rejected.get(pr.number) == marker:
            return  # same rejected situation: no repeated requests
        try:
            self.client.merge(pr.number, pr.head)
        except TransientGhError as exc:
            if self._merged_now(pr.number):  # e.g. a 502 after GitHub already merged it
                return
            if self._stopping():
                self._interrupted(pr.number)
                return
            # Outcome unknown or temporarily refused: nothing is recorded, so the next poll
            # re-verifies every gate from GitHub and retries the same HEAD. Raising lets the
            # per-PR guard log it once and apply the usual error backoff.
            raise GhError(f"merge failed temporarily, will re-verify and retry: {exc}") from exc
        except GhError as exc:
            if self._merged_now(pr.number):  # e.g. a timeout after GitHub already merged it
                return
            if self._stopping():  # outcome unknown: record nothing, re-verify on the next run
                self._interrupted(pr.number)
                return
            self.rejected[pr.number] = marker
            self.log.warning("PR #%d: merge rejected: %s", pr.number, exc)
            return
        self.rejected.pop(pr.number, None)
        self.log.info("PR #%d: merged (squash, %s)", pr.number, pr.head[:7])
        self.state.drop(pr.number)

    def _rerun(self, pr: OpenPR) -> None:
        """Re-run this HEAD's workflows that GitHub failed to start, with no attempt limit."""
        for run in self.client.workflow_runs(pr.head):
            run_id = run.get("id")
            if (run_id is None or run.get("head_sha") != pr.head
                    or run.get("status") != "completed"
                    or run.get("conclusion") not in RERUNNABLE):
                continue
            now = self.now()
            refused = self.rerun_refused.get(run_id)
            if refused and (now - refused[0]).total_seconds() < RERUN_MAX_DELAY:
                continue
            if not self._rerun_due(run, now):
                continue
            if self._stopping():
                return  # never start a write while shutting down
            name = run.get("name") or run_id
            try:
                self.client.rerun_workflow(run_id)
            except TransientGhError as exc:
                if self._stopping():
                    return
                raise GhError(f"workflow rerun failed temporarily, will retry: {exc}") from exc
            except GhError as exc:
                if self._stopping():
                    return
                if refused is None or refused[1] != str(exc):
                    self.log.warning("PR #%d: rerun of workflow %s refused: %s",
                                     pr.number, name, exc)
                self.rerun_refused[run_id] = (now, str(exc))
                continue
            self.rerun_refused.pop(run_id, None)
            attempt = run.get("run_attempt")
            self.log.info("PR #%d: re-running workflow %s (%s, attempt %s)", pr.number, name,
                          run["conclusion"], attempt + 1 if isinstance(attempt, int) else "?")

    def _rerun_due(self, run: dict, now: datetime) -> bool:
        """Backoff from GitHub's own attempt number and completion time; 30 minutes if unclear."""
        attempt = run.get("run_attempt")
        delay = rerun_delay(attempt) if isinstance(attempt, int) else RERUN_MAX_DELAY
        finished = _parse_time(run.get("updated_at"))
        if finished is None:  # no completion time: wait the full interval from first sight
            delay = RERUN_MAX_DELAY
            finished = self.rerun_undated.setdefault((run["id"], attempt), now)
        return (now - finished).total_seconds() >= delay

    def _interrupted(self, number: int) -> None:
        self.log.warning("PR #%d: merge interrupted; outcome unknown", number)

    def _merged_now(self, number: int) -> bool:
        try:
            if self.client.pr(number).get("merged"):
                self.log.info("PR #%d: merged", number)
                self.state.drop(number)
                return True
        except GhError:
            pass
        return False

    def _finished(self, number: int) -> None:
        raw = self.client.pr(number)  # a GhError keeps the entry; retried next poll
        self.log.info("PR #%d: %s", number, "merged" if raw.get("merged") else "closed")
        self.rejected.pop(number, None)
        self.state.drop(number)


class RepoLog(logging.LoggerAdapter):
    """Prefixes every message with a fixed, already padded repository label."""

    def __init__(self, logger, prefix: str):
        super().__init__(logger, {})
        self.prefix = prefix

    def process(self, msg, kwargs):
        return f"{self.prefix}{msg}", kwargs


COLORS = {"red": 31, "green": 32, "yellow": 33, "blue": 34, "magenta": 35, "cyan": 36,
          "white": 37, "bright-red": 91, "bright-green": 92, "bright-yellow": 93,
          "bright-blue": 94, "bright-magenta": 95, "bright-cyan": 96, "bright-white": 97}
DEFAULT_COLOR = "blue"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def color_enabled() -> bool:
    return sys.stderr.isatty() and not os.environ.get("NO_COLOR")


def repo_labels(repos: Sequence[str], color: bool = False,
                overrides: Optional[Mapping[str, str]] = None) -> dict:
    """Map repo -> log prefix. Name only, owner/repo for colliding names; `]` is padded so every
    `PR #` starts in the same column (padding ignores ANSI codes). With color, each label is
    COLORS[overrides.get(repo, DEFAULT_COLOR)]."""
    overrides = overrides or {}
    names = [r.split("/", 1)[1] for r in repos]
    shown = {r: (r if names.count(r.split("/", 1)[1]) > 1 else r.split("/", 1)[1])
             for r in repos}
    plain = {r: f"[{shown[r]}]" for r in repos}
    width = max(len(v) for v in plain.values())
    labels = {}
    for r in repos:
        text = plain[r]
        if color:
            code = COLORS[overrides.get(r, DEFAULT_COLOR)]
            text = f"\x1b[{code}m{text}\x1b[0m"
        labels[r] = text + " " * (width - len(plain[r]) + 1)
    return labels


def split_color(arg: str) -> tuple:
    """'target[:color]' -> (target, color | None). An existing path, or no ':', has no color."""
    if ":" not in arg or Path(arg).expanduser().exists():
        return arg, None
    target, color = arg.rsplit(":", 1)
    if color not in COLORS:
        raise BadCatError(f"unknown color {color!r} in {arg!r}; available: {', '.join(COLORS)}")
    return target, color


def resolve_target(arg: str) -> str:
    """'.' -> this checkout's origin; a path (absolute, ./, ../, ~) -> that checkout's origin;
    anything else -> owner/repo."""
    if arg == ".":
        return resolve_repo_arg(arg)
    if arg.startswith(("/", "./", "../", "~", ".\\", "..\\")) or os.path.isabs(arg):
        return resolve_repo_dir(Path(arg).expanduser(), arg)
    return canonical_repo(arg)


def watch_many(repos: Sequence[str], merge: Optional[int], trusted_args: Sequence[str],
               overrides: Optional[Mapping[str, str]] = None) -> int:
    """Watch several repositories concurrently, one worker thread per repository."""
    labels = repo_labels(repos, color_enabled(), overrides)
    stop = threading.Event()
    crashed: set = set()
    try:
        with ExitStack() as stack:
            for repo in repos:
                stack.enter_context(merger_lock(repo))  # the message already names the repo
            clients = {repo: GhClient(repo) for repo in repos}
            if trusted_args:
                trusted = frozenset(t.lower() for t in trusted_args)
            else:
                try:
                    trusted = frozenset({clients[repos[0]].viewer().lower()})
                except (GhError, KeyError) as exc:
                    raise BadCatError(f"cannot determine the authenticated gh user: {exc}") from exc
            threads = []
            for repo in repos:
                logger = RepoLog(log, labels[repo])
                watcher = Watcher(repo, clients[repo], NotifyState(state_path(repo), logger),
                                  trusted, merge, logger=logger, stop=stop)
                logger.info("Watching %s (%s; trusted reviewers: %s)", repo,
                            f"merge enabled (+{merge})" if merge is not None else "notify only",
                            ", ".join(sorted(trusted)))
                threads.append(threading.Thread(
                    target=_worker, args=(repo, watcher, logger, stop, crashed),
                    name=f"badcat-{repo}", daemon=True))
            try:
                for t in threads:
                    t.start()
                while any(t.is_alive() for t in threads):
                    for t in threads:
                        t.join(0.5)
                return 1 if len(crashed) == len(repos) else 0
            except KeyboardInterrupt:
                stop.set()
                log.info("stopping")
                try:
                    for t in threads:
                        if t.ident is not None:
                            t.join()
                except KeyboardInterrupt:
                    return 130  # second Ctrl+C: leave now; the OS releases the locks
                log.info("stopped")
                return 130
    except MissCatError as exc:
        print(f"badcat: {exc}", file=sys.stderr)
        return 2


def _worker(repo: str, watcher: Watcher, logger, stop: threading.Event, crashed: set) -> None:
    try:
        watcher.run(stop)
    except Exception:  # only this repository's worker ends; the others keep running
        crashed.add(repo)
        logger.exception("worker stopped after an unexpected error")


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
            "With --merge, a review-ready PR's startup_failure workflows are re-run (backoff up to 30m).\n"
            "'.' means the current Git repository's `origin` remote (github.com only); a path\n"
            "(absolute, ./x, ../x or ~/x) means that checkout's `origin`; otherwise owner/repo.\n"
            "Several repositories are watched concurrently in one process (one worker each);\n"
            "duplicates are watched once, every log line gets a [repo] label (owner/repo when names\n"
            "collide), and if any repository's lock is unavailable nothing starts (exit 2).\n"
            "Ctrl+C stops all workers (exit 130).\n"
            "Labels are blue by default (only on a TTY without NO_COLOR); append :color to a\n"
            "target to change it, e.g. ~/git/x:green. Colors: " + ", ".join(COLORS) + ".\n"
            "Disable any other automatic merger for the repository when using --merge."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("repo", nargs="+", metavar="owner/repo|.|PATH")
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
        overrides: dict = {}
        repos_seen: list = []
        for a in args.repo:
            target, color = split_color(a)
            r = resolve_target(target)
            if color is not None:
                if overrides.setdefault(r, color) != color:
                    raise BadCatError(f"{r} has conflicting colors: {overrides[r]}, {color}")
            repos_seen.append(r)
        repos = list(dict.fromkeys(repos_seen))
        if shutil.which("gh") is None:
            raise BadCatError("required CLI not found on PATH: gh")
        if len(repos) > 1:
            return watch_many(repos, args.merge, args.trusted_reviewer, overrides)
        repo = repos[0]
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
