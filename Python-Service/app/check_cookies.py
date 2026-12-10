"""
Checks what the backend sends at login and whether the session cookie works.
Run from the backend folder with the venv active:

    python check_cookies.py you@example.com
    python check_cookies.py you@example.com --base http://localhost:8000 --origin http://localhost:4200

The password is asked for interactively and is never printed. Token values are never printed.
"""
import argparse
import getpass
import sys

import httpx


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("email")
    parser.add_argument("--base", default="http://localhost:8000", help="Backend base URL")
    parser.add_argument("--origin", default="http://localhost:4200", help="Frontend origin sent as the Origin header")
    args = parser.parse_args()
    password = getpass.getpass("Password: ")

    with httpx.Client(base_url=args.base, timeout=30.0) as client:
        csrf = client.get("/api/auth/csrf")
        print(f"csrf:    {csrf.status_code}")

        login = client.post(
            "/api/auth/login",
            json={"email": args.email, "password": password},
            headers={"Origin": args.origin, "X-CSRF-Token": csrf.json().get("csrf_token", "")},
        )
        body = login.json() if login.headers.get("content-type", "").startswith("application/json") else {}
        print(f"login:   {login.status_code}  success={body.get('success')}  mfa_required={body.get('mfa_required')}")
        if login.status_code != 200:
            print(f"         detail={body.get('detail')}")
            return 1

        print("cookies set by login:")
        for header in login.headers.get_list("set-cookie"):
            name, _, rest = header.partition("=")
            attrs = "; ".join(part.strip() for part in rest.split(";")[1:])
            print(f"  {name:<24} {attrs}")

        if body.get("mfa_required"):
            print("\nThis account has a verified authenticator: only pending MFA cookies are issued until the code is verified.")
            return 0

        session = client.get("/api/auth/session", headers={"Origin": args.origin})
        print(f"\nsession: {session.status_code}")
        connections = client.get("/api/crm/connections", headers={"Origin": args.origin})
        print(f"crm/connections: {connections.status_code}")
        if session.status_code != 200 or connections.status_code != 200:
            print("The server issued cookies but rejected them on the next call; check the backend log for the reason.")
            return 1
        print("Server side is fine. If the browser still gets 401, the browser is dropping or not sending the cookies.")
    return 0


if __name__ == "__main__":
    sys.exit(main())