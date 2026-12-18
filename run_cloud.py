"""Cloud entry point: log in to Breeze headlessly, then run the seven-strategy PAPER bot (live7.py).
There is no order code anywhere in this repository.

    python run_cloud.py --until 12:30     # morning job: stop and save state at 12:30
    python run_cloud.py --resume          # afternoon job: continue to 15:30, write results
    python run_cloud.py                   # whole day in one go (hosts without a job time limit)
    python run_cloud.py --check           # login test only
"""
import os, sys
os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.getcwd())
args = sys.argv[1:]


def login():
    import breeze_login_auto as bla
    print("logging in to Breeze (headless) ...", flush=True)
    tok = bla.get_session_token(force_refresh=True)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{tok}")          # hide the day's token in GitHub logs
    os.environ["BREEZE_SESSION"] = tok
    print("login OK", flush=True)


if "--check" in args:
    login()
    from breeze_connect import BreezeConnect
    b = BreezeConnect(api_key=os.environ["BREEZE_API_KEY"])
    b.generate_session(api_secret=os.environ["BREEZE_API_SECRET"], session_token=os.environ["BREEZE_SESSION"])
    print("CHECK PASSED: Breeze login works from this machine.", flush=True)
    sys.exit(0)

import live7
ok, why = live7.active_today()
print(why, flush=True)
if not ok:
    sys.exit(0)
login()
live7.run(until=args[args.index("--until") + 1] if "--until" in args else None, resume="--resume" in args)
