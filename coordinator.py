"""
coordinator.py — manages a batch of N concurrent worker processes.

Flow:
  1. Load accounts.txt → DB (sleep windows derived from hash(username))
  2. Pull BATCH_SIZE eligible accounts (pending / setup / warmup / error / active)
  3. Spawn one Process per account, staggered 2s apart
  4. When a process finishes, reap it; if it errored, increment retry_count;
     once retry_count hits MAX_RETRIES, mark 'invalid' and stop respawning
  5. Refill empty slots from the next pending account
  6. Repeat until no more accounts are eligible

Eligibility (db.get_pending_accounts):
  - States accepted:  pending, setup, warmup, error, active, cooldown
  - States skipped:   invalid, needs_verification
  - cooldown rows are skipped if cooldown_until > now (still pending the unblock)

Stop event:
  - threading.Event passed in from the GUI
  - Checked at the top of the main loop AND during the 2s stagger sleep
    (stop_event.wait(2) instead of time.sleep(2)) so a Stop click never
    waits 30s for the whole batch to finish launching
"""
from __future__ import annotations

import logging
import multiprocessing
import sys
import time

import data.db as db
from config import BATCH_SIZE
from worker import run_account


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [COORDINATOR] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("coordinator")


class Coordinator:
    MAX_RETRIES = 5

    def __init__(self, accounts_file="accounts.txt", batch_size=BATCH_SIZE,
                 stop_event=None, mode: str = "normal",
                 accounts_subset: list | None = None):
        self.accounts_file = accounts_file
        self.batch_size = batch_size
        self.active: dict[str, multiprocessing.Process] = {}
        # threading.Event from the GUI; .set() = graceful shutdown request.
        self._stop = stop_event
        # 'normal' = state machine + active loop. 'discovery' = read-only
        # feed browse + commenter scrape (no state mutation, no caps used).
        # The mode is set once at construction — switching mid-run requires
        # Stop + Start with a different selection in the UI.
        self.mode = mode
        # If provided, only spawn workers for usernames in this set. Lets
        # the UI run a Normal coordinator on {PROF1, PROF3} simultaneously
        # with a Discovery coordinator on {PROF2}. The subsets must be
        # disjoint between coordinators — that invariant is enforced by
        # the UI (App._start_in_mode filters out already-owned accounts).
        self.accounts_subset: set | None = (
            set(accounts_subset) if accounts_subset else None
        )

    # ──────────────────────────────────────────────────────────────────
    # Public entry point
    # ──────────────────────────────────────────────────────────────────

    # When the active slot pool is empty but accounts are sleeping in their
    # daily windows, poll less often. 1 minute is responsive enough — sleep
    # windows are hours long, so checking 60× per hour is plenty.
    IDLE_SLEEP_POLL_SECONDS = 60

    def run(self):
        db.init_db()
        db.load_accounts_from_file(self.accounts_file)
        # Only the FIRST coordinator should reset stuck-running rows. With
        # multiple coordinators we can't blindly reset because that would
        # clobber another coordinator's just-spawned workers. Safe approach:
        # only reset rows that aren't in any other coordinator's active set.
        # In practice the coordinator manages this via its accounts_subset;
        # reset_running_accounts only touches state='running', which only
        # normal-mode workers ever set, and only after a CRASH (clean exits
        # update the state themselves).
        db.reset_running_accounts()

        subset_str = (
            f"subset={sorted(self.accounts_subset)}"
            if self.accounts_subset else "subset=ALL"
        )
        log.info(
            f"Coordinator starting. Batch size: {self.batch_size} | "
            f"Mode: {self.mode} | {subset_str}"
        )

        self._fill_slots()

        # Keep polling while either:
        #   - workers are still active, OR
        #   - any account *in my subset* is in a non-terminal state.
        # The subset-aware check is critical when multiple coordinators
        # run: a Discovery coordinator on {PROF2} must not stay alive just
        # because PROF1 (owned by a different Normal coordinator) is still
        # in 'active' state.
        while self.active or db.has_runnable_accounts(
            subset=list(self.accounts_subset) if self.accounts_subset else None
        ):
            if self._stop is not None and self._stop.is_set():
                log.info("Stop requested — terminating active workers")
                self._terminate_all()
                break

            self._reap_finished()
            self._fill_slots()
            self._print_status()

            # Slot pool empty but accounts will become available later
            # (sleep window passing, cooldown_until expiring). Poll slowly
            # so we don't spin — the active loop's 10s cadence is for the
            # case where there's actual work happening.
            wait_s = 10 if self.active else self.IDLE_SLEEP_POLL_SECONDS

            if self._stop is not None:
                if self._stop.wait(wait_s):
                    log.info("Stop requested during idle — terminating")
                    self._terminate_all()
                    break
            else:
                time.sleep(wait_s)

        log.info("All accounts processed.")

    # ──────────────────────────────────────────────────────────────────
    # Slot management
    # ──────────────────────────────────────────────────────────────────

    def _fill_slots(self):
        """Spawn workers up to batch_size. Skips accounts that are already
        actively running in this coordinator (the DB row is 'running' but
        another instance might have a duplicate — defensive).

        With accounts_subset set, we over-fetch from the DB and filter in
        Python to keep only our managed usernames. Cheaper than encoding
        the subset into the SQL ORDER BY priority logic, and the row count
        is small (15-40 accounts).
        """
        needed = self.batch_size - len(self.active)
        if needed <= 0:
            return

        # Over-fetch when subset-filtering so we don't run out of candidates
        # just because the SQL LIMIT cut off subset members.
        fetch_limit = 9999 if self.accounts_subset else needed
        candidates = db.get_pending_accounts(fetch_limit)
        if self.accounts_subset is not None:
            candidates = [
                c for c in candidates
                if c["username"] in self.accounts_subset
            ]
        candidates = candidates[:needed]

        for account in candidates:
            username    = account["username"]
            adspower_id = account["adspower_id"]
            original_state = account["state"]

            if username in self.active:
                continue

            log.info(
                f"Starting worker for @{username} "
                f"(state={original_state}, mode={self.mode})"
            )
            p = multiprocessing.Process(
                target=run_account,
                args=(username, adspower_id, original_state, self.mode),
                name=f"worker-{username}",
                daemon=True,
            )
            p.start()
            self.active[username] = p
            # In discovery mode we don't claim 'running' — the account
            # could be in any state (active, warmup, error...) and we
            # don't want to disturb the state machine. The coordinator's
            # `self.active` dict is the source of truth for "who has a
            # discovery worker right now" instead.
            if self.mode == "normal":
                db.update_account(username, state="running")

            # Stagger starts. honor stop event mid-stagger so Stop in the GUI
            # doesn't have to wait N×2s for the whole batch to launch.
            if self._stop is not None:
                if self._stop.wait(2):
                    return
            else:
                time.sleep(2)

    def _reap_finished(self):
        """Detect finished workers, decide their post-run state.

        Rules:
          - state=='invalid' or 'needs_verification' or 'cooldown'  → leave alone
            (worker intentionally set these; do NOT increment retry_count)
          - state=='running' at exit time → worker died without updating state.
            Treat as transient error, increment retry_count, mark 'invalid'
            after MAX_RETRIES.
          - exit_code != 0 with state already 'error' → already attributed,
            increment retry_count.
          - exit_code == 0 with non-terminal state → reset retry_count.
        """
        finished = [u for u, p in self.active.items() if not p.is_alive()]

        for username in finished:
            p = self.active.pop(username)
            exit_code = p.exitcode
            log.info(f"Worker @{username} finished (exit code {exit_code})")

            account = db.get_account(username)
            if not account:
                continue
            current_state = account["state"]

            if current_state in ("invalid", "needs_verification", "cooldown"):
                # Worker already set a terminal/wait state intentionally
                continue

            # Discovery mode: don't mutate account.state on exit. The mode
            # is non-destructive — exit codes here don't mean "account is
            # broken", they could just mean "sleep window onset". The user
            # sees the worker's log either way.
            if self.mode == "discovery":
                continue

            if current_state == "running":
                note = (f"process exited with code {exit_code}"
                        if exit_code != 0 else
                        "worker exited without updating state")
                self._increment_retry(account, note)
            elif exit_code != 0:
                self._increment_retry(account,
                                      f"process exited with code {exit_code}")
            else:
                # Clean exit (sleep window, normal completion). Reset retry.
                db.update_account(username, retry_count=0)

    def _increment_retry(self, account: dict, note: str):
        """Bump retry_count; mark invalid after MAX_RETRIES."""
        username = account["username"]
        retry = (account.get("retry_count") or 0) + 1
        if retry >= self.MAX_RETRIES:
            db.update_account(
                username, state="invalid", retry_count=retry,
                notes=f"gave up after {retry} retries — last: {note}",
            )
            log.error(f"@{username} marked invalid after {retry} attempts")
        else:
            db.update_account(
                username, state="error", retry_count=retry, notes=note
            )
            log.warning(f"@{username} errored (attempt {retry}/{self.MAX_RETRIES})")

    def _terminate_all(self):
        """Hard-stop everyone. Used on stop_event.

        Normal mode: each account goes back to 'pending' so the state
        machine resumes cleanly on next Start.
        Discovery mode: leave state alone — we never claimed 'running',
        and the user may want to flip back to normal mode without
        touching their account states.
        """
        for username, p in list(self.active.items()):
            if p.is_alive():
                p.terminate()
                log.info(f"Terminated worker @{username}")
            if self.mode == "normal":
                db.update_account(username, state="pending")
        self.active.clear()

    def _print_status(self):
        # eligible = pending + sleeping. We split them in the log so a user
        # can tell "0 eligible but 1 sleeping" (= wait, all good) from
        # "0 eligible, 0 sleeping" (= done, nothing left to do).
        #
        # When this coordinator has a subset, both counts are scoped to it
        # so the log reflects this coordinator's view, not the global pool.
        eligible_rows = db.get_pending_accounts(9999, exclude_sleeping=True)
        if self.accounts_subset is not None:
            eligible_rows = [
                r for r in eligible_rows
                if r["username"] in self.accounts_subset
            ]
            sleeping = db.count_sleeping_accounts(
                subset=list(self.accounts_subset)
            )
        else:
            sleeping = db.count_sleeping_accounts()
        active_names = list(self.active.keys())
        log.info(
            f"[{self.mode}] Active: {len(self.active)} {active_names} | "
            f"Eligible now: {len(eligible_rows)} | Sleeping: {sleeping}"
        )
