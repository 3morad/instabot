"""
main.py — entry point.

Default: launches the GUI.

CLI flags (headless):
  --no-ui                         run without GUI (uses accounts.txt + config.py)
  --accounts  <file>              custom accounts file
  --batch-size <n>                override batch size
  --single    <username> <id>     run a single account directly
  --status                        print account states from DB
"""
import argparse
import multiprocessing
import sys


def cmd_ui():
    from ui.app import launch
    launch()


def cmd_run(args):
    import data.db as db
    from coordinator import Coordinator
    db.init_db()
    c = Coordinator(accounts_file=args.accounts, batch_size=args.batch_size)
    c.run()


def cmd_single(args):
    import data.db as db
    from worker import run_account
    db.init_db()
    username, adspower_id = args.single
    # Insert/upsert just enough so the worker has a row to update
    from data.db import _connect
    with _connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO accounts (username, adspower_id) VALUES (?, ?)",
            (username, adspower_id),
        )
        conn.commit()
    run_account(username, adspower_id)


def _normalize_profile_url(raw: str) -> str:
    raw = (raw or "").strip()
    if raw.startswith("http"):
        return raw
    handle = raw.strip("/").lstrip("@")
    return f"https://www.instagram.com/{handle}/"


def _resolve_account_for_one_shot(username: str, args):
    import data.db as db
    db.init_db()
    db.load_accounts_from_file(args.accounts)

    username = username.lstrip("@")
    if getattr(args, "adspower_id", None):
        from data.db import _connect
        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO accounts (username, adspower_id)
                VALUES (?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    adspower_id = excluded.adspower_id
                """,
                (username, args.adspower_id),
            )
            conn.commit()

    acct = db.get_account(username)
    if not acct:
        raise SystemExit(
            f"No account row for @{username}. Add it to accounts.txt first, "
            f"or pass --adspower-id ADSPOWER_PROFILE_ID."
        )
    return acct


def cmd_scrape_followers(args):
    """Run follower scraping as a standalone one-shot without opening the UI."""
    if args.scrape_followers:
        username, profile_url = args.scrape_followers
        mode = "single"
    else:
        username = args.scrape_saved_profiles
        profile_url = None
        mode = "saved"

    acct = _resolve_account_for_one_shot(username, args)

    from worker import _make_logger
    from core.bot import InstagramBot, CheckpointDetected
    from tasks.follower_scrape import scrape_followers_at, run_scrape_target_profiles
    from config import DRY_RUN

    log = _make_logger(acct["username"])
    bot = InstagramBot(
        acct["username"], acct["adspower_id"], log, dry_run=DRY_RUN,
    )

    try:
        bot.open_browser()
        if not bot.is_logged_in():
            log.error("Not logged in - aborting follower scrape")
            return

        if mode == "single":
            target = _normalize_profile_url(profile_url)
            log.info(f"Standalone follower scrape started - target: {target}")
            new_count = scrape_followers_at(bot, target)
        else:
            max_profiles = max(1, int(args.max_profiles or 1))
            log.info(
                f"Standalone saved-profile scrape started - max_profiles={max_profiles}"
            )
            new_count = run_scrape_target_profiles(
                bot, max_profiles=max_profiles,
            )

        log.info(f"Standalone follower scrape complete - {new_count} new")
    except CheckpointDetected as c:
        log.error(f"Checkpoint during follower scrape: {c}")
    except Exception as e:
        log.exception(f"Follower scrape error: {e}")
    finally:
        try:
            bot.close_browser()
        except Exception:
            pass


def cmd_status(args):
    """Pretty-print all accounts and their current state. Useful when running
    headless and you want a quick view of progress without opening the GUI."""
    import data.db as db
    db.init_db()
    rows = db.get_all_accounts()
    if not rows:
        print("No accounts in database yet.")
        return

    header = (
        f"{'USERNAME':<22} {'ADSPOWER_ID':<16} {'STATE':<22} "
        f"{'WARM':<5} {'COOLDOWN_UNTIL':<22} UPDATED"
    )
    print(header)
    print("-" * len(header))
    for r in rows:
        warm = "yes" if r.get("warmup_done") else "no"
        cooldown = (r.get("cooldown_until") or "-")[:22]
        print(
            f"{r['username']:<22} "
            f"{r['adspower_id']:<16} "
            f"{r['state']:<22} "
            f"{warm:<5} "
            f"{cooldown:<22} "
            f"{r.get('updated_at') or ''}"
        )


def main():
    parser = argparse.ArgumentParser(description="InstaBot v1")
    parser.add_argument("--no-ui",      action="store_true", help="Run headless (no GUI)")
    parser.add_argument("--accounts",   default="accounts.txt")
    parser.add_argument("--batch-size", type=int, default=15)
    parser.add_argument("--single",     nargs=2, metavar=("USERNAME", "ADSPOWER_ID"))
    parser.add_argument("--status",     action="store_true")
    scrape = parser.add_mutually_exclusive_group()
    scrape.add_argument(
        "--scrape-followers", nargs=2,
        metavar=("USERNAME", "PROFILE_URL_OR_HANDLE"),
        help="Run one follower scrape for one profile target, then exit",
    )
    scrape.add_argument(
        "--scrape-saved-profiles", metavar="USERNAME",
        help="Run follower scraping from saved profile targets, then exit",
    )
    parser.add_argument(
        "--adspower-id",
        help="AdsPower profile ID override for one-shot follower scraping",
    )
    parser.add_argument(
        "--max-profiles", type=int, default=1,
        help="How many saved profile targets to scrape with --scrape-saved-profiles",
    )
    args = parser.parse_args()

    if args.status:
        cmd_status(args)
    elif args.scrape_followers or args.scrape_saved_profiles:
        cmd_scrape_followers(args)
    elif args.single:
        cmd_single(args)
    elif args.no_ui:
        cmd_run(args)
    else:
        cmd_ui()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
