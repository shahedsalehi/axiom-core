"""Smoke-test a disposable Core desk with a fresh test account."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

from playwright.sync_api import expect, sync_playwright


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=5173)
    parser.add_argument("--channel", help="use an installed browser channel, such as chrome")
    parser.add_argument("--username", required=True)
    parser.add_argument("--screenshot", type=Path, help="save the synthetic report and its outline")
    args = parser.parse_args()
    initial_password = os.environ["AXIOM_UI_TEST_PASSWORD"]
    new_password = secrets.token_urlsafe(24)
    example = Path(__file__).with_name("reproduce-swing-example.py")
    report = subprocess.check_output([sys.executable, str(example)], text=True)
    errors = []
    failed_api = []

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=args.channel)
        page = browser.new_page(
            base_url=f"http://127.0.0.1:{args.port}",
            viewport={"width": 1440, "height": 1000},
        )
        page.on("pageerror", lambda error: errors.append(f"{page.url}: {error.stack or error}"))
        page.on("response", lambda response: failed_api.append(
            f"{response.status} {response.url}"
        ) if "/api/" in response.url and response.status >= 400 else None)
        page.goto("/login")
        page.get_by_label("Username").fill(args.username)
        page.get_by_label("Password", exact=True).fill(initial_password)
        with page.expect_response(lambda response: response.url.endswith("/api/auth/login")) as login:
            page.get_by_role("button", name="Sign in").click()
        assert login.value.ok, f"Browser login failed with HTTP {login.value.status}"
        expect(page).to_have_url(re.compile(r"/password\?"))
        page.get_by_label("Current password").fill(initial_password)
        page.get_by_label("New password", exact=True).fill(new_password)
        page.get_by_label("Confirm new password").fill(new_password)
        page.locator("form button[type=submit]").click()
        expect(page.get_by_label("Current password")).to_have_count(0)

        page.goto("/today")
        expect(page.get_by_role("heading", name="Position review")).to_be_visible()
        page.goto("/jobs")
        expect(page.get_by_role("heading", name="Scheduled")).to_be_visible()
        page.goto("/stock-research")
        expect(page.get_by_role("heading", name="Stock Research")).to_be_visible()
        page.goto("/plugins")
        expect(page.get_by_role("heading", name="Plugins")).to_be_visible()
        page.goto("/chat")
        composer = page.get_by_placeholder(re.compile("Type / for commands"))
        expect(composer).to_be_visible()
        composer.fill("/")
        expect(page.get_by_role("listbox", name="Slash commands")).to_be_visible()

        title = "Synthetic swing research example"
        response = page.request.post("/api/plans", data={"title": title, "report": report})
        assert response.ok, f"Plan creation failed with HTTP {response.status}"
        plan_id = response.json()["id"]
        page.goto("/plans")
        expect(page.get_by_text(title, exact=True).first).to_be_visible()
        page.goto(f"/plans/{plan_id}")
        expect(page.get_by_role("cell", name="11.50", exact=True)).to_be_visible()
        outline = page.get_by_text("On this page", exact=True)
        expect(outline).to_be_visible()

        with page.expect_download() as downloaded:
            page.get_by_role("button", name="Export research").click()
        exported = json.loads(downloaded.value.path().read_text(encoding="utf-8"))
        assert "11.50" in json.dumps(exported), "Export is missing the example result"
        assert not errors, "Browser errors: " + "\n".join(errors + failed_api)
        assert not failed_api, "Unexpected API responses: " + "\n".join(failed_api)
        if args.screenshot:
            outline.locator("../..").screenshot(path=args.screenshot, animations="disabled")
        print("Passed first login, Today, Jobs, Plans, report table and outline, and export.")


if __name__ == "__main__":
    main()
