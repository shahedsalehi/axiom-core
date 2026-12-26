"""Create an Axiom account — the admin bootstrap and a recovery path.

Usage (from ``backend/``):

    python -m app.core.create_user <username> --must-change
    python -m app.core.create_user member --password 'chosen-password'
    python -m app.core.create_user <username> --role admin --db path/to/axiom.db

Accounts live in the SQLite database (the ``users`` table) — the same store as
everything else in the app, so there is no ``users.json`` any more.

The first account created is granted **admin** automatically: without it there
would be nobody able to manage users, and enabling auth would lock the instance.
Add ``--must-change`` so the password typed here has to be replaced at first
login (recommended for the admin bootstrap).

Refuses duplicate usernames and empty passwords.
Exit codes: 0 created, 1 refused (duplicate/store error), 2 usage error.
"""

from __future__ import annotations

import argparse
import getpass
import sys

from app.core.accounts import ROLE_ADMIN, ROLE_MEMBER, UserStore


def main(argv: list[str] | None = None, *, store: UserStore | None = None) -> int:
    """CLI entrypoint. Returns a process exit code (also usable from tests)."""
    parser = argparse.ArgumentParser(
        prog="python -m app.core.create_user",
        description="Create an Axiom account (scrypt-hashed password in the SQLite users table).",
    )
    parser.add_argument("username", help="username for the new account")
    parser.add_argument(
        "--password",
        default=None,
        help="supply the password non-interactively (otherwise prompts via getpass)",
    )
    parser.add_argument(
        "--role",
        default=None,
        choices=(ROLE_ADMIN, ROLE_MEMBER),
        help="account role (default: admin for the first account ever, else member)",
    )
    parser.add_argument("--display-name", default="", help="friendly name shown in the UI")
    parser.add_argument(
        "--must-change",
        action="store_true",
        help="require a password change at first login",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="alternate database file (default: the application database)",
    )
    parser.add_argument("--path", default=None, help="deprecated alias for --db")
    args = parser.parse_args(argv)

    username = args.username.strip()
    if not username:
        print("error: username must not be blank", file=sys.stderr)
        return 2

    password = (
        args.password
        if args.password is not None
        else getpass.getpass(f"Password for {username!r}: ")
    )
    if not password:
        print("error: password must not be empty", file=sys.stderr)
        return 2

    st = store if store is not None else UserStore(db_path=args.db or args.path)
    # The first account has to be an admin, or nobody could administer anything.
    role = args.role or (ROLE_ADMIN if st.count() == 0 else ROLE_MEMBER)

    if not st.create(
        username,
        password,
        role=role,
        display_name=args.display_name,
        must_change=args.must_change,
    ):
        print(f"error: user {username!r} already exists", file=sys.stderr)
        return 1

    target = st.db_path if st.db_path is not None else "the application database"
    print(f"user {username!r} created ({role}) in {target}")
    if args.must_change:
        print("a password change is required at first login")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
