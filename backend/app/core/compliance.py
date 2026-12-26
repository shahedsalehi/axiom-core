"""Regulatory disclosures, CASL/CAN-SPAM headers, and legal notices for v1.0."""

from __future__ import annotations

import hashlib
import hmac
import os


def unsubscribe_signature(subscriber_id: str) -> str:
    secret = os.environ.get("AXIOM_PORTAL_SIGNING_SECRET") or ""
    if not secret:
        raise ValueError("Newsletter signing secret is unavailable")
    return hmac.new(secret.encode(), f"newsletter-opt-out:{subscriber_id}".encode(), hashlib.sha256).hexdigest()

LEGAL_NOTICES: dict[str, dict[str, str]] = {
    "publishers_exclusion": {
        "title": "Publisher's Exclusion & Impersonal Research Notice",
        "body": (
            "Axiom Research publishes bona fide, impersonal, general-circulation financial research "
            "and macroeconomic analysis on a regular schedule. Nothing published on the Axiom Portal "
            "or in email editions constitutes personalized investment advice, a fiduciary relationship, "
            "or a solicitation to buy or sell any security."
        ),
    },
    "hypothetical_performance": {
        "title": "Hypothetical & Simulated Performance Disclosure",
        "body": (
            "Backtests, walk-forward tests, Monte Carlo draws, shadow-idea simulations, and DSGE-ABM "
            "macro scenario forks have inherent limitations, do not reflect actual trading of subscriber "
            "capital, and are not guarantees of future returns."
        ),
    },
    "no_front_running": {
        "title": "No Front-Running & Conflict Disclosure Policy",
        "body": (
            "Every published edition carries an automated, timestamped direction-only disclosure table "
            "stating whether the operator holds a core or active position in covered securities. "
            "Operators do not accept issuer compensation for coverage."
        ),
    },
    "privacy_and_messaging": {
        "title": "CAN-SPAM / CASL / GDPR / PIPEDA Compliance",
        "body": (
            "Subscribers may export their personal data (GET /api/portal/privacy/export), "
            "delete their account (DELETE /api/portal/privacy/account), or opt out of mailings "
            "in one click via RFC 8058 List-Unsubscribe."
        ),
    },
}


def rfc8058_unsubscribe_headers(unsubscribe_url: str) -> dict[str, str]:
    """Generate RFC 8058 one-click List-Unsubscribe email headers for CAN-SPAM / CASL compliance."""
    url = str(unsubscribe_url or "").strip()
    if not url:
        return {}
    return {
        "List-Unsubscribe": f"<{url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
