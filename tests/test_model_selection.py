"""Tests for the admin Model Selection layer.

Covers ``config/model_selection.py`` (the ``model_selection.json`` store:
absent-file defaults, normalization, slot uniqueness, legacy-id lookup,
the usage check), the selection fields ``public_model_catalog()`` adds to
every GET /app/api/config entry, and the admin endpoints in
``chat/routes/admin.py`` (row universe, availability flags, validation,
full-replacement semantics, admin gating). Everything runs against
tmp_path (the autouse fixture in tests/conftest.py redirects the store).
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException

import config.inference_providers as ip
import config.model_selection as ms
import config.server_config as scfg


DEEPSEEK = "deepseek/deepseek-v4-flash-0731"
ADMIN_USER = {"id": 1, "email": "admin@example.com"}
NOBODY = {"id": 2, "email": "user@example.com"}


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Point server_config.json and the Vertex env lookups at tmp_path."""
    monkeypatch.setattr(scfg, "SERVER_CONFIG_FILE", tmp_path / "server_config.json")
    for var in (
        "GOOGLE_APPLICATION_CREDENTIALS",
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "GEMINI_VERTEX_PROJECT_ID",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "gcloud"))
    return ms.MODEL_SELECTION_FILE


@pytest.fixture
def health_store(tmp_path, monkeypatch):
    import chat.llm.health as health

    fresh = health.ModelHealthStore(tmp_path / "model_health.json")
    monkeypatch.setattr(health, "_store", fresh)
    return fresh


@pytest.fixture
def admin_routes(store, health_store, monkeypatch):
    import chat.routes.admin as admin

    monkeypatch.setattr(admin, "is_admin", lambda email: email == ADMIN_USER["email"])
    return admin


def _entry(**overrides):
    return {**ms.UNSET_ENTRY, **overrides}


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

def test_normalize_entry_shapes():
    assert ms.normalize_entry(None) == ms.UNSET_ENTRY
    assert ms.normalize_entry({}) == ms.UNSET_ENTRY
    assert ms.normalize_entry({"slot": 3, "public_slot": 1, "descriptor": "  Smart ($$$) "}) == _entry(
        slot=3, public_slot=1, descriptor="Smart ($$$)"
    )
    # Out-of-range / non-int slots are dropped, not clamped (both menus)
    for field in ("slot", "public_slot"):
        assert ms.normalize_entry({field: 0})[field] is None
        assert ms.normalize_entry({field: ms.MAX_TOP_LEVEL_SLOTS + 1})[field] is None
        assert ms.normalize_entry({field: "2"})[field] is None
        assert ms.normalize_entry({field: True})[field] is None
    # A slot for a visibility the model is not allowed in is cleared
    assert ms.normalize_entry({"slot": 1, "allow_private": False}) == _entry(allow_private=False)
    assert ms.normalize_entry({"public_slot": 1, "allow_public": False}) == _entry(allow_public=False)
    assert ms.normalize_entry({"slot": 1, "public_slot": 2, "allow_public": False}) == _entry(
        slot=1, allow_public=False
    )
    # Descriptors are trimmed and capped; non-strings become empty
    assert ms.normalize_entry({"descriptor": 42})["descriptor"] == ""
    long = "x" * (ms.MAX_DESCRIPTOR_LENGTH + 10)
    assert len(ms.normalize_entry({"descriptor": long})["descriptor"]) == ms.MAX_DESCRIPTOR_LENGTH
    # Only an explicit False restricts usage
    assert ms.normalize_entry({"allow_private": False})["allow_private"] is False
    assert ms.normalize_entry({"allow_private": None})["allow_private"] is True
    assert ms.normalize_entry({"allow_public": 0})["allow_public"] is True
    # Slot efforts are short lower-cased names; anything else is unset
    assert ms.normalize_entry({"slot_effort": " High "})["slot_effort"] == "high"
    assert ms.normalize_entry({"slot_effort": ""})["slot_effort"] is None
    assert ms.normalize_entry({"slot_effort": 3})["slot_effort"] is None
    assert len(ms.normalize_entry({"slot_effort": "x" * 40})["slot_effort"]) == ms.MAX_SLOT_EFFORT_LENGTH


def test_read_absent_file_gives_historical_defaults(store):
    assert not store.exists()
    entries = ms.read_model_selection()
    assert entries == ms.DEFAULT_MODEL_SELECTION
    assert entries is not ms.DEFAULT_MODEL_SELECTION  # a copy
    assert entries["claude-opus-4-8"]["slot"] == 1
    assert entries["claude-opus-4-8"]["public_slot"] == 1
    assert entries["claude-opus-4-8"]["descriptor"] == "Smart ($$$)"
    assert entries["claude-sonnet-5"]["slot"] == 2
    assert entries["gemini-3.8-flash"]["slot"] == 3
    assert entries["gemini-3.8-flash"]["public_slot"] == 3


def test_read_malformed_file_is_empty_not_defaults(store):
    store.write_text("not json")
    assert ms.read_model_selection() == {}
    store.write_text(json.dumps({"models": ["nope"]}))
    assert ms.read_model_selection() == {}
    store.write_text(json.dumps([1, 2]))
    assert ms.read_model_selection() == {}


def test_read_drops_duplicate_slots_from_later_entries(store):
    store.write_text(json.dumps({
        "version": 1,
        "models": {
            "claude-opus-4-8": {"slot": 1, "public_slot": 2},
            # Same private slot -> dropped; public slots are a separate space
            "claude-sonnet-5": {"slot": 1, "public_slot": 1, "descriptor": "Dup"},
            "gemini-3.8-flash": {"public_slot": 2},
            "": {"slot": 2},
        },
    }))
    entries = ms.read_model_selection()
    assert entries["claude-opus-4-8"] == _entry(slot=1, public_slot=2)
    assert entries["claude-sonnet-5"] == _entry(slot=None, public_slot=1, descriptor="Dup")
    assert entries["gemini-3.8-flash"] == _entry(public_slot=None)
    assert "" not in entries


def test_save_roundtrip_and_unset_entries_dropped(store):
    stored = ms.save_model_selection({
        "claude-opus-4-8": {"slot": 2, "public_slot": 1, "descriptor": "Best"},
        "claude-sonnet-5": {"allow_public": False},
        "gemini-3.8-flash": {},  # fully unset -> not persisted
    })
    assert stored == {
        "claude-opus-4-8": _entry(slot=2, public_slot=1, descriptor="Best"),
        "claude-sonnet-5": _entry(allow_public=False),
    }
    assert store.exists()
    on_disk = json.loads(store.read_text())
    assert on_disk["version"] == 1
    assert set(on_disk["models"]) == {"claude-opus-4-8", "claude-sonnet-5"}
    assert ms.read_model_selection() == stored
    # No stray temp files from the atomic write
    assert [p.name for p in store.parent.iterdir() if p.name.startswith(".model_selection")] == []


def test_save_empty_clears_defaults_for_good(store):
    ms.save_model_selection({})
    assert store.exists()
    assert ms.read_model_selection() == {}


def test_save_rejects_duplicate_slots_without_writing(store):
    with pytest.raises(ValueError, match="Private top-level slot 1"):
        ms.save_model_selection({
            "claude-opus-4-8": {"slot": 1},
            "claude-sonnet-5": {"slot": 1},
        })
    with pytest.raises(ValueError, match="Public top-level slot 2"):
        ms.save_model_selection({
            "claude-opus-4-8": {"public_slot": 2},
            "claude-sonnet-5": {"public_slot": 2},
        })
    assert not store.exists()
    # The same number in the two menus is fine
    ms.save_model_selection({"claude-opus-4-8": {"slot": 1}, "claude-sonnet-5": {"public_slot": 1}})
    assert store.exists()


def test_restrict_new_models_writes_private_off_entries(store):
    # No file yet: the new entries land beside the materialized defaults, so
    # the historical top level survives the write
    assert ms.restrict_new_models([f"openrouter:{DEEPSEEK}", "", None]) == [f"openrouter:{DEEPSEEK}"]
    entries = ms.read_model_selection()
    assert entries[f"openrouter:{DEEPSEEK}"] == _entry(allow_private=False)
    assert entries["claude-opus-4-8"] == ms.DEFAULT_MODEL_SELECTION["claude-opus-4-8"]
    assert not ms.is_model_allowed(f"openrouter:{DEEPSEEK}", public=False)
    assert ms.is_model_allowed(f"openrouter:{DEEPSEEK}", public=True)

    # An existing entry -- the admin's decision -- is never overwritten
    ms.save_model_selection({f"openrouter:{DEEPSEEK}": {"slot": 4, "descriptor": "Cheap"}})
    assert ms.restrict_new_models([f"openrouter:{DEEPSEEK}", "openrouter:other/model"]) == [
        "openrouter:other/model"
    ]
    entries = ms.read_model_selection()
    assert entries[f"openrouter:{DEEPSEEK}"] == _entry(slot=4, descriptor="Cheap")
    assert entries["openrouter:other/model"] == _entry(allow_private=False)

    # Nothing to add -> nothing written
    mtime = store.stat().st_mtime_ns
    assert ms.restrict_new_models([f"openrouter:{DEEPSEEK}"]) == []
    assert ms.restrict_new_models([]) == []
    assert store.stat().st_mtime_ns == mtime


def test_selection_for_falls_back_to_qualified_legacy_id(store):
    ms.save_model_selection({f"openrouter:{DEEPSEEK}": {"allow_public": False}})
    assert ms.selection_for(f"openrouter:{DEEPSEEK}")["allow_public"] is False
    # A bare pre-instances id stored on an old conversation gets the same rule
    assert ms.selection_for(DEEPSEEK)["allow_public"] is False
    assert ms.selection_for("claude-opus-4-8") == ms.UNSET_ENTRY
    assert ms.selection_for("") == ms.UNSET_ENTRY
    assert ms.selection_for(None) == ms.UNSET_ENTRY


def test_is_model_allowed(store):
    assert ms.is_model_allowed("claude-opus-4-8", public=True)
    assert ms.is_model_allowed("claude-opus-4-8", public=False)
    ms.save_model_selection({
        "claude-opus-4-8": {"allow_public": False},
        "gemini-3.8-flash": {"allow_private": False},
    })
    assert not ms.is_model_allowed("claude-opus-4-8", public=True)
    assert ms.is_model_allowed("claude-opus-4-8", public=False)
    assert ms.is_model_allowed("gemini-3.8-flash", public=True)
    assert not ms.is_model_allowed("gemini-3.8-flash", public=False)
    # Unknown models are the provider layer's problem, not a selection rule
    assert ms.is_model_allowed("no-such-model", public=False)


# ---------------------------------------------------------------------------
# Public catalog (GET /app/api/config `models`)
# ---------------------------------------------------------------------------

def test_public_model_catalog_carries_selection_fields(store):
    from chat.llm.config import public_model_catalog

    rows = {m["id"]: m for m in public_model_catalog()}
    assert rows["claude-opus-4-8"]["slot"] == 1
    assert rows["claude-opus-4-8"]["public_slot"] == 1
    assert rows["claude-opus-4-8"]["descriptor"] == "Smart ($$$)"
    assert rows["claude-opus-4-8"]["allow_private"] is True
    assert rows["claude-opus-4-8"]["allow_public"] is True
    assert rows["claude-haiku-4.5"]["slot"] is None
    assert rows["claude-haiku-4.5"]["descriptor"] == ""

    ms.save_model_selection({
        "claude-haiku-4.5": {"slot": 5, "descriptor": "Cheap", "allow_public": False},
        "gemini-3.8-flash": {"public_slot": 1},
    })
    rows = {m["id"]: m for m in public_model_catalog()}
    assert rows["claude-haiku-4.5"]["slot"] == 5
    assert rows["claude-haiku-4.5"]["public_slot"] is None
    assert rows["claude-haiku-4.5"]["descriptor"] == "Cheap"
    assert rows["claude-haiku-4.5"]["allow_public"] is False
    assert rows["gemini-3.8-flash"]["public_slot"] == 1
    # Saving replaced the defaults wholesale
    assert rows["claude-opus-4-8"]["slot"] is None


def test_public_model_catalog_carries_thinking_levels_and_slot_effort(store):
    from chat.llm.config import public_model_catalog

    ms.save_model_selection({
        "claude-opus-4-8": {"slot": 1, "slot_effort": "max"},
        # A level the model does not list (hand-edited file) reads as unset
        "claude-sonnet-5-5": {"slot": 2, "slot_effort": "ultra"},
    })
    rows = {m["id"]: m for m in public_model_catalog()}
    assert rows["claude-opus-4-8"]["thinking_efforts"] == ["none", "low", "medium", "high", "xhigh", "max"]
    assert rows["claude-opus-4-8"]["default_thinking_effort"] == "medium"
    assert rows["claude-opus-4-8"]["slot_effort"] == "max"
    assert rows["claude-sonnet-5-5"]["slot_effort"] is None
    assert rows["claude-sonnet-5"]["thinking_efforts"] == []
    assert rows["claude-sonnet-5"]["slot_effort"] is None


# ---------------------------------------------------------------------------
# Admin endpoints
# ---------------------------------------------------------------------------

def test_admin_endpoints_require_admin(admin_routes):
    with pytest.raises(HTTPException) as exc_info:
        _run(admin_routes.admin_get_model_selection(user=NOBODY))
    assert exc_info.value.status_code == 403
    with pytest.raises(HTTPException) as exc_info:
        _run(admin_routes.admin_update_model_selection(
            admin_routes.ModelSelectionUpdate(models=[]), user=NOBODY,
        ))
    assert exc_info.value.status_code == 403


def test_admin_get_rows_and_availability(admin_routes, health_store):
    from chat.llm.config import resolve_model

    # Gemini-only Vertex project (the anthropic->gemini project fallback runs
    # the other way, so Claude stays unconfigured here)
    scfg.SERVER_CONFIG_FILE.write_text(json.dumps({"gemini_vertex": {"vertex_project_id": "p"}}))
    ip.set_vertex_disabled_models(["claude-opus-4-6"])
    ip.write_inference_credentials("openrouter", {"api_key": "sk"})
    _run(health_store.record("gemini-3.5-flash-lite", False, "boom"))

    result = _run(admin_routes.admin_get_model_selection(user=ADMIN_USER))
    assert result["max_slots"] == ms.MAX_TOP_LEVEL_SLOTS
    assert result["max_descriptor_length"] == ms.MAX_DESCRIPTOR_LENGTH
    rows = {m["id"]: m for m in result["models"]}
    # Deprecated and admin-disabled models are not curatable rows
    assert not any(resolve_model(m).deprecated for m in rows)
    assert "claude-opus-4-6" not in rows
    # Instance models are rows too (the legacy openrouter instance is synthesized)
    assert f"openrouter:{DEEPSEEK}" in rows
    assert rows[f"openrouter:{DEEPSEEK}"]["instance_id"] == "openrouter"
    assert rows[f"openrouter:{DEEPSEEK}"]["wire_id"] == DEEPSEEK
    assert rows[f"openrouter:{DEEPSEEK}"]["available"] is True
    # Availability mirrors get_available_models: Gemini configured, Claude not
    assert rows["gemini-3.8-flash"]["available"] is True
    assert rows["gemini-3.8-flash"]["unavailable_reason"] is None
    assert rows["claude-opus-4-8"]["available"] is False
    assert rows["claude-opus-4-8"]["unavailable_reason"] == "not_configured"
    assert rows["gemini-3.5-flash-lite"]["available"] is False
    assert rows["gemini-3.5-flash-lite"]["unavailable_reason"] == "failing"
    # Selection fields come from the (default) store
    assert rows["claude-opus-4-8"]["slot"] == 1
    assert rows["claude-opus-4-8"]["public_slot"] == 1
    assert rows["claude-opus-4-8"]["descriptor"] == "Smart ($$$)"
    assert rows["claude-opus-4-8"]["slot_effort"] is None
    assert rows["claude-haiku-4.5"]["slot"] is None
    assert rows["claude-haiku-4.5"]["allow_private"] is True
    # The levels the slot-effort dropdown offers come from the model spec
    assert rows["claude-opus-4-8"]["thinking_efforts"] == ["none", "low", "medium", "high", "xhigh", "max"]
    assert rows["claude-opus-4-8"]["default_thinking_effort"] == "medium"
    assert rows["claude-haiku-4.5"]["thinking_efforts"] == []
    ms.save_model_selection({
        "claude-haiku-4.5": {"allow_public": False, "public_slot": 4},
        "claude-opus-4-8": {"slot": 1, "slot_effort": "high"},
        "gemini-3.8-flash": {"slot": 2, "slot_effort": "ultra"},
    })
    result = _run(admin_routes.admin_get_model_selection(user=ADMIN_USER))
    rows = {m["id"]: m for m in result["models"]}
    assert rows["claude-haiku-4.5"]["allow_public"] is False
    assert rows["claude-opus-4-8"]["slot_effort"] == "high"
    # A stored level the model no longer lists reads as unset
    assert rows["gemini-3.8-flash"]["slot_effort"] is None


def test_admin_put_full_replacement(admin_routes):
    body = admin_routes.ModelSelectionUpdate(models=[
        admin_routes.ModelSelectionEntry(id="claude-haiku-4.5", slot=1, public_slot=2, descriptor=" Cheapest ($) "),
        # public_slot on a public-disallowed model is cleared, not rejected
        admin_routes.ModelSelectionEntry(id="claude-opus-4-8", public_slot=1, allow_public=False, slot_effort=" Max "),
        admin_routes.ModelSelectionEntry(id="gemini-3.8-flash"),
    ])
    result = _run(admin_routes.admin_update_model_selection(body, user=ADMIN_USER))
    rows = {m["id"]: m for m in result["models"]}
    assert rows["claude-haiku-4.5"]["slot"] == 1
    assert rows["claude-haiku-4.5"]["public_slot"] == 2
    assert rows["claude-haiku-4.5"]["descriptor"] == "Cheapest ($)"
    assert rows["claude-opus-4-8"]["slot"] is None  # default slot gone
    assert rows["claude-opus-4-8"]["public_slot"] is None
    assert rows["claude-opus-4-8"]["allow_public"] is False
    assert rows["claude-opus-4-8"]["slot_effort"] == "max"
    assert rows["claude-sonnet-5"]["slot"] is None  # unlisted -> unset
    assert ms.read_model_selection() == {
        "claude-haiku-4.5": _entry(slot=1, public_slot=2, descriptor="Cheapest ($)"),
        "claude-opus-4-8": _entry(allow_public=False, slot_effort="max"),
    }


@pytest.mark.parametrize("models, error", [
    ([{"id": "no-such-model", "slot": 1}], "unknown_model"),
    ([{"id": "claude-opus-4-8", "slot": 0}], "invalid_params"),
    ([{"id": "claude-opus-4-8", "slot": ms.MAX_TOP_LEVEL_SLOTS + 1}], "invalid_params"),
    ([{"id": "claude-opus-4-8", "public_slot": 0}], "invalid_params"),
    ([{"id": "claude-opus-4-8", "public_slot": ms.MAX_TOP_LEVEL_SLOTS + 1}], "invalid_params"),
    ([{"id": "claude-opus-4-8", "slot": 1}, {"id": "claude-sonnet-5", "slot": 1}], "invalid_params"),
    ([{"id": "claude-opus-4-8", "public_slot": 3}, {"id": "claude-sonnet-5", "public_slot": 3}], "invalid_params"),
    ([{"id": "claude-opus-4-8"}, {"id": "claude-opus-4-8"}], "invalid_params"),
    ([{"id": "claude-opus-4-8", "descriptor": "x" * (ms.MAX_DESCRIPTOR_LENGTH + 1)}], "invalid_params"),
    # A level the model does not list, or any level on a model without a sublevel
    ([{"id": "claude-opus-4-8", "slot": 1, "slot_effort": "ultra"}], "invalid_params"),
    ([{"id": "claude-haiku-4.5", "slot": 1, "slot_effort": "high"}], "invalid_params"),
])
def test_admin_put_validation_400(admin_routes, models, error):
    ms.save_model_selection({"claude-sonnet-5": {"slot": 4}})
    body = admin_routes.ModelSelectionUpdate(
        models=[admin_routes.ModelSelectionEntry(**m) for m in models],
    )
    with pytest.raises(HTTPException) as exc_info:
        _run(admin_routes.admin_update_model_selection(body, user=ADMIN_USER))
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["error"] == error
    # Nothing written on a rejected update
    assert ms.read_model_selection() == {"claude-sonnet-5": _entry(slot=4)}


# ---------------------------------------------------------------------------
# Model retirement, session compatibility & replacement
# ---------------------------------------------------------------------------

def test_retired_store_roundtrip_and_preservation(store):
    assert ms.read_retired_models() == {}
    assert not ms.is_model_retired("claude-opus-4-6")
    assert ms.resolve_model_replacement("claude-opus-4-6") == "claude-opus-4-6"
    assert ms.replacement_for("claude-opus-4-6") is None

    ms.save_model_selection(
        {
            "claude-opus-4-6": {"slot": 1, "descriptor": "Old"},
            "claude-opus-4-8": {"slot": 2, "descriptor": "New"},
        },
        retired={
            "claude-opus-4-6": "claude-opus-4-8",
            "gemini-3.5-flash-lite": None,
        },
    )
    # Retired models are stripped from active models so they never hold a slot.
    assert "claude-opus-4-6" not in ms.read_model_selection()
    assert ms.read_model_selection()["claude-opus-4-8"]["slot"] == 2
    assert ms.read_retired_models() == {
        "claude-opus-4-6": "claude-opus-4-8",
        "gemini-3.5-flash-lite": None,
    }
    assert ms.is_model_retired("claude-opus-4-6")
    assert ms.is_model_retired("gemini-3.5-flash-lite")
    assert ms.resolve_model_replacement("claude-opus-4-6") == "claude-opus-4-8"
    assert ms.replacement_for("claude-opus-4-6") == "claude-opus-4-8"
    assert ms.resolve_model_replacement("gemini-3.5-flash-lite") == "gemini-3.5-flash-lite"
    assert ms.replacement_for("gemini-3.5-flash-lite") is None

    # restrict_new_models() saves models without touching retired entries.
    assert ms.restrict_new_models([f"openrouter:{DEEPSEEK}"]) == [f"openrouter:{DEEPSEEK}"]
    assert ms.read_retired_models() == {
        "claude-opus-4-6": "claude-opus-4-8",
        "gemini-3.5-flash-lite": None,
    }


def test_retired_store_rejects_self_and_chained_on_save_and_handles_cycles_on_read(store):
    with pytest.raises(ValueError, match="replace itself"):
        ms.save_model_selection({}, retired={"claude-opus-4-6": "claude-opus-4-6"})
    with pytest.raises(ValueError, match="itself retired"):
        ms.save_model_selection({}, retired={
            "claude-opus-4-6": "claude-opus-4-7",
            "claude-opus-4-7": "claude-opus-4-8",
        })
    # Hand-edited file with chains and cycles resolves safely without looping.
    store.write_text(json.dumps({
        "version": 1,
        "models": {},
        "retired": {
            "a": {"replacement": "b"},
            "b": {"replacement": "c"},
            "x": {"replacement": "y"},
            "y": {"replacement": "x"},
        },
    }))
    assert ms.resolve_model_replacement("a") == "c"
    assert ms.replacement_for("a") == "c"
    assert ms.resolve_model_replacement("x") in ("x", "y")


def test_session_state_compatibility_groups(store):
    from chat.llm.config import are_models_session_compatible, session_state_group

    # Vertex Gemini <-> Vertex Gemini (including discontinued gemini-3.6-flash)
    assert session_state_group("gemini-3.6-flash") == "gemini:vertex"
    assert session_state_group("gemini-3.8-flash") == "gemini:vertex"
    assert are_models_session_compatible("gemini-3.6-flash", "gemini-3.8-flash")

    # Vertex Claude <-> Vertex Claude, NOT cross-family with Gemini
    assert session_state_group("claude-opus-4-6") == "anthropic:vertex"
    assert are_models_session_compatible("claude-opus-4-6", "claude-opus-4-8")
    assert not are_models_session_compatible("gemini-3.6-flash", "claude-opus-4-8")

    # Direct API instances are isolated from Vertex (thought/thinking signatures)
    ip.upsert_instance({
        "id": "gemini",
        "kind": "gemini",
        "label": "Gemini API",
        "models": [{"id": "gemini-3.8-flash", "enabled": True, "name": "Gemini 3.8 Flash"}],
    })
    ip.upsert_instance({
        "id": "anthropic",
        "kind": "anthropic",
        "label": "Anthropic",
        "models": [{"id": "claude-opus-4-8", "enabled": True, "name": "Claude Opus 4.8"}],
    })
    assert session_state_group("gemini:gemini-3.8-flash") == "gemini:instance:gemini"
    assert not are_models_session_compatible("gemini-3.6-flash", "gemini:gemini-3.8-flash")
    assert session_state_group("anthropic:claude-opus-4-8") == "anthropic:instance:anthropic"
    assert not are_models_session_compatible("claude-opus-4-6", "anthropic:claude-opus-4-8")

    # OpenAI-compatible instances all share the "openrouter" session format
    ip.upsert_instance({
        "id": "openrouter",
        "kind": "openrouter",
        "label": "OpenRouter",
        "models": [{"id": DEEPSEEK, "enabled": True, "name": "DeepSeek"}],
    })
    ip.upsert_instance({
        "id": "openai",
        "kind": "openai",
        "label": "OpenAI",
        "models": [{"id": "gpt-5", "enabled": True, "name": "GPT-5"}],
    })
    assert session_state_group(f"openrouter:{DEEPSEEK}") == "openrouter"
    assert session_state_group("openai:gpt-5") == "openrouter"
    assert are_models_session_compatible(f"openrouter:{DEEPSEEK}", "openai:gpt-5")
    assert not are_models_session_compatible(f"openrouter:{DEEPSEEK}", "gemini-3.8-flash")


def test_retired_models_excluded_from_configured_and_exposed_in_catalog(store):
    from chat.llm.config import get_configured_models, public_model_catalog

    scfg.SERVER_CONFIG_FILE.write_text(json.dumps({
        "gemini_vertex": {"vertex_project_id": "p"},
        "anthropic": {"vertex_project_id": "p"},
    }))
    assert "claude-opus-4-6" in get_configured_models()

    ms.save_model_selection(
        {},
        retired={
            "claude-opus-4-6": "claude-opus-4-8",
            "gemini-3.6-flash": "gemini-3.8-flash",
        },
    )
    assert "claude-opus-4-6" not in get_configured_models()

    catalog = {m["id"]: m for m in public_model_catalog()}
    assert catalog["claude-opus-4-6"]["retired"] is True
    assert catalog["claude-opus-4-6"]["replacement_model"] == "claude-opus-4-8"
    assert catalog["claude-opus-4-6"]["slot"] is None
    assert catalog["gemini-3.6-flash"]["retired"] is True
    assert catalog["gemini-3.6-flash"]["replacement_model"] == "gemini-3.8-flash"
    assert catalog["claude-opus-4-8"]["retired"] is False
    assert catalog["claude-opus-4-8"]["replacement_model"] is None


def test_admin_retire_unretire_and_auto_surface_in_use_discontinued(
    admin_routes, isolated_db,
):
    """Fresh install sees no retired models; an older install with a DB
    reference to discontinued gemini-3.6-flash auto-surfaces it for replacement."""
    from db.models import Conversation, User

    # Fresh DB: nothing in retired
    view = _run(admin_routes.admin_get_model_selection(user=ADMIN_USER))
    assert view["retired"] == []
    assert any(m["id"] == "claude-opus-4-6" for m in view["models"])

    # Seed an old conversation referencing discontinued gemini-3.6-flash
    from datetime import datetime, timezone

    async def _seed():
        now = datetime.now(timezone.utc)
        async with isolated_db.AsyncSessionLocal() as db:
            u = User(email="old@example.com", name="Old", api_key="k")
            db.add(u)
            await db.flush()
            db.add(Conversation(
                id="conv-old", user_id=u.id, model="gemini-3.6-flash",
                created_at=now, last_message_at=now,
            ))
            await db.commit()

    _run(_seed())

    view = _run(admin_routes.admin_get_model_selection(user=ADMIN_USER))
    retired_by_id = {r["id"]: r for r in view["retired"]}
    assert "gemini-3.6-flash" in retired_by_id
    g36 = retired_by_id["gemini-3.6-flash"]
    assert g36["reason"] == "discontinued"
    assert g36["in_use"] is True
    assert g36["can_unretire"] is False
    assert g36["session_compat_group"] == "gemini:vertex"
    assert g36["replacement"] is None

    # Save a compatible replacement for gemini-3.6-flash AND retire claude-opus-4-6
    active_entries = [
        admin_routes.ModelSelectionEntry(id=m["id"])
        for m in view["models"]
        if m["id"] != "claude-opus-4-6"
    ]
    updated = _run(admin_routes.admin_update_model_selection(
        admin_routes.ModelSelectionUpdate(
            models=active_entries,
            retired=[
                admin_routes.RetiredModelEntry(id="gemini-3.6-flash", replacement="gemini-3.8-flash"),
                admin_routes.RetiredModelEntry(id="claude-opus-4-6", replacement=None),
            ],
        ),
        user=ADMIN_USER,
    ))
    assert all(m["id"] != "claude-opus-4-6" for m in updated["models"])
    retired_by_id = {r["id"]: r for r in updated["retired"]}
    assert retired_by_id["gemini-3.6-flash"]["replacement"] == "gemini-3.8-flash"
    assert retired_by_id["claude-opus-4-6"]["replacement"] is None
    assert retired_by_id["claude-opus-4-6"]["can_unretire"] is True
    assert retired_by_id["claude-opus-4-6"]["reason"] == "retired"

    # Unretire claude-opus-4-6 by omitting it from retired
    restored = _run(admin_routes.admin_update_model_selection(
        admin_routes.ModelSelectionUpdate(
            models=[*active_entries, admin_routes.ModelSelectionEntry(id="claude-opus-4-6")],
            retired=[
                admin_routes.RetiredModelEntry(id="gemini-3.6-flash", replacement="gemini-3.8-flash"),
            ],
        ),
        user=ADMIN_USER,
    ))
    assert any(m["id"] == "claude-opus-4-6" for m in restored["models"])
    assert "claude-opus-4-6" not in {r["id"] for r in restored["retired"]}


def test_admin_put_rejects_incompatible_and_invalid_retirements(admin_routes, isolated_db):
    # Cross-family replacement (Vertex Gemini -> Vertex Claude) rejected
    with pytest.raises(HTTPException) as exc:
        _run(admin_routes.admin_update_model_selection(
            admin_routes.ModelSelectionUpdate(
                models=[],
                retired=[
                    admin_routes.RetiredModelEntry(id="gemini-3.6-flash", replacement="claude-opus-4-8"),
                ],
            ),
            user=ADMIN_USER,
        ))
    assert exc.value.status_code == 400
    assert "session-state compatible" in exc.value.detail["message"]

    # Vertex Gemini -> Gemini Developer API rejected
    ip.upsert_instance({
        "id": "gemini",
        "kind": "gemini",
        "label": "Gemini API",
        "models": [{"id": "gemini-3.8-flash", "enabled": True, "name": "Gemini 3.8 Flash"}],
    })
    with pytest.raises(HTTPException) as exc:
        _run(admin_routes.admin_update_model_selection(
            admin_routes.ModelSelectionUpdate(
                models=[],
                retired=[
                    admin_routes.RetiredModelEntry(id="gemini-3.6-flash", replacement="gemini:gemini-3.8-flash"),
                ],
            ),
            user=ADMIN_USER,
        ))
    assert exc.value.status_code == 400
    assert "session-state compatible" in exc.value.detail["message"]

    # Model listed in both active and retired rejected
    with pytest.raises(HTTPException) as exc:
        _run(admin_routes.admin_update_model_selection(
            admin_routes.ModelSelectionUpdate(
                models=[admin_routes.ModelSelectionEntry(id="claude-opus-4-6")],
                retired=[admin_routes.RetiredModelEntry(id="claude-opus-4-6")],
            ),
            user=ADMIN_USER,
        ))
    assert exc.value.status_code == 400


def test_runtime_substitution_helpers(store, isolated_db):
    from chat.action_request_types._routine_validation import validate_model_value
    from chat.dreaming import resolve_dream_model
    from chat.gemini_api.turn_core import canonicalize_model
    from db.conversation_store import get_conversation_meta, update_conversation_model
    from db.models import Conversation, User

    scfg.SERVER_CONFIG_FILE.write_text(json.dumps({
        "gemini_vertex": {"vertex_project_id": "p"},
        "anthropic": {"vertex_project_id": "p"},
    }))
    ms.save_model_selection(
        {},
        retired={
            "gemini-3.6-flash": "gemini-3.8-flash",
            "claude-opus-4-6": "claude-opus-4-8",
        },
    )

    # canonicalize_model substitutes retired models
    assert canonicalize_model("gemini-3.6-flash") == "gemini-3.8-flash"
    assert canonicalize_model("claude-opus-4-6") == "claude-opus-4-8"
    assert canonicalize_model("claude-opus-4-8") == "claude-opus-4-8"

    # Routine validation rejects newly assigning a retired model
    with pytest.raises(ValueError, match="retired"):
        validate_model_value("claude-opus-4-6")

    # Dreaming substitutes retired pinned model
    model, _effort, automatic = resolve_dream_model({"model": "claude-opus-4-6", "thinking_effort": None})
    assert model == "claude-opus-4-8"
    assert automatic is False

    # update_conversation_model(..., replace_retired=True) persists replacement
    from datetime import datetime, timezone

    async def _check_conv():
        now = datetime.now(timezone.utc)
        async with isolated_db.AsyncSessionLocal() as db:
            u = User(email="u@example.com", name="U", api_key="k2")
            db.add(u)
            await db.flush()
            db.add(Conversation(
                id="c-ret", user_id=u.id, model="gemini-3.6-flash",
                created_at=now, last_message_at=now,
            ))
            db.add(Conversation(
                id="c-act", user_id=u.id, model="claude-sonnet-5",
                created_at=now, last_message_at=now,
            ))
            uid = u.id
            await db.commit()
        await update_conversation_model("c-ret", "gemini-3.8-flash", replace_retired=True)
        await update_conversation_model("c-act", "claude-opus-4-8", replace_retired=True)
        meta_ret = await get_conversation_meta(uid, "c-ret")
        meta_act = await get_conversation_meta(uid, "c-act")
        assert meta_ret["model"] == "gemini-3.8-flash"
        assert meta_act["model"] == "claude-sonnet-5"  # non-retired not overwritten

    _run(_check_conv())
