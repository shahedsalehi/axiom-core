"""The one connection error that is never the provider's fault.

A backend running in a container with a loopback base URL is talking to itself. The raw
"connection refused" from that mistake cost a support round trip, so the message now names
it. These tests pin the hint to the exact conditions — container, loopback host — so it
cannot fire on a normal provider error and cannot be lost if the phrase is refactored.
"""

from __future__ import annotations

import app.agent.llm as llm


def test_a_loopback_url_inside_a_container_gets_a_hint(monkeypatch):
    monkeypatch.setattr(llm.os.path, "exists", lambda p: p == "/.dockerenv")
    hint = llm._loopback_in_container_hint(
        "http://127.0.0.1:8080/v1/chat/completions", "connection refused"
    )
    assert "127.0.0.1 is the container" in hint
    assert "host.docker.internal" in hint


def test_the_same_url_on_the_host_gets_no_hint(monkeypatch):
    """A native run legitimately talks to 127.0.0.1."""
    monkeypatch.setattr(llm.os.path, "exists", lambda p: False)
    assert llm._loopback_in_container_hint("http://127.0.0.1:8080/v1", "refused") == ""


def test_a_remote_url_gets_no_hint(monkeypatch):
    monkeypatch.setattr(llm.os.path, "exists", lambda p: p == "/.dockerenv")
    assert llm._loopback_in_container_hint("https://api.openai.com/v1", "refused") == ""
    assert llm._loopback_in_container_hint("http://192.168.65.254:8080/v1", "refused") == ""


def test_localhost_and_ipv6_loopback_are_recognised(monkeypatch):
    monkeypatch.setattr(llm.os.path, "exists", lambda p: p == "/.dockerenv")
    assert "container" in llm._loopback_in_container_hint("http://localhost:1234/v1", "x")
    assert "container" in llm._loopback_in_container_hint("http://[::1]:1234/v1", "x")


def test_the_hint_never_raises_on_a_malformed_url(monkeypatch):
    monkeypatch.setattr(llm.os.path, "exists", lambda p: p == "/.dockerenv")
    assert llm._loopback_in_container_hint("not a url", "x") == ""
