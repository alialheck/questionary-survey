"""Prints the hash of a password for ADMIN_PASSWORD_HASH, so the plain
password never has to be stored anywhere. Run from backend/:

    python -m scripts.hash_password
"""

import getpass
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.auth import MIN_PASSWORD_LENGTH, hash_password  # noqa: E402

if __name__ == "__main__":
    password = getpass.getpass("Admin password: ")
    if len(password) < MIN_PASSWORD_LENGTH or password != getpass.getpass("Again: "):
        sys.exit(f"Not the same twice, or shorter than {MIN_PASSWORD_LENGTH} characters.")
    print(hash_password(password))
