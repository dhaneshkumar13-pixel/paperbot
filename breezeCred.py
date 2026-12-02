# Cloud credential shim: every value comes from environment variables (host secrets).
# Nothing secret is stored in this file. breeze_login_auto.py reads these names.
import os

BreezeApiKey = os.environ.get("BREEZE_API_KEY", "")
BreezeSecretKey = os.environ.get("BREEZE_API_SECRET", "")
BreezeUserId = os.environ.get("BREEZE_USER_ID", "")
BreezePassword = os.environ.get("BREEZE_PASSWORD", "")
BreezeTotpKey = os.environ.get("BREEZE_TOTP_SECRET", "")
BreezeSessionToken = ""
