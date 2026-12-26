"""The user's agent config must survive a test run.

This file exists because it did not. During development a full pytest run overwrote
`backend/data_cache/agent/config.json`: `base_url` was blanked and `model` reset to the
provider placeholder, while the API keys survived. The damage was *quiet*, because a blank
`base_url` still falls back to the provider's preset -- so the only symptom was the economy
report failing with `Invalid URL '/chat/completions'`, caused by the reset `model` name not
existing on the user's local server.

Mechanism: `AgentConfig` resolves its path in `__init__` from `default_config_file()`, and
`app/main.py` holds a module-level `agent_cfg = AgentConfig()` built at IMPORT time -- before
conftest's autouse fixture sets `AXIOM_AGENT_CONFIG`. That instance therefore carried the
production path, and any save on it wrote the real file. Redirecting the env var alone was
never sufficient.

Two guards, because the mechanism has two halves:
  * `conftest` redirects `DEFAULT_CONFIG_FILE` and any already-constructed module-level
    instance, so nothing in a test session can resolve the production path.
  * these tests fail loudly if the real file is modified anyway.

Honest note on coverage: I could not isolate the individual test that performed the write. A
single-file run and cumulative prefixes of all 108 files did not reproduce it, while the full
mixed run did, three times. These guards remove the capability rather than the symptom.
"""

from __future__ import annotations

import hashlib
import json
import pathlib

import pytest

#: The production config, resolved independently of the test overrides.
REAL_CONFIG = pathlib.Path(__file__).resolve().parent.parent / "data_cache" / "agent" / "config.json"


@pytest.fixture
def real_config_digest() -> str:
    """The production config's hash, or `""` when the file does not exist."""
    if not REAL_CONFIG.exists():
        return ""
    return hashlib.sha256(REAL_CONFIG.read_bytes()).hexdigest()


def test_a_test_session_cannot_resolve_the_production_config_path():
    """`conftest` must redirect the default itself, not only the env var.

    This is the assertion that would have caught the original bug: the env var was set
    correctly and the file was still overwritten, because a module-level instance had already
    been constructed against the production path.
    """
    from app.agent import config as agent_config

    default = agent_config.DEFAULT_CONFIG_FILE
    assert "data_cache" not in str(default).replace("\\", "/") or "pytest" in str(default), (
        f"DEFAULT_CONFIG_FILE still points at the production config: {default}"
    )


def test_an_agent_config_built_in_a_test_does_not_point_at_the_real_file():
    """Whatever a test constructs must write into tmp_path, not the user's file."""
    from app.agent.config import AgentConfig

    cfg = AgentConfig()
    resolved = pathlib.Path(cfg.path).resolve()
    assert resolved != REAL_CONFIG.resolve(), (
        f"AgentConfig() resolved the production config path: {resolved}"
    )


def test_a_module_level_agent_cfg_was_redirected():
    """`app/main.py` builds one at import time; conftest must retarget it."""
    main = __import__("app.main", fromlist=["agent_cfg"])
    inst = getattr(main, "agent_cfg", None)
    if inst is None or not hasattr(inst, "path"):
        pytest.skip("app.main exposes no module-level agent_cfg")
    resolved = pathlib.Path(inst.path).resolve()
    assert resolved != REAL_CONFIG.resolve(), (
        f"the module-level agent_cfg still writes to the production config: {resolved}"
    )


def test_saving_a_test_config_cannot_touch_the_real_file(real_config_digest):
    """The end-to-end guard: exercise the write path and check the real file is untouched."""
    from app.agent.config import AgentConfig

    cfg = AgentConfig()
    cfg.update({"base_url": "", "model": "local-model"})
    cfg._save()

    if not real_config_digest:
        pytest.skip("no production config exists to protect")
    after = hashlib.sha256(REAL_CONFIG.read_bytes()).hexdigest()
    assert after == real_config_digest, (
        "a test wrote the production agent config -- this is the bug that blanked the user's "
        "base_url and reset their model"
    )


def test_the_real_config_still_has_its_base_url(real_config_digest):
    """A canary for the specific damage: a blanked base_url with keys intact.

    Skipped when no production config exists (CI, a fresh clone), because there is nothing to
    protect there and a failure would be meaningless.
    """
    if not real_config_digest:
        pytest.skip("no production config present")
    data = json.loads(REAL_CONFIG.read_text(encoding="utf-8"))
    base_url = (data.get("base_url") or "").strip()
    model = (data.get("model") or "").strip()
    # Only meaningful for a `custom` provider, which is the configuration that was damaged.
    if data.get("provider") != "custom":
        pytest.skip("the production config does not use the custom provider")
    if base_url or model:
        # It has values: good. Assert they are not BOTH defaults, which is the damaged shape.
        assert not (base_url == "" and model in ("", "local-model")), (
            f"the production config looks reset: base_url={base_url!r} model={model!r}"
        )
