"""Fallback: log in to Garmin on your own computer and print tokens for Railway.

Use this only if the /setup page on Railway fails (e.g. Garmin blocks the login from
Railway's datacenter IP).

    pip install garminconnect curl_cffi
    python scripts/garmin_login.py

Copy the printed JSON into the Railway variable GARMIN_TOKENS and redeploy. The JSON
contains a refresh token: treat it like a password.
"""

from getpass import getpass

from garminconnect import Garmin


def main() -> None:
    email = input("Garmin e-mail: ").strip()
    password = getpass("Garmin password: ")
    garmin = Garmin(email, password, prompt_mfa=lambda: input("MFA code: ").strip())
    garmin.login()
    print(f"\nLogged in as {garmin.get_full_name()}.\n\nGARMIN_TOKENS value:\n")
    print(garmin.client.dumps())


if __name__ == "__main__":
    main()
