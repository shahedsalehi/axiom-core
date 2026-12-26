"""The prompt registry (feature #93): versioning, rendering and safe degradation.

The registry sits between a human's edit and a research run, so these tests pin
the properties that make an edit *safe*:

- version 0 is the shipped constant, immutable, and the reset target;
- resolution is DB-active → version 0, so a corrupt row degrades to the shipped
  prompt rather than blanking one;
- rendering reports a placeholder the caller forgot instead of raising;
- ``replace``-mode prompts (the tool protocol, whose body embeds literal JSON) are
  substituted without ``format`` ever touching the braces a model is meant to copy;
- resolution never raises, because every call site is inside a research loop.
"""

from __future__ import annotations

import pytest

from app.agent.prompts import (
    BUILTIN_VERSION,
    PromptRegistry,
    active_body,
    builtin_catalogue,
    prompt_registry,
    reset_builtin_cache,
    reset_registry,
)
from app.audit.store import AuditStore


@pytest.fixture
def reg(tmp_path, monkeypatch):
    """A registry backed by a private ledger, plus the singleton rewired."""
    store = AuditStore(db_path=tmp_path / "axiom.db")
    from app.audit import store as store_mod

    monkeypatch.setattr(store_mod, "audit_store", lambda: store)
    store_mod.reset_store()
    reset_registry()
    reset_builtin_cache()
    registry = PromptRegistry(store=store)
    monkeypatch.setattr("app.agent.prompts.prompt_registry", lambda: registry)
    return registry


# ------------------------------------------------------------------ catalogue --


def test_every_shipped_prompt_is_addressable(reg):
    """The catalogue is the contract: if a prompt is missing here, the UI cannot
    show it and a report cannot cite its version."""
    catalogue = builtin_catalogue()
    for expected in (
        "agent.system", "agent.tool_protocol",
        "brief.morning", "brief.weekly", "brief.crypto", "brief.parse",
        "critic.system",
        "debate.bull", "debate.bear", "debate.manager",
        "risk.triad",
        "panel.moderator", "panel.role.bull", "panel.role.bear",
        "panel.role.neutral", "panel.role.researcher",
        "planner.system", "earnings.summary", "earnings.sentiment",
    ):
        assert expected in catalogue, f"{expected} missing from the catalogue"
        assert catalogue[expected].body.strip(), f"{expected} has an empty body"
        assert catalogue[expected].label, f"{expected} has no label"
        assert catalogue[expected].kind, f"{expected} has no kind"


def test_the_catalogue_is_cached_but_resettable(reg):
    first = builtin_catalogue()
    assert builtin_catalogue() is first  # cached
    reset_builtin_cache()
    second = builtin_catalogue()
    assert second is not first
    assert set(second) == set(first)


def test_list_marks_everything_as_builtin_initially(reg):
    listed = reg.list()
    assert len(listed) == len(builtin_catalogue())
    assert all(t["active_version"] == BUILTIN_VERSION for t in listed)
    assert not any(t["customized"] for t in listed)


# ------------------------------------------------------------------- versions --


def test_version_zero_is_the_shipped_body_and_cannot_be_written(reg):
    info = reg.get("critic.system")
    assert info["builtin"]["version"] == BUILTIN_VERSION
    assert info["active"]["version"] == BUILTIN_VERSION
    assert info["builtin"]["body"] == info["active"]["body"]
    assert info["builtin"]["sha"] == info["active"]["sha"]
    # version 0 is synthesised from the constant, never a row
    assert reg.version_body("critic.system", 0) == info["builtin"]["body"]


def test_versions_always_include_the_builtin(reg):
    versions = reg.versions("critic.system")
    assert versions[-1]["version"] == BUILTIN_VERSION
    assert versions[-1]["builtin"] is True
    assert versions[-1]["sha"]


def test_publish_appends_a_version_and_activates_it(reg):
    out = reg.publish("critic.system", "EDITED BODY", change_note="tighter", author="alice")
    assert out["version"] == 1
    assert out["active"] is True
    assert out["sha"]

    info = reg.get("critic.system")
    assert info["active"]["version"] == 1
    assert info["active"]["body"] == "EDITED BODY"
    assert info["customized"] is True
    assert info["builtin"]["body"] != "EDITED BODY"  # the builtin is untouched

    versions = reg.versions("critic.system")
    assert [v["version"] for v in versions] == [1, 0]
    assert versions[0]["change_note"] == "tighter"
    assert versions[0]["author"] == "alice"


def test_versions_increment_monotonically(reg):
    reg.publish("critic.system", "one")
    reg.publish("critic.system", "two")
    reg.publish("critic.system", "three")
    assert [v["version"] for v in reg.versions("critic.system")] == [3, 2, 1, 0]
    assert reg.body("critic.system") == "three"


def test_body_is_stored_verbatim(reg):
    """The body is the artifact being published; normalising it would make the
    record a lie."""
    body = "  leading and trailing  \n\n{today}  \n"
    reg.publish("brief.morning", body)
    assert reg.version_body("brief.morning", 1) == body


def test_publish_can_leave_the_active_version_alone(reg):
    reg.publish("critic.system", "v1 body")
    reg.publish("critic.system", "candidate, not activated", activate=False)
    info = reg.get("critic.system")
    assert info["active"]["version"] == 1
    assert info["active"]["body"] == "v1 body"
    # ...but the candidate is still recorded, so a test run is attributable
    assert reg.version_body("critic.system", 2) == "candidate, not activated"


def test_publish_rejects_an_empty_body(reg):
    with pytest.raises(ValueError):
        reg.publish("critic.system", "")
    with pytest.raises(ValueError):
        reg.publish("critic.system", "   \n  ")
    with pytest.raises(ValueError):
        reg.publish("critic.system", None)  # type: ignore[arg-type]


def test_activate_switches_versions_including_back_to_builtin(reg):
    reg.publish("critic.system", "v1")
    reg.publish("critic.system", "v2")
    assert reg.body("critic.system") == "v2"
    reg.activate("critic.system", 1)
    assert reg.body("critic.system") == "v1"
    reg.activate("critic.system", BUILTIN_VERSION)
    assert reg.body("critic.system") == reg.get("critic.system")["builtin"]["body"]


def test_activate_rejects_an_unknown_version(reg):
    with pytest.raises(ValueError):
        reg.activate("critic.system", 99)


def test_reset_returns_to_builtin_but_keeps_the_history(reg):
    """An audit trail that loses the version it superseded is not an audit trail."""
    original = reg.get("critic.system")["builtin"]["body"]
    reg.publish("critic.system", "edited")
    assert reg.body("critic.system") == "edited"

    reg.reset("critic.system")
    assert reg.body("critic.system") == original
    assert reg.get("critic.system")["customized"] is False
    # the edit is still readable
    assert [v["version"] for v in reg.versions("critic.system")] == [1, 0]


def test_delete_versions_is_the_hammer(reg):
    reg.publish("critic.system", "edited")
    deleted = reg.delete_versions("critic.system")
    assert deleted == 1
    assert [v["version"] for v in reg.versions("critic.system")] == [BUILTIN_VERSION]


def test_publishing_the_unchanged_builtin_is_allowed(reg):
    """Recording the intent is legitimate; the hash simply matches version 0."""
    original = reg.get("critic.system")["builtin"]["body"]
    out = reg.publish("critic.system", original, change_note="re-affirmed")
    assert out["version"] == 1
    assert reg.get("critic.system")["active"]["sha"] == reg.get("critic.system")["builtin"]["sha"]


# ------------------------------------------------------------------ rendering --


def test_render_substitutes_declared_variables(reg):
    out = reg.render(
        "brief.morning",
        today="2026-10-15",
        snapshot="SNAP-MARKER",
        economy_block="ECON-MARKER",
    )
    assert "2026-10-15" in out.text
    assert "SNAP-MARKER" in out.text
    assert out.prompt_id == "brief.morning"
    assert out.version == BUILTIN_VERSION
    assert out.sha
    assert out.missing == ()


def test_render_reports_a_missing_placeholder_instead_of_raising(reg):
    """A KeyError mid-run would abort a brief; a hole in the prompt does not."""
    out = reg.render("brief.morning", today="2026-10-15")
    assert set(out.missing) == {"snapshot", "economy_block"}
    assert out.text  # still usable


def test_render_of_a_format_prompt_preserves_literal_json_braces(reg):
    """The briefs embed JSON examples as `{{...}}`; format() must leave them as
    single braces so the model sees valid JSON to copy."""
    out = reg.render("brief.morning", today="x", snapshot="s", economy_block="e")
    assert "## TRADE PLAN" in out.text
    assert '"symbol"' in out.text
    assert "{{" not in out.text  # doubled braces were collapsed, as format intends
    assert "{today}" not in out.text  # the placeholder was substituted


def test_render_of_a_replace_prompt_does_not_run_format(reg):
    """`agent.tool_protocol` embeds single-braced JSON and was substituted with
    str.replace. Running format() over it raises, and "fixing" it by escaping the
    braces would rewrite the JSON a model is meant to copy."""
    out = reg.render("agent.tool_protocol", tools="- backtest(symbol)")
    assert "- backtest(symbol)" in out.text
    assert "{tools}" not in out.text
    # the JSON examples survived verbatim
    assert '{"tool"' in out.text
    assert "tool_calls" in out.text


def test_render_of_a_malformed_edited_body_falls_back_to_the_raw_text(reg):
    """A stray brace in an edit must not 500 a preview or crash a run."""
    reg.publish("critic.system", "Broken {this is not valid} format")
    out = reg.render("critic.system", today="x")
    assert out.text  # something usable came back
    assert out.version == 1


def test_every_template_renders_cleanly_with_sample_values(reg):
    """A blanket check: no shipped prompt may raise or lose a placeholder."""
    problems = []
    for tid, entry in builtin_catalogue().items():
        sample = {v: "X" for v in entry.variables}
        try:
            out = reg.render(tid, **sample)
        except Exception as exc:  # noqa: BLE001
            problems.append((tid, f"raised {type(exc).__name__}: {exc}"))
            continue
        if not out.text.strip():
            problems.append((tid, "empty"))
        if out.missing:
            problems.append((tid, f"missing {out.missing}"))
    assert problems == []


def test_render_of_an_unknown_template_is_empty_not_an_exception(reg):
    out = reg.render("does.not.exist", today="x")
    assert out.text == ""
    assert out.prompt_id == "does.not.exist"


def test_render_reports_the_active_version(reg):
    reg.publish("critic.system", "EDITED", change_note="v1")
    out = reg.render("critic.system")
    assert out.version == 1
    assert out.text == "EDITED"
    # ...and the version is what a caller stamps on the call
    meta = out.as_meta()
    assert meta == {"prompt_id": "critic.system", "prompt_version": 1, "system_text": "EDITED"}


# ---------------------------------------------------------- safe degradation --


def test_a_deleted_active_version_falls_back_to_the_builtin(reg, tmp_path):
    """An active_version pointing at a vanished row must not blank the prompt."""
    reg.publish("critic.system", "edited")
    assert reg.body("critic.system") == "edited"
    # Simulate the row disappearing (a manual purge, a restore from an old backup).
    reg.store.delete_versions("critic.system")
    reg.store.set_active_version("critic.system", 1)
    original = reg.get("critic.system")["builtin"]["body"]
    assert reg.body("critic.system") == original


def test_an_unreadable_store_degrades_to_the_builtin(monkeypatch):
    """A broken database must leave the agent with its shipped prompts."""
    registry = PromptRegistry()

    class Boom:
        def list_templates(self):
            raise RuntimeError("ledger unavailable")

        def get_template(self, _tid):
            raise RuntimeError("ledger unavailable")

        def list_versions(self, _tid):
            raise RuntimeError("ledger unavailable")

        def get_version(self, _tid, _v):
            raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(PromptRegistry, "store", property(lambda self: Boom()))
    listed = registry.list()
    assert len(listed) == len(builtin_catalogue())
    out = registry.render("critic.system")
    assert out.text  # the shipped body came through
    assert out.version == BUILTIN_VERSION


def test_active_body_never_raises(monkeypatch):
    """The accessor every call site uses must return a string, always."""
    monkeypatch.setattr(
        "app.agent.prompts.prompt_registry",
        lambda: (_ for _ in ()).throw(RuntimeError("nothing works")),
    )
    assert active_body("critic.system", fallback="FALLBACK") == "FALLBACK"
    assert active_body("unknown.template", fallback="FB") == "FB"


def test_active_body_falls_back_to_the_constant_with_variables(monkeypatch):
    monkeypatch.setattr(
        "app.agent.prompts.prompt_registry",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    out = active_body("brief.morning", fallback="Hi {today} / {snapshot}", today="T", snapshot="S")
    assert out == "Hi T / S"


def test_active_body_uses_the_registry_when_it_works(reg):
    reg.publish("critic.system", "FROM THE REGISTRY")
    assert active_body("critic.system", fallback="FALLBACK") == "FROM THE REGISTRY"


# ----------------------------------------------------------------------- diff --


def test_diff_between_versions(reg):
    reg.publish("critic.system", "line one\nline two\n")
    reg.publish("critic.system", "line one\nline TWO\nline three\n")
    d = reg.diff("critic.system", 1, 2)
    assert d["identical"] is False
    assert d["added"] >= 1 and d["removed"] >= 1
    assert any("-line two" in line for line in d["unified"])
    assert any("+line TWO" in line for line in d["unified"])


def test_diff_of_a_version_against_itself_is_empty(reg):
    reg.publish("critic.system", "same")
    d = reg.diff("critic.system", 1, 1)
    assert d["identical"] is True
    assert d["unified"] == []


def test_diff_against_the_builtin_shows_the_whole_edit(reg):
    reg.publish("critic.system", "totally different")
    d = reg.diff("critic.system", BUILTIN_VERSION, 1)
    assert d["identical"] is False
    assert d["removed"] > 1  # the shipped body's lines
    assert d["added"] == 1


def test_diff_rejects_an_unknown_version(reg):
    with pytest.raises(ValueError):
        reg.diff("critic.system", 0, 42)


# --------------------------------------------------------------------- bundle --


def test_bundle_hash_is_stable_then_changes_with_the_prompt_set(reg):
    first = reg.bundle_hash()
    assert first == reg.bundle_hash()  # deterministic
    assert len(first) == 16

    reg.publish("critic.system", "edited")
    second = reg.bundle_hash()
    assert second != first

    reg.reset("critic.system")
    assert reg.bundle_hash() == first  # back to the shipped set


def test_bundle_covers_every_template(reg):
    bundle = reg.resolve_bundle()
    assert set(bundle["entries"]) == set(builtin_catalogue())
    for entry in bundle["entries"].values():
        assert entry["version"] >= 0
        assert entry["sha"]


def test_orphaned_template_rows_are_surfaced_not_hidden(reg):
    """A row for a prompt that no longer ships should be visible, so it can be
    cleaned up rather than silently accumulating."""
    reg.store.upsert_template(
        id="retired.prompt", kind="other", label="Retired", description="", variables=[]
    )
    reg.store.add_version(template_id="retired.prompt", body="old body")
    reg.store.set_active_version("retired.prompt", 1)

    listed = {t["id"]: t for t in reg.list()}
    assert "retired.prompt" in listed
    assert listed["retired.prompt"].get("orphan") is True
    info = reg.get("retired.prompt")
    assert info is not None and info.get("no_longer_shipped") is True


# ------------------------------------------------------------------ singleton --


def test_prompt_registry_is_a_singleton_that_can_be_reset(monkeypatch):
    from app.agent import prompts

    reset_registry()
    first = prompt_registry()
    assert prompt_registry() is first
    reset_registry()
    assert prompt_registry() is not first
    assert isinstance(prompts.prompt_registry(), PromptRegistry)
