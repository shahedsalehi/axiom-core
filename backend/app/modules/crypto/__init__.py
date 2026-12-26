"""Crypto market module (backend).

Exposes ``router`` (a FastAPI APIRouter with prefix ``/api``) that main.py
includes directly, next to the other direct router includes. Domain logic
lives in :mod:`app.modules.crypto.summary`.
"""
