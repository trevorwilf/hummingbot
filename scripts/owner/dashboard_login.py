"""Writes the login of the Dashboard. The owner runs it on the NAS and types the password, which is never shown and only stored as a hash.

    docker run --rm -it --network none --entrypoint /opt/conda/envs/dashboard/bin/python \\
        -v <folder of the dashboard on the share>:/login -v <this file>:/dashboard_login.py:ro <image of the dashboard> /dashboard_login.py

It asks for a user name and twice for a password, and replaces /login/credentials.yml. The file of before is kept beside it once.
"""

import getpass
import os
import re
import secrets
import sys
from pathlib import Path

import bcrypt
import yaml

FILE = Path(os.environ.get("DASHBOARD_LOGIN_FILE", "/login/credentials.yml"))


def content(user, password):
    """What the Dashboard reads (frontend/st_utils.py, streamlit-authenticator)."""
    return {
        "credentials": {"usernames": {user: {
            "email": f"{user}@localhost", "name": user, "logged_in": False,
            "password": bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")}}},
        "cookie": {"name": "hummingbot_dashboard", "key": secrets.token_hex(32), "expiry_days": 0},
        "pre-authorized": {"emails": []},
    }


def main():
    user = input("User name: ").strip()
    if not re.fullmatch(r"[a-z0-9_-]{3,40}", user):
        return "The user name needs 3 to 40 characters: small letters, digits, _ and -."
    password = getpass.getpass("Password (it is not shown): ")
    if len(password) < 12 or len(password.encode("utf-8")) > 72:
        return "The password needs at least 12 characters, and at most 72 bytes."
    if password != getpass.getpass("The same password again: "):
        return "The two passwords are not the same. Nothing was changed."
    before = FILE.with_name(FILE.name + ".before")
    if FILE.exists() and not before.exists():
        before.write_bytes(FILE.read_bytes())
        before.chmod(0o600)
    # Written in place: the container of the Dashboard has this very file mounted
    with open(FILE, "w", encoding="utf-8") as file:
        yaml.safe_dump(content(user, password), file, sort_keys=False)
    FILE.chmod(0o600)
    print("The login was written. The Dashboard reads it at the next visit.")
    return None


if __name__ == "__main__":
    sys.exit(main())
