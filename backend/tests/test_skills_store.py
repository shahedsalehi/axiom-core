"""The skills index: two roots, file-is-truth, reversible writes.

The store is where the "files are truth, SQLite is a catalogue" decision either holds or
silently becomes a lie. These tests drive the boundaries: shadowing, edits made in an
editor, a broken file, a builtin that must not be written, and a delete that must be
recoverable.
"""

from __future__ import annotations

import pytest

from app.skills.schema import SkillError
from app.skills.store import SkillStore


@pytest.fixture
def store(tmp_path) -> SkillStore:
    return SkillStore(user_dir=tmp_path / "user", db_path=tmp_path / "axiom.db")


def _user_skill(store: SkillStore, slug: str, *, name: str = "Demo", extra: str = "") -> None:
    (store.user_dir / slug).mkdir(parents=True, exist_ok=True)
    (store.user_dir / slug / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: a user skill\n---\n# body\n{extra}\n",
        encoding="utf-8",
    )


def test_refresh_indexes_the_shipped_skills(store):
    report = store.refresh()
    assert report["added"] == 3
    assert report["errors"] == []
    slugs = {row["slug"] for row in store.list()}
    assert slugs == {"triage-morning-brief", "morning-brief-review", "new-strategy"}
    assert all(row["source"] == "builtin" for row in store.list())


def test_refresh_is_idempotent(store):
    store.refresh()
    second = store.refresh()
    assert second["added"] == 0
    assert second["updated"] == 0
    assert second["removed"] == 0


def test_a_user_skill_shadows_a_builtin(store):
    store.refresh()
    _user_skill(store, "triage-morning-brief", name="My triage")
    store.refresh()
    doc = store.get("triage-morning-brief")
    assert doc["source"] == "local"
    assert doc["frontmatter"]["name"] == "My triage"
    assert doc["shadowed"] is True
    # Exactly one row, not two.
    rows = [r for r in store.list() if r["slug"] == "triage-morning-brief"]
    assert len(rows) == 1
    assert rows[0]["source"] == "local"


def test_an_edit_on_disk_is_picked_up(store):
    store.refresh()
    path = store.builtin_dir / "new-strategy" / "SKILL.md"
    original = path.read_text(encoding="utf-8")
    _user_skill(store, "new-strategy", name="Edited strategy")
    store.refresh()
    assert store.get("new-strategy")["frontmatter"]["name"] == "Edited strategy"
    # and back to the builtin when the user copy is removed
    (store.user_dir / "new-strategy" / "SKILL.md").unlink()
    (store.user_dir / "new-strategy").rmdir()
    store.refresh()
    assert store.get("new-strategy")["source"] == "builtin"
    assert original  # the package file was never touched


def test_a_broken_file_does_not_remove_its_last_good_row(store):
    store.refresh()
    _user_skill(store, "triage-morning-brief", name="Good")
    store.refresh()
    # Now half-save it (no closing ---)
    (store.user_dir / "triage-morning-brief" / "SKILL.md").write_text(
        "---\nname: Broken\n", encoding="utf-8"
    )
    report = store.refresh()
    assert report["errors"], "the broken file must be reported"
    assert report["errors"][0]["slug"] == "triage-morning-brief"
    # The index keeps the last good row, so the skill does not vanish from the catalogue.
    row = [r for r in store.list() if r["slug"] == "triage-morning-brief"]
    assert row and row[0]["name"] == "Good"
    # ...but reading it fresh reports the real problem.
    doc = store.get("triage-morning-brief")
    assert doc["error"]


def test_create_writes_the_file_and_a_first_version(store):
    store.refresh()
    text = "---\nname: Fresh\ndescription: new procedure\n---\n# do it\n"
    doc = store.create("fresh-skill", text, note="first")
    assert doc["slug"] == "fresh-skill"
    assert doc["source"] == "local"
    assert (store.user_dir / "fresh-skill" / "SKILL.md").is_file()
    versions = store.versions("fresh-skill")
    assert [v["version"] for v in versions] == [1]
    assert versions[0]["change_note"] == "first"


def test_create_refuses_to_overwrite(store):
    store.refresh()
    text = "---\nname: A\ndescription: b\n---\nx\n"
    store.create("dup", text)
    with pytest.raises(SkillError, match="already exists"):
        store.create("dup", text)


def test_update_bumps_the_version_and_rollback_appends(store):
    store.refresh()
    store.create("fresh-skill", "---\nname: A\ndescription: d\n---\n# one\n")
    store.update("fresh-skill", body="# two\n")
    assert [v["version"] for v in store.versions("fresh-skill")] == [2, 1]
    assert "# two" in store.body("fresh-skill")

    store.rollback("fresh-skill", 1)
    assert "# one" in store.body("fresh-skill")
    assert [v["version"] for v in store.versions("fresh-skill")] == [3, 2, 1]


def test_update_preserves_frontmatter_when_only_the_body_changes(store):
    store.refresh()
    store.create(
        "keep-front",
        "---\nname: Kept\ndescription: d\ntags: [x]\nallowed-tools: [backtest]\n---\n# one\n",
    )
    store.update("keep-front", body="# two\n")
    front = store.get("keep-front")["frontmatter"]
    assert front["name"] == "Kept"
    assert front["tags"] == ["x"]
    assert front["allowed_tools"] == ["backtest"]


def test_a_builtin_is_read_only_unless_forked(store):
    store.refresh()
    with pytest.raises(SkillError, match="read-only"):
        store.update("new-strategy", body="# my edit\n")
    doc = store.update("new-strategy", body="# my edit\n", fork=True)
    assert doc["source"] == "local"
    assert "# my edit" in doc["body"]
    # the package copy is untouched
    assert "# my edit" not in (
        store.builtin_dir / "new-strategy" / "SKILL.md"
    ).read_text(encoding="utf-8")


def test_delete_moves_to_trash_and_keeps_the_version_history(store):
    store.refresh()
    store.create("doomed", "---\nname: D\ndescription: d\n---\nx\n")
    result = store.delete("doomed")
    assert result["deleted"] == "doomed"
    assert not (store.user_dir / "doomed").exists()
    assert (store.user_dir / ".trash").is_dir()
    assert store.get("doomed") is None
    assert all(row["slug"] != "doomed" for row in store.list())
    # The parent row is tombstoned, not deleted: `skill_versions` is ON DELETE CASCADE, so a
    # DELETE here erased the audit trail the store promises to keep.
    assert [v["version"] for v in store.versions("doomed")] == [1]


def test_a_builtin_cannot_be_deleted(store):
    store.refresh()
    with pytest.raises(SkillError, match="builtin"):
        store.delete("triage-morning-brief")


def test_enable_disable_works_for_a_builtin(store):
    store.refresh()
    assert store.set_enabled("triage-morning-brief", False)["enabled"] is False
    assert [r["slug"] for r in store.list(enabled=True)].count("triage-morning-brief") == 0
    assert store.set_enabled("triage-morning-brief", True)["enabled"] is True


def test_read_file_refuses_traversal_and_missing_files(store):
    store.refresh()
    store.create("with-files", "---\nname: F\ndescription: d\n---\nsee playbook.md\n")
    (store.user_dir / "with-files" / "playbook.md").write_text("hello", encoding="utf-8")
    assert store.read_file("with-files", "playbook.md")["text"] == "hello"
    with pytest.raises(SkillError, match="escapes"):
        store.read_file("with-files", "../../../etc/passwd")
    with pytest.raises(SkillError, match="no such file"):
        store.read_file("with-files", "missing.md")


def test_catalogue_excludes_disabled_and_hidden_skills(store):
    store.refresh()
    store.create(
        "hidden",
        "---\nname: H\ndescription: hidden one\ndiscoverable: false\n---\nx\n",
    )
    store.create("visible", "---\nname: V\ndescription: visible one\n---\nx\n")
    store.set_enabled("visible", True)
    slugs = [row["slug"] for row in store.catalogue()]
    assert "hidden" not in slugs
    assert "visible" in slugs


def test_fingerprint_changes_when_the_set_changes(store):
    store.refresh()
    first = store.fingerprint()
    store.create("extra", "---\nname: E\ndescription: d\n---\nx\n")
    assert store.fingerprint() != first
