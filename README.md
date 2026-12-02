# NIFTY V6 paper bot: free cloud setup

**This is a paper bot: it places no orders.** There is no order code anywhere in this folder. It watches live prices on NIFTY expiry days and records what V6 would have done:

1. At 09:20, sell the ATM call and the ATM put.
2. Stop each leg out if its price reaches 1.25× the entry.
3. Close whatever is still open at 15:15.

For every leg it logs two fills:
- the **backtest-style** fill, the same rule the research used;
- the **real** fill, meaning the bid when selling and the ask when buying back, at that moment.

Over 8–10 expiries, the gap between those two tells us whether the strategy survives real-world fills.

## What happens each weekday (automatic)
| IST | Step |
|---|---|
| 08:47 | GitHub starts the morning job and logs in to Breeze headlessly with your TOTP. |
| 09:15 | The bot checks whether today is a NIFTY expiry. If not, it exits after about 2 minutes. |
| 09:20 | It takes the paper straddle, then streams prices over Breeze's websocket. It prints a status line every 30 s. |
| 12:00 | It saves its state, because of GitHub's 6-hour job limit. The afternoon job logs in again and resumes. |
| 15:15 | It closes the remaining legs and appends a line to `paper/ledger.csv`. |

The day's log, result and ticks are committed to `paper/`, so you can read them in the GitHub app on your phone.

## One-time setup (about 15 minutes; you do this, Claude never handles your password)
1. **Create the repository.** On github.com: **New repository** → name it `paperbot` → **Private** → Create.
2. **Upload the files.** Click "uploading an existing file" and drag in everything from this folder, including the `.github` folder. If the browser skips `.github`, create `.github/workflows/paperbot.yml` by hand and paste in its contents.
3. **Add the secrets.** Go to **Settings → Secrets and variables → Actions → New repository secret** and add five:
   - `BREEZE_API_KEY`
   - `BREEZE_API_SECRET`
   - `BREEZE_USER_ID`: your ICICI login id
   - `BREEZE_PASSWORD`
   - `BREEZE_TOTP_SECRET`: the base32 secret from your authenticator QR (the same value as `TotpSecret` in `loginCred1.py`)
4. **Test it.** Go to **Actions → paperbot → Run workflow**. On a non-expiry day it should log in and print "not a NIFTY expiry day". That proves the login works from the cloud.

## Cost
| Item | Minutes per month |
|---|---|
| Free allowance on a private repo | 2,000 |
| Expiry days (about 4.3 × 6.5 h) | ~1,700 |
| Other weekdays (about 2 min each) | ~40 |

If you ever run out, make the repo public: minutes become unlimited, and your secrets stay hidden even then.

## Risks you are accepting with fully automatic login
- **Your password and TOTP secret live in GitHub Secrets.** They are encrypted and never shown in logs. But anyone who takes over your GitHub account could use them to log in to ICICI. Turn on GitHub two-factor authentication.
- **ICICI may challenge or block logins from GitHub's US servers.** The first test run will show whether it does.
- **GitHub's scheduled start can run 5–30 minutes late at busy times.** If the job starts after 09:21, that day is skipped (logged, never traded late).

## Any Linux VM instead of GitHub (no 6-hour limit)
```
pip install -r requirements.txt     # also install chromium + chromedriver
# crontab (server clock in IST):
47 8 * * 1-5  cd ~/paperbot && BREEZE_API_KEY=... python run_cloud.py >> paper/cron.log 2>&1
```
