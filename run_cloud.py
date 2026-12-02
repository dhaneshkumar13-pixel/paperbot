"""Cloud entry point: log in to Breeze headlessly, then run the PAPER bot. No orders exist in this code.

    python run_cloud.py --until 12:00     # morning job: login, 09:20 entry, save state at noon
    python run_cloud.py --resume          # afternoon job: login again, resume, exit 15:15, write ledger
    python run_cloud.py                   # whole day in one go (hosts without a job time limit)
"""
import os, sys, datetime as dt
from zoneinfo import ZoneInfo

os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.getcwd())
IST = ZoneInfo("Asia/Kolkata")
args = sys.argv[1:]
resume = "--resume" in args
until = args[args.index("--until") + 1] if "--until" in args else None

today = dt.datetime.now(IST)
if "--check" in args:                      # login-only test, any day/time
    import breeze_login_auto as bla
    from breeze_connect import BreezeConnect
    print("CHECK: logging in to Breeze (headless) ...", flush=True)
    tok = bla.get_session_token(force_refresh=True)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{tok}")
    b = BreezeConnect(api_key=os.environ["BREEZE_API_KEY"])
    b.generate_session(api_secret=os.environ["BREEZE_API_SECRET"], session_token=tok)
    print("CHECK PASSED: Breeze login works from this machine. The bot is ready for the next expiry.", flush=True)
    sys.exit(0)
if today.weekday() >= 5:
    print("weekend - nothing to do")
    sys.exit(0)
if resume and not os.path.exists(os.path.join(os.environ.get("PAPER_DIR", "paper"), f"{today.date()}_state.json")):
    print("no morning state for today - not an expiry day or no trade. Exiting without logging in.")
    sys.exit(0)

import breeze_login_auto as bla
print("logging in to Breeze (headless) ...", flush=True)
token = bla.get_session_token(force_refresh=True)
if os.environ.get("GITHUB_ACTIONS"):
    print(f"::add-mask::{token}")          # hide the day's token in GitHub logs
os.environ["BREEZE_SESSION"] = token
print("login OK", flush=True)

import paperbot
paperbot.live(until=until, resume=resume)
