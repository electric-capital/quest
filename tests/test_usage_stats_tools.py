"""Tests for user-scoped self-usage statistics and action-request history tools.

Covers:
- Strict multi-tenant isolation across SQLite and DuckDB (user A never sees
  user B's messages, tool calls, skill loads, conversations, action requests,
  or labels).
- Drive upload / file organization workflow summaries (`upload_to_drive`
  multi-file and legacy single-file shapes, `organize_drive_files`,
  `send_gmail_message`, bulky-field stripping, `include_details` truncation).
- Cursor pagination, filtering, and date-window parsing.
- All `query_my_tool_calls` `group_by` modes and label enrichment.
- Graceful degradation when DuckDB analytics store is unavailable.
- RunProfile capability gating (public, cross-user subagent, inference API,
  restricted sub-agent, and restricted sandbox script lease).
- Alembic migration `a8d4c2f91e63` upgrade and downgrade.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock, patch

import pytest

from analytics import store as analytics_store_mod
from analytics.ledger import Ledger
from analytics.store import AnalyticsStore
from chat.gemini_api.script_tool_call import (
    SCRIPT_TOOL_CALL_ALLOWLIST,
    ScriptToolCallRequest,
    script_tool_call_endpoint,
)
from chat.gemini_api.tool_dispatch import _dispatch_tool_call
from chat.gemini_api.tool_handlers.usage import (
    _handle_get_my_usage_summary,
    _handle_list_my_action_requests,
    _handle_query_my_tool_calls,
)
from chat.sandbox_tokens import SandboxLease
from chat.system_skills import CATALOG, load_system_skills
from db.models import (
    ActionRequest,
    ActionRequestStatus,
    Conversation,
    Project,
    Routine,
    Skill,
    SkillVisibility,
    User,
)
from tests.migration_support import deployment  # noqa: F401 -- pytest fixture


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def usage_env(isolated_db, tmp_path):
    """Fresh SQLite + DuckDB stores seeded with two users (alice and bob)."""
    db_store = AnalyticsStore(tmp_path / "analytics.duckdb").open()
    prev_store = analytics_store_mod.get_store()
    analytics_store_mod.set_store(db_store)
    ledger = Ledger(db_store)

    async def _seed():
        async with isolated_db.AsyncSessionLocal() as db:
            alice = User(email="alice@example.com", name="Alice", api_key="key-alice")
            bob = User(email="bob@example.com", name="Bob", api_key="key-bob")
            db.add_all([alice, bob])
            await db.flush()

            proj_a = Project(id="proj-a", user_id=alice.id, name="Inbox Triage")
            proj_b = Project(id="proj-b", user_id=bob.id, name="Bob Secret Project")
            db.add_all([proj_a, proj_b])
            await db.flush()

            rout_a = Routine(
                id="rout-a",
                project_id=proj_a.id,
                user_id=alice.id,
                name="Daily Receipt Filing",
                prompt="File receipts",
            )
            rout_b = Routine(
                id="rout-b",
                project_id=proj_b.id,
                user_id=bob.id,
                name="Bob Secret Routine",
                prompt="Secret",
            )
            db.add_all([rout_a, rout_b])
            await db.flush()

            skill_a = Skill(
                id="skill-a",
                creator_id=alice.id,
                name="Receipt Naming Rules",
                description="Naming conventions",
                content="Rename to YYYY-MM-DD",
                visibility=SkillVisibility.PRIVATE,
            )
            skill_b = Skill(
                id="skill-b",
                creator_id=bob.id,
                name="Bob Private Skill",
                description="Private",
                content="Secret",
                visibility=SkillVisibility.PRIVATE,
            )
            db.add_all([skill_a, skill_b])

            conv_a1 = Conversation(
                id="conv-a1",
                user_id=alice.id,
                project_id=proj_a.id,
                custom_name="January receipts",
                created_at=datetime(2026, 1, 10, 9, 0, 0),
                last_message_at=datetime(2026, 1, 10, 10, 0, 0),
            )
            conv_a2 = Conversation(
                id="conv-a2",
                user_id=alice.id,
                project_id=proj_a.id,
                routine_id=rout_a.id,
                custom_name="Daily Receipt Filing",
                created_at=datetime(2026, 2, 5, 8, 0, 0),
                last_message_at=datetime(2026, 2, 5, 8, 30, 0),
            )
            conv_a_standalone = Conversation(
                id="conv-a3",
                user_id=alice.id,
                auto_title="Quick question",
                created_at=datetime(2026, 2, 12, 12, 0, 0),
                last_message_at=datetime(2026, 2, 12, 12, 5, 0),
            )
            conv_a_inf = Conversation(
                id="conv-a-inf",
                user_id=alice.id,
                origin="inference_api",
                created_at=datetime(2026, 2, 12, 13, 0, 0),
                last_message_at=datetime(2026, 2, 12, 13, 1, 0),
            )
            conv_b1 = Conversation(
                id="conv-b1",
                user_id=bob.id,
                project_id=proj_b.id,
                routine_id=rout_b.id,
                custom_name="Bob Chat",
                created_at=datetime(2026, 1, 15, 9, 0, 0),
                last_message_at=datetime(2026, 1, 15, 9, 30, 0),
            )
            db.add_all([conv_a1, conv_a2, conv_a_standalone, conv_a_inf, conv_b1])

            # Alice action requests
            ar_a1 = ActionRequest(
                user_id=alice.id,
                conversation_id=conv_a1.id,
                request_type="upload_to_drive",
                params={
                    "folder_id": "fld-tax",
                    "folder_name": "2026 Receipts",
                    "files": [
                        {"path": "att1.pdf", "filename": "2026-01-10_acme.pdf"},
                        {"path": "att2.pdf", "filename": "2026-01-10_cloud.pdf"},
                    ],
                },
                reasoning="Upload renamed receipts to Drive.",
                status=ActionRequestStatus.EXECUTED,
                result={
                    "success": True,
                    "count": 2,
                    "files": [
                        {
                            "file_id": "df-1",
                            "name": "2026-01-10_acme.pdf",
                            "url": "https://drive.google.com/file/d/df-1/view",
                        },
                        {
                            "file_id": "df-2",
                            "name": "2026-01-10_cloud.pdf",
                            "url": "https://drive.google.com/file/d/df-2/view",
                        },
                    ],
                },
                created_at=datetime(2026, 1, 10, 9, 30, 0),
                resolved_at=datetime(2026, 1, 10, 9, 31, 0),
            )
            # Legacy single-file upload_to_drive shape
            ar_a2 = ActionRequest(
                user_id=alice.id,
                conversation_id=conv_a2.id,
                request_type="upload_to_drive",
                params={
                    "path": "invoice.pdf",
                    "filename": "2026-02-05_invoice.pdf",
                    "new_folder_name": "Feb Receipts",
                },
                reasoning="Upload single invoice.",
                status=ActionRequestStatus.EXECUTED,
                result={
                    "success": True,
                    "file_id": "df-3",
                    "name": "2026-02-05_invoice.pdf",
                    "url": "https://drive.google.com/file/d/df-3/view",
                    "folder_id": "fld-feb",
                    "folder_name": "Feb Receipts",
                },
                created_at=datetime(2026, 2, 5, 8, 15, 0),
                resolved_at=datetime(2026, 2, 5, 8, 16, 0),
            )
            # Denied upload_to_drive (should not count as executed)
            ar_a3 = ActionRequest(
                user_id=alice.id,
                conversation_id=conv_a1.id,
                request_type="upload_to_drive",
                params={"files": [{"path": "wrong.pdf"}]},
                reasoning="Wrong folder.",
                status=ActionRequestStatus.DENIED,
                result={"denied": True, "feedback": "Wrong folder"},
                created_at=datetime(2026, 1, 10, 9, 20, 0),
                resolved_at=datetime(2026, 1, 10, 9, 21, 0),
            )
            # organize_drive_files
            ar_a4 = ActionRequest(
                user_id=alice.id,
                conversation_id=conv_a1.id,
                request_type="organize_drive_files",
                params={
                    "operations": [
                        {"file_id": "df-9", "name": "2026-01_renamed.pdf", "move_to_folder_id": "fld-tax"},
                    ],
                    "organize_context": [
                        {"file_id": "df-9", "current_name": "IMG_001.pdf"},
                    ],
                },
                reasoning="Rename and move existing file.",
                status=ActionRequestStatus.EXECUTED,
                result={"success": True},
                created_at=datetime(2026, 1, 11, 10, 0, 0),
                resolved_at=datetime(2026, 1, 11, 10, 1, 0),
            )
            # Bulky action request (create_skill with huge content)
            ar_a5 = ActionRequest(
                user_id=alice.id,
                conversation_id=conv_a_standalone.id,
                request_type="create_skill",
                params={
                    "name": "Big Skill",
                    "content": "X" * 5000,
                    "visibility": "private",
                },
                reasoning="Create big skill.",
                status=ActionRequestStatus.EXECUTED,
                result={"skill_id": "sk-big", "target": "user"},
                created_at=datetime(2026, 2, 12, 12, 3, 0),
                resolved_at=datetime(2026, 2, 12, 12, 4, 0),
            )
            # Bob action request (must never leak to Alice)
            ar_b1 = ActionRequest(
                user_id=bob.id,
                conversation_id=conv_b1.id,
                request_type="upload_to_drive",
                params={
                    "folder_name": "Bob Confidential",
                    "files": [{"path": "secret.pdf", "filename": "bob_secret.pdf"}],
                },
                reasoning="Bob upload.",
                status=ActionRequestStatus.EXECUTED,
                result={
                    "success": True,
                    "count": 1,
                    "files": [{"file_id": "df-bob", "name": "bob_secret.pdf", "url": "https://drive/bob"}],
                },
                created_at=datetime(2026, 1, 15, 9, 10, 0),
                resolved_at=datetime(2026, 1, 15, 9, 11, 0),
            )
            db.add_all([ar_a1, ar_a2, ar_a3, ar_a4, ar_a5, ar_b1])
            await db.commit()
            return alice.id, bob.id

    alice_id, bob_id = _run(_seed())

    # Seed DuckDB ledgers for both Alice and Bob
    ledger.record_user_message(
        conversation_id="conv-a1", user_id=alice_id, channel="web",
        project_id="proj-a", created_at=datetime(2026, 1, 10, 9, 0, 0),
    )
    ledger.record_user_message(
        conversation_id="conv-a1", user_id=alice_id, channel="web",
        project_id="proj-a", created_at=datetime(2026, 1, 10, 9, 45, 0),
    )
    ledger.record_user_message(
        conversation_id="conv-a3", user_id=alice_id, channel="slack",
        created_at=datetime(2026, 2, 12, 12, 0, 0),
    )
    ledger.record_user_message(
        conversation_id="conv-b1", user_id=bob_id, channel="web",
        project_id="proj-b", created_at=datetime(2026, 1, 15, 9, 0, 0),
    )

    ledger.record_tool_call(
        user_id=alice_id, tool_name="load_gmail_attachment", dynamic=False,
        call_type="top_level", conversation_id="conv-a1", project_id="proj-a",
        created_at=datetime(2026, 1, 10, 9, 5, 0),
    )
    ledger.record_tool_call(
        user_id=alice_id, tool_name="load_gmail_attachment", dynamic=False,
        call_type="top_level", conversation_id="conv-a1", project_id="proj-a",
        created_at=datetime(2026, 1, 10, 9, 6, 0),
    )
    ledger.record_tool_call(
        user_id=alice_id, tool_name="authed_get", dynamic=True,
        call_type="top_level", conversation_id="conv-a1", project_id="proj-a",
        service="gmail", created_at=datetime(2026, 1, 10, 9, 7, 0),
    )
    ledger.record_tool_call(
        user_id=alice_id, tool_name="authed_get", dynamic=True,
        call_type="script", conversation_id="conv-a2", project_id="proj-a",
        routine_id="rout-a", service="drive",
        created_at=datetime(2026, 2, 5, 8, 10, 0),
    )
    # Bob tool call (must never leak to Alice)
    ledger.record_tool_call(
        user_id=bob_id, tool_name="load_gmail_attachment", dynamic=False,
        call_type="top_level", conversation_id="conv-b1", project_id="proj-b",
        routine_id="rout-b", created_at=datetime(2026, 1, 15, 9, 5, 0),
    )

    ledger.record_skill_load(
        conversation_id="conv-a1", user_id=alice_id,
        skill_ids=["system:drive", "skill-a", "skill-deleted"],
        source="tool_load_skills", project_id="proj-a",
        created_at=datetime(2026, 1, 10, 9, 1, 0),
    )
    # Even if a ledger row referenced Bob's private skill id, Alice cannot see its name
    ledger.record_skill_load(
        conversation_id="conv-b1", user_id=bob_id,
        skill_ids=["skill-b"], source="tool_load_skills",
        project_id="proj-b", created_at=datetime(2026, 1, 15, 9, 1, 0),
    )
    ledger.flush()

    yield {"alice_id": alice_id, "bob_id": bob_id, "store": db_store}

    analytics_store_mod.set_store(prev_store)
    db_store.close()


# ---------------------------------------------------------------------------
# get_my_usage_summary
# ---------------------------------------------------------------------------


def test_usage_summary_scoped_to_user_and_complete(usage_env):
    data = json.loads(_run(_handle_get_my_usage_summary(usage_env["alice_id"])))
    assert data["analytics_available"] is True

    # Messages: Alice has 3 messages across 2 UTC days (Bob's message excluded)
    assert data["messages"]["total"] == 3
    assert data["messages"]["web"] == 2
    assert data["messages"]["slack"] == 1
    assert data["messages"]["active_days"] == 2

    # Conversations: 3 owned (conv-a-inf excluded because origin="inference_api")
    assert data["conversations"]["total"] == 3
    assert data["conversations"]["project"] == 1
    assert data["conversations"]["routine"] == 1
    assert data["conversations"]["standalone"] == 1

    # Tool calls: 4 total (Bob's excluded)
    assert data["tool_calls"]["total"] == 4
    top_tools = {(t["tool"], t["service"]): t["call_count"] for t in data["tool_calls"]["top_tools"]}
    assert top_tools == {
        ("load_gmail_attachment", None): 2,
        ("authed_get", "gmail"): 1,
        ("authed_get", "drive"): 1,
    }

    # Skills: labels resolved for system:* and Alice's own skill, deleted marked cleanly
    skills_by_id = {s["skill_id"]: s for s in data["skills"]["top_skills"]}
    assert set(skills_by_id) == {"system:drive", "skill-a", "skill-deleted"}
    assert skills_by_id["system:drive"]["kind"] == "system"
    assert skills_by_id["skill-a"]["name"] == "Receipt Naming Rules"
    assert skills_by_id["skill-deleted"]["kind"] == "unavailable_or_deleted"
    assert "skill-b" not in skills_by_id

    # Action requests: 5 total, 4 executed (Bob's excluded)
    assert data["action_requests"]["total"] == 5
    assert data["action_requests"]["executed"] == 4
    by_type = {
        (r["request_type"], r["status"]): r["count"]
        for r in data["action_requests"]["by_type_and_status"]
    }
    assert by_type[("upload_to_drive", "executed")] == 2
    assert by_type[("upload_to_drive", "denied")] == 1
    assert by_type[("organize_drive_files", "executed")] == 1
    assert by_type[("create_skill", "executed")] == 1


def test_usage_summary_date_and_project_filters(usage_env):
    data = json.loads(_run(_handle_get_my_usage_summary(
        usage_env["alice_id"],
        start_date="2026-01-10",
        end_date="2026-01-10",
        project_id="proj-a",
    )))
    assert data["messages"]["total"] == 2
    assert data["tool_calls"]["total"] == 3
    assert data["action_requests"]["total"] == 2  # ar_a1 (executed) + ar_a3 (denied)
    assert data["action_requests"]["executed"] == 1


def test_usage_summary_degrades_gracefully_without_duckdb(usage_env, monkeypatch):
    monkeypatch.setattr(analytics_store_mod, "_current", None)
    data = json.loads(_run(_handle_get_my_usage_summary(usage_env["alice_id"])))
    assert data["analytics_available"] is False
    assert data["messages"] is None
    assert data["tool_calls"] is None
    assert data["conversations"]["total"] == 3
    assert data["action_requests"]["executed"] == 4


# ---------------------------------------------------------------------------
# query_my_tool_calls
# ---------------------------------------------------------------------------


def test_query_my_tool_calls_groupings_and_isolation(usage_env):
    alice_id = usage_env["alice_id"]

    # Default tool_service grouping filtered by service="gmail"
    gmail = json.loads(_run(_handle_query_my_tool_calls(alice_id, service="gmail")))
    assert gmail["total_calls"] == 1
    assert gmail["groups"][0]["tool"] == "authed_get"
    assert gmail["groups"][0]["service"] == "gmail"

    # Group by month
    by_month = json.loads(_run(_handle_query_my_tool_calls(alice_id, group_by="month")))
    months = {g["period"]: g["call_count"] for g in by_month["groups"]}
    assert months == {"2026-01": 3, "2026-02": 1}

    # Group by day
    by_day = json.loads(_run(_handle_query_my_tool_calls(alice_id, group_by="day")))
    days = {g["period"]: g["call_count"] for g in by_day["groups"]}
    assert days == {"2026-01-10": 3, "2026-02-05": 1}

    # Group by project (enriched with Alice's project name only)
    by_proj = json.loads(_run(_handle_query_my_tool_calls(alice_id, group_by="project")))
    assert len(by_proj["groups"]) == 1
    assert by_proj["groups"][0]["project_id"] == "proj-a"
    assert by_proj["groups"][0]["project_name"] == "Inbox Triage"

    # Group by routine (enriched with Alice's routine name only)
    by_rout = json.loads(_run(_handle_query_my_tool_calls(alice_id, group_by="routine", routine_id="rout-a")))
    assert len(by_rout["groups"]) == 1
    assert by_rout["groups"][0]["routine_name"] == "Daily Receipt Filing"
    assert by_rout["groups"][0]["project_name"] == "Inbox Triage"

    # Group by conversation (enriched with conversation titles)
    by_conv = json.loads(_run(_handle_query_my_tool_calls(alice_id, group_by="conversation")))
    titles = {g["conversation_id"]: g["conversation_title"] for g in by_conv["groups"]}
    assert titles == {
        "conv-a1": "January receipts",
        "conv-a2": "Daily Receipt Filing",
    }
    assert "conv-b1" not in titles


def test_query_my_tool_calls_unavailable_when_duckdb_closed(usage_env, monkeypatch):
    monkeypatch.setattr(analytics_store_mod, "_current", None)
    data = json.loads(_run(_handle_query_my_tool_calls(usage_env["alice_id"])))
    assert data["error"] == "analytics_unavailable"


# ---------------------------------------------------------------------------
# list_my_action_requests
# ---------------------------------------------------------------------------


def test_list_action_requests_drive_upload_exact_counts_and_isolation(usage_env):
    alice_id = usage_env["alice_id"]
    data = json.loads(_run(_handle_list_my_action_requests(
        alice_id,
        request_type="upload_to_drive",
        status="executed",
    )))
    assert data["count"] == 2
    assert data["has_more"] is False
    assert data["next_cursor"] is None

    # Newest first: ar_a2 (Feb 5, legacy single-file) then ar_a1 (Jan 10, 2-file batch)
    feb, jan = data["action_requests"]
    assert feb["routine_name"] == "Daily Receipt Filing"
    assert feb["project_name"] == "Inbox Triage"
    assert feb["summary"]["file_count"] == 1
    assert feb["summary"]["uploaded_count"] == 1
    assert feb["summary"]["folder_name"] == "Feb Receipts"
    assert feb["summary"]["created_folder"] is True
    assert feb["summary"]["files"][0]["path"] == "invoice.pdf"
    assert feb["summary"]["files"][0]["uploaded_name"] == "2026-02-05_invoice.pdf"

    assert jan["conversation_title"] == "January receipts"
    assert jan["summary"]["file_count"] == 2
    assert jan["summary"]["uploaded_count"] == 2
    assert jan["summary"]["folder_name"] == "2026 Receipts"
    assert [f["uploaded_name"] for f in jan["summary"]["files"]] == [
        "2026-01-10_acme.pdf",
        "2026-01-10_cloud.pdf",
    ]

    # Exact total files uploaded across all executed upload_to_drive requests: 3
    assert sum(r["summary"]["uploaded_count"] for r in data["action_requests"]) == 3


def test_list_action_requests_organize_and_bulky_payload_handling(usage_env):
    alice_id = usage_env["alice_id"]

    org = json.loads(_run(_handle_list_my_action_requests(
        alice_id, request_type="organize_drive_files",
    )))
    assert org["count"] == 1
    op = org["action_requests"][0]["summary"]["operations"][0]
    assert op["current_name"] == "IMG_001.pdf"
    assert op["name"] == "2026-01_renamed.pdf"

    # Compact summary strips bulky `content` from create_skill
    compact = json.loads(_run(_handle_list_my_action_requests(
        alice_id, request_type="create_skill", include_details=False,
    )))
    item = compact["action_requests"][0]
    assert "params" not in item
    assert "content" not in item["summary"]["params"]
    assert item["summary"]["params"]["name"] == "Big Skill"

    # include_details=True includes params but truncates huge strings
    detailed = json.loads(_run(_handle_list_my_action_requests(
        alice_id, request_type="create_skill", include_details=True,
    )))
    content = detailed["action_requests"][0]["params"]["content"]
    assert content.endswith("...[truncated]")
    assert len(content) < 2100


def test_list_action_requests_cursor_pagination(usage_env):
    alice_id = usage_env["alice_id"]
    seen_ids = []
    cursor = None
    pages = 0
    while True:
        page = json.loads(_run(_handle_list_my_action_requests(
            alice_id, limit=2, cursor=cursor,
        )))
        pages += 1
        seen_ids.extend(r["id"] for r in page["action_requests"])
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        cursor = page["next_cursor"]
        assert cursor is not None

    assert pages == 3
    assert len(seen_ids) == 5
    assert len(set(seen_ids)) == 5


def test_usage_tools_input_validation(usage_env):
    alice_id = usage_env["alice_id"]
    assert "error" in json.loads(_run(_handle_get_my_usage_summary(
        alice_id, start_date="not-a-date",
    )))
    assert "error" in json.loads(_run(_handle_get_my_usage_summary(
        alice_id, start_date="2026-03-01", end_date="2026-02-01",
    )))
    assert "error" in json.loads(_run(_handle_query_my_tool_calls(
        alice_id, group_by="user_id",
    )))
    assert "error" in json.loads(_run(_handle_list_my_action_requests(
        alice_id, status="bogus",
    )))
    assert "error" in json.loads(_run(_handle_list_my_action_requests(
        alice_id, cursor="malformed",
    )))


# ---------------------------------------------------------------------------
# Security: RunProfile, system skill, and sandbox script bridge
# ---------------------------------------------------------------------------


def test_system_usage_stats_skill_registered_and_renders_tool_reference():
    assert "system:usage_stats" in CATALOG
    [loaded] = load_system_skills(["system:usage_stats"], {}, "http://localhost:8000", "k")
    content = loaded["content"]
    assert "## Tool reference" in content
    for name in ("get_my_usage_summary", "query_my_tool_calls", "list_my_action_requests"):
        assert name in content
        assert name in SCRIPT_TOOL_CALL_ALLOWLIST


@pytest.mark.parametrize("tool_name", [
    "get_my_usage_summary",
    "query_my_tool_calls",
    "list_my_action_requests",
])
@pytest.mark.parametrize("kwargs", [
    {"is_public": True},
    {"is_user_subagent": True},
    {"is_inference_api": True},
    {"is_sub_agent": True, "is_user_subagent": True},
    {"is_sub_agent": True, "is_inference_api": True},
    {"is_script": True, "block_mutating_tools": True},
])
def test_usage_tools_blocked_in_restricted_runs(tool_name, kwargs):
    res_str, _ = _run(_dispatch_tool_call(
        app=None,
        provider=None,
        user={"id": 1, "email": "alice@example.com"},
        conversation_id="c1",
        timezone="UTC",
        tool_name="tool_call",
        args={"tool_name": tool_name, "arguments": {}},
        **kwargs,
    ))
    assert "error" in json.loads(res_str)


@pytest.mark.parametrize("tool_name", [
    "get_my_usage_summary",
    "query_my_tool_calls",
    "list_my_action_requests",
])
def test_restricted_sandbox_lease_blocks_usage_tools_with_403(tool_name):
    lease = SandboxLease(
        user_id=1, conversation_id="c", expires_at=1e12, block_mutating_tools=True,
    )
    dispatch = AsyncMock(return_value=('{"ok": true}', []))
    with patch("chat.gemini_api.tool_dispatch._dispatch_tool_call", dispatch):
        resp = _run(script_tool_call_endpoint(
            ScriptToolCallRequest(tool_name=tool_name, arguments={}),
            user={"id": 1, "email": "alice@example.com"},
            lease=lease,
        ))
    assert resp.status_code == 403
    assert dispatch.await_count == 0


def test_unrestricted_sandbox_lease_allows_usage_tools(usage_env):
    lease = SandboxLease(
        user_id=usage_env["alice_id"],
        conversation_id="conv-a1",
        expires_at=1e12,
        block_mutating_tools=False,
    )
    resp = _run(script_tool_call_endpoint(
        ScriptToolCallRequest(
            tool_name="list_my_action_requests",
            arguments={"request_type": "upload_to_drive", "status": "executed"},
        ),
        user={"id": usage_env["alice_id"], "email": "alice@example.com"},
        lease=lease,
    ))
    assert resp.status_code == 200
    payload = json.loads(resp.body)
    assert payload["count"] == 2


def test_action_requests_user_type_created_index_migration(deployment):  # noqa: F811
    """Alembic upgrade/downgrade creates and drops ix_action_requests_user_type_created."""
    import sqlite3
    from config import encryption

    encryption.create_key_file(deployment.password, deployment.key_file)
    deployment.alembic("upgrade", "f3a9d1c7e5b2")

    def _indexes() -> set[str]:
        conn = sqlite3.connect(deployment.db_path)
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='action_requests'"
            ).fetchall()
            return {r[0] for r in rows}
        finally:
            conn.close()

    assert "ix_action_requests_user_type_created" not in _indexes()
    deployment.alembic("upgrade", "a8d4c2f91e63")
    assert "ix_action_requests_user_type_created" in _indexes()
    deployment.alembic("downgrade", "f3a9d1c7e5b2")
    assert "ix_action_requests_user_type_created" not in _indexes()
    deployment.alembic("upgrade", "head")
    assert "ix_action_requests_user_type_created" in _indexes()
