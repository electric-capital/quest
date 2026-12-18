"""Tests for the SEC EDGAR plugin manifest and optional full-text search setting.

The plugin wraps a free, public API with no per-user connection, plus one
optional admin toggle (``full_text_search_enabled``, OFF by default) in
Settings > Service Credentials to enable ``efts.sec.gov`` full-text search.

This suite pins what follows from that:

* The manifest validates and carries the single bool ``credential_schema``
  field, three service entries, the ungated (``requires=None``)
  ``system:sec_edgar`` skill, and no ``user_connection``, tools, or action
  requests.
* ``system:sec_edgar`` is visible and loadable with NOTHING connected: by
  default its content is ``instructions.md`` (no EFTS section); when
  ``full_text_search_enabled`` is true, ``instructions_efts.md`` is appended.
* ``plugin_is_connectionless(plugin)`` is true even with ``credential_schema``
  present, so GET /me's ``has_any_service_connected`` skips ``sec_edgar``
  both when full-text search is off and when an admin turns it on.
"""

import asyncio
from pathlib import Path
from unittest.mock import patch

from api.instructions import get_user_connected_services
from chat.system_skills import CATALOG, list_system_skills, load_system_skills
from config import plugins as plugins_mod
from config.service_specs import form_view, get_service_spec, resolve_update
from plugins.sec_edgar import manifest

_PLUGIN_DIR = Path(__file__).resolve().parent.parent

NONE_CONNECTED = {
    "google_services": False,
    "airtable": False,
    "ramp": False,
}


def _run(coro):
    return asyncio.run(coro)


class TestManifest:
    def test_validates_with_optional_fts_setting_and_no_user_connection(self):
        plugin = manifest.get_plugin()
        plugins_mod.validate_plugin(plugin, set())
        assert plugin.id == "sec_edgar"
        assert [f.key for f in plugin.credential_schema] == ["full_text_search_enabled"]
        assert plugin.credential_schema[0].type == "bool"
        assert plugin.user_connection is None
        assert plugin.tools == ()
        assert plugin.action_request_handlers == ()
        assert {s["key"] for s in plugin.services} == {
            "data.sec.gov",
            "www.sec.gov",
            "efts.sec.gov",
        }
        assert [s.id for s in plugin.system_skills] == ["system:sec_edgar"]
        assert plugins_mod.plugin_is_connectionless(plugin)

    def test_fts_disabled_by_default_and_toggles_via_admin_spec(self, sec_edgar_plugin):
        spec = get_service_spec("sec_edgar")
        assert spec is not None
        assert form_view(spec, None) == {"full_text_search_enabled": False}

        with patch("config.service_credentials.read_service_credentials", return_value=None):
            assert manifest.is_full_text_search_enabled() is False
            assert plugins_mod.plugin_server_available(sec_edgar_plugin) is False

        stored_on = resolve_update(spec, {"full_text_search_enabled": True}, existing=None)
        assert stored_on == {"full_text_search_enabled": True}
        assert spec.is_configured(stored_on) is True
        with patch("config.service_credentials.read_service_credentials", return_value=stored_on):
            assert manifest.is_full_text_search_enabled() is True
            assert plugins_mod.plugin_server_available(sec_edgar_plugin) is True

        stored_off = resolve_update(spec, {"full_text_search_enabled": False}, existing=stored_on)
        assert stored_off == {"full_text_search_enabled": False}
        assert spec.is_configured(stored_off) is False
        with patch("config.service_credentials.read_service_credentials", return_value=stored_off):
            assert manifest.is_full_text_search_enabled() is False
            assert plugins_mod.plugin_server_available(sec_edgar_plugin) is False


class TestSkill:
    def test_skill_ungated_and_omits_efts_by_default(self, sec_edgar_plugin):
        assert "system:sec_edgar" in CATALOG
        assert CATALOG["system:sec_edgar"].requires is None

        visible_ids = {
            s.id for s in list_system_skills(NONE_CONNECTED, has_project=False)
        }
        assert "system:sec_edgar" in visible_ids

        with patch("config.service_credentials.read_service_credentials", return_value=None):
            results = load_system_skills(
                ["system:sec_edgar"], NONE_CONNECTED, "http://localhost:9000", "key",
            )
        assert len(results) == 1
        entry = results[0]
        assert entry["id"] == "system:sec_edgar"
        assert "error" not in entry
        assert entry["content"] == (_PLUGIN_DIR / "instructions.md").read_text()
        assert "CIK0000320193" in entry["content"]
        assert "Archives/edgar/data" in entry["content"]
        assert "efts.sec.gov" not in entry["content"]

    def test_skill_appends_efts_instructions_when_enabled(self, sec_edgar_plugin):
        with patch(
            "config.service_credentials.read_service_credentials",
            return_value={"full_text_search_enabled": True},
        ):
            results = load_system_skills(
                ["system:sec_edgar"], NONE_CONNECTED, "http://localhost:9000", "key",
            )
        assert len(results) == 1
        entry = results[0]
        assert "error" not in entry
        assert "Archives/edgar/data" in entry["content"]
        assert "efts.sec.gov/LATEST/search-index" in entry["content"]

    def test_skill_absent_while_plugin_is_not_loaded(self):
        assert "system:sec_edgar" not in CATALOG


class TestConnectedServices:
    def test_connected_services_reflects_optional_setting(self, sec_edgar_plugin):
        with patch("config.service_credentials.read_service_credentials", return_value=None):
            assert get_user_connected_services({})["sec_edgar"] is False
        with patch(
            "config.service_credentials.read_service_credentials",
            return_value={"full_text_search_enabled": True},
        ):
            assert get_user_connected_services({})["sec_edgar"] is True

    def test_does_not_count_as_a_connected_service_on_me(self, sec_edgar_plugin):
        import chat.routes.user as user_routes

        assert plugins_mod.connectionless_plugin_ids() == {"sec_edgar"}
        # Stays False for a fresh user both with EFTS off (default) and with EFTS on.
        for stored in (None, {"full_text_search_enabled": True}):
            with patch("config.service_credentials.read_service_credentials", return_value=stored):
                info = _run(user_routes.get_current_user_info(
                    user={"email": "u@example.com", "name": "U"},
                ))
            assert info["has_any_service_connected"] is False

        # A real user connection still counts alongside the plugin.
        with patch(
            "config.service_credentials.read_service_credentials",
            return_value={"full_text_search_enabled": True},
        ):
            info = _run(user_routes.get_current_user_info(
                user={"email": "u@example.com", "name": "U", "airtable_token": "pat"},
            ))
        assert info["has_any_service_connected"] is True
