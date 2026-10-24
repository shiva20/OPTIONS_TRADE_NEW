"""
Kite Connect daily login flow.

Kite access tokens expire every day (~6am IST rollover), so this needs to run
each morning before the bot starts. This version does a manual paste-the-token
step, which is the safest option - it doesn't require storing your Zerodha
password/TOTP secret anywhere. If you later want to fully automate this step,
research storing your TOTP secret securely (e.g. a secrets manager, not a
plain file) and understand you're trading convenience for a larger attack
surface on your trading account.
"""
from kiteconnect import KiteConnect
import config


def get_kite_session():
    kite = KiteConnect(api_key=config.KITE_API_KEY)

    # Try reusing today's token first.
    try:
        with open(config.KITE_ACCESS_TOKEN_FILE) as f:
            access_token = f.read().strip()
        kite.set_access_token(access_token)
        kite.profile()  # cheap call that fails if the token is stale
        return kite
    except Exception:
        pass  # token missing/expired - fall through to a fresh login

    print("Log in here, then copy the request_token from the redirect URL:")
    print(kite.login_url())
    request_token = input("Paste request_token: ").strip()

    data = kite.generate_session(request_token, api_secret=config.KITE_API_SECRET)
    kite.set_access_token(data["access_token"])

    with open(config.KITE_ACCESS_TOKEN_FILE, "w") as f:
        f.write(data["access_token"])

    return kite
