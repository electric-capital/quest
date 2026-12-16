"""Docs and tables of a public AutoProject: the artifacts a public run makes
and who may read them afterwards.

- Creation takes the AutoProject's mode, from a run and from the UI.
- A public run reaches its own AutoProject's docs and tables and learns of
  nothing else: not from a list, a search, an id or a title collision.
- The owner's private standalone chats and private runs read them, a private
  project only while the AutoProject is listed under Project Access, other
  public conversations never; nobody outside the runs writes them.
- The four approval cards act as the public run that proposed them, at the
  pre-card and at approve time.
- The ``/projects/{id}/doc-sources`` routes: shapes, validation, atomicity
  and the closed ``autoprojects`` gate.

The pure access rule is in tests/test_docs_access.py and
tests/test_table_access.py.
"""

from __future__ import annotations

from types import SimpleNamespace
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from chat.action_request_types import get_handler
from chat.action_request_types.write_doc import ProposalContextError, proposal_context
from chat.autoprojects import service as autoproject_service
from chat.autoprojects.constants import autoproject_not_found_message
from chat.docs import access as doc_access
from chat.docs import service as doc_service
from chat.docs.constants import doc_not_found_message, user_doc_in_public_conversation_message
from chat.tables import access as table_access
from chat.tables import service as table_service
from chat.tables.constants import table_not_found_message
from db import autoproject_store, conversation_store, doc_store, project_store, table_store
from tests.test_autoproject_artifacts import (  # noqa: F401  (fixture + helpers)
    COLUMNS,
    _run,
    _start_run,
    _titles,
    env,
)

CARD_TYPES = ("write_doc", "create_table", "change_table_schema", "write_table_rows")


@pytest.fixture()
def world(env):  # noqa: F811
    """``env`` plus two public AutoProjects, a public project, and one doc
    and one table in every home the owner has."""
    uid = env.owner["id"]

    async def _seed():
        return SimpleNamespace(
            pub=await autoproject_store.create_autoproject(uid, title="Open", public=True),
            pub2=await autoproject_store.create_autoproject(uid, title="Open too", public=True),
            public_project=await project_store.create_project(uid, "Site", public=True),
            other_project=await project_store.create_project(uid, "Elsewhere"),
        )

    w = _run(_seed())
    w.env, w.owner, w.private, w.project = env, env.owner, env.first, env.project
    homes = {
        "pub": {"autoproject_id": w.pub["id"]},
        "pub2": {"autoproject_id": w.pub2["id"]},
        "private": {"autoproject_id": w.private["id"]},
        "project": {"project_id": w.project["id"]},
        "public_project": {"project_id": w.public_project["id"]},
        "user": {},
    }
    ui = table_service.caller_for_ui(w.owner)
    w.docs, w.tables = {}, {}
    for name, home in homes.items():
        w.docs[name] = _run(doc_service.create_doc_from_ui(w.owner, f"{name} doc", **home))
        w.tables[name] = _run(table_service.create_table(
            ui, title=f"{name} table", columns=COLUMNS, **home,
        ))
    return w


def _callers(w, **kwargs) -> tuple:
    """The same conversation as a docs and as a tables caller."""
    user = kwargs.pop("user", w.owner)
    fields = {
        "user": user, "conversation_id": "c-1", "project_id": None,
        "is_public": False, "run_kind": "top_level", "autoproject_id": None, **kwargs,
    }
    return doc_service.Caller(**fields), table_service.Caller(**fields)


def _public_run(w, autoproject=None, **kwargs) -> tuple:
    return _callers(w, is_public=True, autoproject_id=(autoproject or w.pub)["id"], **kwargs)


def _doc_homes(w, caller, scope) -> set[str]:
    ids = {row["id"] for row in _run(doc_service.list_docs(caller, scope=scope))}
    return {name for name, doc in w.docs.items() if doc["id"] in ids}


def _table_homes(w, caller, scope) -> set[str]:
    rows = _run(table_service.list_visible_tables(caller, scope=scope))
    ids = {table["id"] for table, _access in rows}
    return {name for name, table in w.tables.items() if table["id"] in ids}


def _doc_error(coro) -> str:
    with pytest.raises(doc_service.DocError) as exc:
        _run(coro)
    return str(exc.value)


def _table_error(coro) -> tuple[str, str]:
    with pytest.raises(table_service.TableError) as exc:
        _run(coro)
    return exc.value.code, str(exc.value)


def _assert_reads_but_never_writes(w, callers):
    doc, table = w.docs["pub"], w.tables["pub"]
    docs, tables = callers
    read = _run(doc_service.read_doc(docs, doc["id"]))
    assert (read["writable"], read["write_note"]) == (
        "denied", doc_access.DENY_PUBLIC_DOC_FROM_PRIVATE,
    )
    assert _doc_error(doc_service.append_to_doc(docs, doc["id"], "x")) == (
        doc_access.DENY_PUBLIC_DOC_FROM_PRIVATE
    )
    assert _run(table_service.query_rows(tables, table["id"]))[1].rows == "denied"
    assert _table_error(table_service.apply_row_write(
        tables, table["id"], "insert", {"rows": [{"Name": "x"}]},
    )) == ("denied", table_access.DENY_PUBLIC_TABLE_FROM_PRIVATE)


def _assert_hidden(w, callers, home="pub"):
    """Exactly a missing id, for reads and writes alike."""
    docs, tables = callers
    doc_id, table_id = w.docs[home]["id"], w.tables[home]["id"]
    for coro in (
        doc_service.read_doc(docs, doc_id), doc_service.append_to_doc(docs, doc_id, "x"),
    ):
        assert _doc_error(coro) == doc_not_found_message(doc_id)
    for coro in (
        table_service.query_rows(tables, table_id),
        table_service.apply_row_write(tables, table_id, "insert", {"rows": [{"Name": "x"}]}),
    ):
        assert _table_error(coro) == ("table_not_found", table_not_found_message(table_id))


# ---------------------------------------------------------------------------
# Creation
# ---------------------------------------------------------------------------


def test_created_artifacts_take_the_autoprojects_mode(world):
    docs, tables = _public_run(world)
    created = _run(doc_service.create_doc(docs, "Findings", "body", target="autoproject"))
    assert (created["mode"], created["scope"], created["autoproject_id"]) == (
        "public", "autoproject", world.pub["id"],
    )
    _run(doc_service.append_to_doc(docs, created["id"], "more"))
    table = _run(table_service.create_table(
        tables, title="Findings", autoproject_id=world.pub["id"], columns=COLUMNS,
    ))
    assert (table["mode"], table["autoproject_id"]) == ("public", world.pub["id"])
    # The UI creates of the fixture, each in its home's own mode.
    modes = {
        "pub": "public", "pub2": "public", "public_project": "public",
        "private": "private", "project": "private", "user": "private",
    }
    assert {name: doc["mode"] for name, doc in world.docs.items()} == modes
    assert {name: table["mode"] for name, table in world.tables.items()} == modes


def test_ui_mode_cannot_be_chosen_or_switched(world):
    for home, wrong, right in (("pub", "private", "public"), ("private", "public", "private")):
        ap_id = world.docs[home]["autoproject_id"]
        with pytest.raises(doc_service.DocRequestError) as exc:
            _run(doc_service.create_doc_from_ui(
                world.owner, "Nope", mode=wrong, autoproject_id=ap_id,
            ))
        assert exc.value.code == "autoproject_doc_mode_inherited"
        doc = _run(doc_service.create_doc_from_ui(
            world.owner, "Explicit", mode=right, autoproject_id=ap_id,
        ))
        assert doc["mode"] == right
        assert doc_service.mode_switch_refusal(doc).code == "autoproject_doc_mode_inherited"


def test_public_run_creates_nothing_outside_its_autoproject(world):
    docs, tables = _public_run(world)
    assert _doc_error(doc_service.create_doc(docs, "Mine", "")) == (
        user_doc_in_public_conversation_message(in_autoproject=True)
    )
    assert 'target="autoproject"' in user_doc_in_public_conversation_message(in_autoproject=True)
    assert "project conversation" in _doc_error(
        doc_service.create_doc(docs, "Mine", "", target="project")
    )
    for home in ({}, {"project_id": world.project["id"]}, {"autoproject_id": world.private["id"]}):
        code, _message = _table_error(
            table_service.create_table(tables, title="Mine", columns=COLUMNS, **home)
        )
        assert code == "mode_mismatch"


def test_a_caller_whose_mode_disagrees_with_its_autoproject_creates_nothing(world):
    """Cannot happen for a real run; fails closed in both directions."""
    for is_public, autoproject in ((False, world.pub), (True, world.private)):
        docs, tables = _callers(world, is_public=is_public, autoproject_id=autoproject["id"])
        assert "does not match its AutoProject's" in _doc_error(
            doc_service.create_doc(docs, "Leak", "secret", target="autoproject")
        )
        assert _table_error(table_service.create_table(
            tables, title="Leak", autoproject_id=autoproject["id"], columns=COLUMNS,
        ))[0] == "mode_mismatch"


def test_stores_admit_public_autoproject_rows_but_no_public_user_rows(world):
    uid = world.owner["id"]
    with pytest.raises(doc_store.DocValidationError):
        _run(doc_store.create_doc(uid, "Mine", mode="public"))
    with pytest.raises(table_store.TableValidationError):
        _run(table_store.create_table(uid, "Mine", mode="public", schema=[]))


# ---------------------------------------------------------------------------
# What a public run sees
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("run_kind", ["top_level", "sub_agent", "script"])
def test_public_run_lists_and_searches_its_own_artifacts_only(world, run_kind):
    docs, tables = _public_run(world, run_kind=run_kind)
    for scope, expected in {
        "autoproject": {"pub"}, "public": {"pub"}, "all": {"pub"},
        "user": set(), "project": set(),
    }.items():
        assert _doc_homes(world, docs, scope) == expected, scope
        assert _table_homes(world, tables, scope) == expected, scope
        hits = _run(doc_service.search_docs(docs, "doc", scope=scope))["results"]
        assert {h["id"] for h in hits} == {world.docs[n]["id"] for n in expected}, scope


def test_public_run_cannot_reach_anything_else_by_id(world):
    callers = _public_run(world)
    for home in ("pub2", "private", "project", "public_project", "user"):
        _assert_hidden(world, callers, home)
    # Not even when shared with everyone.
    _run(doc_store.add_share(world.docs["user"]["id"], None, "write"))
    _run(table_store.add_share(world.tables["user"]["id"], None, "write"))
    _assert_hidden(world, callers, "user")


def test_titles_in_use_elsewhere_are_not_revealed(world):
    docs, tables = _public_run(world)
    for home in ("pub2", "private", "project", "public_project", "user"):
        doc = _run(doc_service.create_doc(docs, f"{home} doc", "", target="autoproject"))
        assert doc["title"] == f"{home} doc"
        _run(table_service.create_table(
            tables, title=f"{home} table", autoproject_id=world.pub["id"], columns=COLUMNS,
        ))
    assert "already exists in this AutoProject" in _doc_error(
        doc_service.create_doc(docs, "PUB doc", "", target="autoproject")
    )


# ---------------------------------------------------------------------------
# Who else reads them
# ---------------------------------------------------------------------------


def test_the_owners_private_standalone_side_reads_and_never_writes(world):
    for callers in (
        _callers(world), _callers(world, autoproject_id=world.private["id"]),
    ):
        _assert_reads_but_never_writes(world, callers)
        for homes, caller in zip((_doc_homes, _table_homes), callers):
            assert "pub" in homes(world, caller, "all")
            assert homes(world, caller, "public") == set()
    assert _doc_homes(world, _callers(world)[0], "autoproject") == {"pub", "pub2", "private"}


def test_other_public_conversations_never_see_them(world):
    for callers in (
        _public_run(world, world.pub2),
        _callers(world, is_public=True, project_id=world.public_project["id"]),
    ):
        _assert_hidden(world, callers)
        for homes, caller in zip((_doc_homes, _table_homes), callers):
            assert "pub" not in homes(world, caller, "all") | homes(world, caller, "public")


def test_a_share_recipient_reads_them_in_the_ui_only(world):
    _run(doc_store.add_share(world.docs["pub"]["id"], world.env.other["id"], "write"))
    _run(table_store.add_share(world.tables["pub"]["id"], world.env.other["id"], "write"))
    _assert_hidden(world, _callers(world, user=world.env.other))
    docs, tables = _callers(world, user=world.env.other, run_kind="ui", conversation_id=None)
    assert _run(doc_service.get_visible_doc(docs, world.docs["pub"]["id"]))[1].write == "free"
    _table, access = _run(table_service.get_visible_table(tables, world.tables["pub"]["id"]))
    assert access.rows == "free"


def _set_sources(w, project_ids=(), autoproject_ids=None):
    return _run(project_store.set_doc_source_projects(
        w.owner["id"], w.project["id"], list(project_ids), autoproject_ids,
        autoprojects_enabled=True,
    ))


def test_private_project_reads_only_while_the_source_is_listed(world):
    callers = _callers(world, project_id=world.project["id"])
    _assert_hidden(world, callers)

    _set_sources(world, [], [world.pub["id"]])
    _assert_reads_but_never_writes(world, callers)
    _assert_hidden(world, callers, "pub2")
    _assert_hidden(world, _callers(world, project_id=world.other_project["id"]))
    for homes, caller in zip((_doc_homes, _table_homes), callers):
        assert homes(world, caller, "public") == {"pub"}
        assert homes(world, caller, "all") == {"pub", "project", "user"}
        assert homes(world, caller, "project") == {"project"}
        assert homes(world, caller, "autoproject") == set()
    row = _run(doc_service.list_docs(callers[0], scope="public"))[0]
    assert (row["scope"], row["autoproject_id"]) == ("autoproject", world.pub["id"])

    # Beside a project source, then removed.
    _set_sources(world, [world.public_project["id"]], [world.pub["id"]])
    assert _doc_homes(world, callers[0], "public") == {"pub", "public_project"}
    _set_sources(world, [world.public_project["id"]], [])
    assert _doc_homes(world, callers[0], "public") == {"public_project"}
    _assert_hidden(world, callers)


def test_closed_gate_and_delete_end_the_projects_access(world):
    callers = _callers(world, project_id=world.project["id"])
    _set_sources(world, [], [world.pub["id"]])
    fg = world.env.fg
    fg.set_feature_enabled(fg.FEATURE_AUTOPROJECTS, False)
    for caller in (callers, _public_run(world), _callers(world)):
        _assert_hidden(world, caller)
    assert _doc_homes(world, callers[0], "public") == set()
    assert _table_homes(world, callers[1], "public") == set()
    fg.set_feature_enabled(fg.FEATURE_AUTOPROJECTS, True)
    _assert_reads_but_never_writes(world, callers)

    _run(autoproject_service.delete_autoproject(world.owner, world.pub["id"]))
    _assert_hidden(world, callers)
    assert _run(project_store.list_doc_source_autoproject_ids(world.project["id"])) == []


def test_a_hidden_artifact_costs_the_queries_of_a_missing_one(world, monkeypatch):
    """Same body is checked everywhere above; this is the same DB work."""
    calls: list[str] = []
    for store, name in (
        (doc_store, "get_doc"), (table_store, "get_table"),
        (project_store, "list_doc_source_project_ids"),
        (project_store, "list_doc_source_autoproject_ids"),
    ):
        def spy(*args, _real=getattr(store, name), _name=name, **kwargs):
            calls.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(store, name, spy)

    def cost(coro) -> list[str]:
        calls.clear()
        with pytest.raises((doc_service.DocError, table_service.TableError)):
            _run(coro)
        return list(calls)

    missing = str(uuid.uuid4())
    for docs, tables in (
        _callers(world, project_id=world.project["id"]), _public_run(world, world.pub2),
    ):
        assert cost(doc_service.read_doc(docs, world.docs["pub"]["id"])) == cost(
            doc_service.read_doc(docs, missing)
        )
        assert cost(table_service.query_rows(tables, world.tables["pub"]["id"])) == cost(
            table_service.query_rows(tables, missing)
        )


# ---------------------------------------------------------------------------
# The four cards
# ---------------------------------------------------------------------------


def _propose(w, conversation_id, request_type, params, project_id=None) -> dict:
    handler = get_handler(request_type)
    validated = handler.validate_params(params)
    _run(handler.precard_check(
        validated, w.owner, conversation_id=conversation_id, project_id=project_id,
    ))
    return validated


def _approve(w, conversation_id, request_type, validated) -> dict:
    return _run(get_handler(request_type).execute(
        validated, w.owner, conversation_id=conversation_id, project_id=None, request_id=7,
    ))


def _write_cards(w, home) -> dict[str, dict]:
    """The cards on an existing doc or table, as proposed from a
    conversation of ``home`` itself, where they are allowed."""
    conversation_id, project_id = {
        "pub": (w.public_run, None), "private": (w.private_run, None),
        "pub2": (w.public_run2, None), "user": (str(uuid.uuid4()), None),
        "project": (str(uuid.uuid4()), w.project["id"]),
        "public_project": (str(uuid.uuid4()), w.public_project["id"]),
    }[home]
    return {
        request_type: _propose(w, conversation_id, request_type, params, project_id)
        for request_type, params in _card_params(w, home).items()
        if request_type != "create_table"
    }


def _card_params(w, home) -> dict[str, dict]:
    doc_id, table_id = w.docs[home]["id"], w.tables[home]["id"]
    return {
        "write_doc": {"operation": "append", "doc_id": doc_id, "content": "from a card"},
        "create_table": {"title": "Carded", "target": "autoproject", "columns": COLUMNS},
        "change_table_schema": {
            "table_id": table_id, "expected_schema_version": 1,
            "operations": [{"op": "add_column", "column": {"name": "Note", "type": "text"}}],
        },
        "write_table_rows": {
            "table_id": table_id, "operation": "insert", "rows": [{"Name": "Ada"}],
        },
    }


@pytest.fixture()
def carded(world):
    """The owner's require-approval switch on every doc and table (what
    makes a run's own write go through a card), and a run of each AutoProject."""
    for doc in world.docs.values():
        _run(doc_store.update_doc_metadata(doc["id"], require_approval=True))
    for table in world.tables.values():
        _run(table_store.update_table_metadata(table["id"], require_approval=True))
    world.public_run = _run(_start_run(world.owner, world.pub))["conversation_id"]
    world.public_run2 = _run(_start_run(world.owner, world.pub2))["conversation_id"]
    world.private_run = _run(_start_run(world.owner, world.private))["conversation_id"]
    return world


def test_cards_of_a_public_run_act_as_the_public_run(carded):
    docs, tables = _public_run(carded)
    doc_id, table_id = carded.docs["pub"]["id"], carded.tables["pub"]["id"]
    with pytest.raises(doc_service.DocApprovalRequired):
        _run(doc_service.append_to_doc(docs, doc_id, "x"))
    with pytest.raises(table_service.TableApprovalRequired):
        _run(table_service.apply_row_write(tables, table_id, "insert", {"rows": [{"Name": "x"}]}))

    results = {}
    for request_type, params in _card_params(carded, "pub").items():
        validated = _propose(carded, carded.public_run, request_type, params)
        mode = validated["doc_mode" if request_type == "write_doc" else "table_mode"]
        assert mode == "public", request_type
        results[request_type] = _approve(carded, carded.public_run, request_type, validated)
    assert set(results) == set(CARD_TYPES)

    assert "from a card" in _run(doc_service.read_doc(docs, doc_id))["content"]
    table, _access, rows = _run(table_service.query_rows(tables, table_id))
    assert [row["Name"] for row in rows.rows] == ["Ada"]
    assert table["schema_version"] == 2
    created = results["create_table"]
    assert (created["mode"], created["scope"], created["autoproject_id"]) == (
        "public", "autoproject", carded.pub["id"],
    )


@pytest.mark.parametrize("home", ["pub2", "private", "project", "public_project", "user"])
def test_cards_of_a_public_run_never_reach_another_home(carded, home):
    for request_type, validated in _write_cards(carded, home).items():
        with pytest.raises(ValueError, match="not found"):
            _propose(
                carded, carded.public_run, request_type, _card_params(carded, home)[request_type],
            )
        # Nor at approve time, with a card that passed its pre-card.
        with pytest.raises(RuntimeError, match="not found"):
            _approve(carded, carded.public_run, request_type, validated)


def test_cards_of_private_conversations_never_write_a_public_artifact(carded):
    cards = _write_cards(carded, "pub")
    for conversation_id in (carded.private_run, str(uuid.uuid4())):
        for request_type, validated in cards.items():
            with pytest.raises(ValueError, match="written only from public conversations"):
                _propose(
                    carded, conversation_id, request_type,
                    _card_params(carded, "pub")[request_type],
                )
            with pytest.raises(RuntimeError, match="written only from public conversations"):
                _approve(carded, conversation_id, request_type, validated)


def test_create_table_card_advice_and_private_run(carded):
    def refusal(conversation_id, target) -> str:
        with pytest.raises(ValueError) as exc:
            _propose(carded, conversation_id, "create_table", {
                "title": "Nope", "target": target, "columns": COLUMNS,
            })
        return str(exc.value)

    for target in ("user", "project"):
        text = refusal(carded.public_run, target)
        assert text.startswith("invalid_args: ") and "use target 'autoproject'" in text
    validated = _propose(
        carded, carded.private_run, "create_table", _card_params(carded, "pub")["create_table"],
    )
    assert validated["table_mode"] == "private"
    assert _approve(carded, carded.private_run, "create_table", validated)["mode"] == "private"


def test_proposal_context_fails_closed(carded, monkeypatch):
    def context(conversation_id, user=carded.owner, project_id=None):
        return _run(proposal_context(user, project_id, conversation_id))

    assert context(carded.public_run) == (True, carded.pub["id"])
    assert context(carded.private_run) == (False, carded.private["id"])
    assert context(None, project_id=carded.public_project["id"]) == (True, None)
    with pytest.raises(ProposalContextError) as exc:
        context(carded.public_run, user=carded.env.other)
    assert exc.value.code == "autoproject_not_found"

    # The run's AutoProject row is gone: every card refuses, twice.
    async def _gone(_conversation_id):
        return str(uuid.uuid4())

    cards = {
        request_type: _propose(carded, carded.public_run, request_type, params)
        for request_type, params in _card_params(carded, "pub").items()
    }
    monkeypatch.setattr(conversation_store, "get_conversation_autoproject_id", _gone)
    for request_type, params in _card_params(carded, "pub").items():
        with pytest.raises(ValueError, match="AutoProject was not found"):
            _propose(carded, carded.public_run, request_type, params)
        with pytest.raises(RuntimeError, match="AutoProject was not found"):
            _approve(carded, carded.public_run, request_type, cards[request_type])


def test_closed_gate_refuses_the_cards_like_missing_artifacts(carded):
    fg = carded.env.fg
    fg.set_feature_enabled(fg.FEATURE_AUTOPROJECTS, False)
    for request_type, params in _card_params(carded, "pub").items():
        with pytest.raises(ValueError, match="not found"):
            _propose(carded, carded.public_run, request_type, params)


# ---------------------------------------------------------------------------
# Project Access routes
# ---------------------------------------------------------------------------


@pytest.fixture()
def api(world):
    from chat import project_routes

    app = FastAPI()
    app.include_router(project_routes.router)
    app.dependency_overrides[
        project_routes.get_current_user_cookie_or_apikey_checked
    ] = lambda: world.owner
    client = TestClient(app)

    def call(method, project=None, **body):
        project_id = (project or world.project)["id"]
        kwargs = {"json": body} if method == "put" else {}
        return getattr(client, method)(f"/app/api/projects/{project_id}/doc-sources", **kwargs)

    return call


def _source_ids(resp) -> tuple[list[str], list[str]]:
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"sources", "autoproject_sources"}
    return [r["id"] for r in body["sources"]], [r["id"] for r in body["autoproject_sources"]]


def test_routes_round_trip(world, api):
    site, pub, pub2 = world.public_project["id"], world.pub["id"], world.pub2["id"]
    assert _source_ids(api("get")) == ([], [])
    resp = api("put", source_project_ids=[site], source_autoproject_ids=[pub2, pub, pub2])
    assert _source_ids(resp) == ([site], [pub, pub2])  # by title, no duplicates
    assert resp.json()["autoproject_sources"][0] == {
        "id": pub, "title": "Open", "public": True, "archived": False,
    }
    assert api("get").json() == resp.json()
    # Omitted: the AutoProject sources stay; each list replaces its own kind.
    assert _source_ids(api("put", source_project_ids=[])) == ([], [pub, pub2])
    assert _source_ids(
        api("put", source_project_ids=[], source_autoproject_ids=[pub]),
    ) == ([], [pub])
    _run(autoproject_store.set_autoproject_archived(world.owner["id"], pub, True))
    assert api("get").json()["autoproject_sources"][0]["archived"] is True
    assert _source_ids(
        api("put", source_project_ids=[], source_autoproject_ids=[]),
    ) == ([], [])


def test_routes_validate_both_lists_before_writing_either(world, api):
    site, pub = world.public_project["id"], world.pub["id"]
    api("put", source_project_ids=[], source_autoproject_ids=[pub])

    def refused(**body) -> dict:
        resp = api("put", **body)
        assert resp.status_code == 400, resp.text
        assert _source_ids(api("get")) == ([], [pub])
        return resp.json()["detail"]

    missing, theirs = str(uuid.uuid4()), world.env.theirs["id"]
    for bad in (missing, theirs):
        assert refused(source_project_ids=[site], source_autoproject_ids=[world.pub2["id"], bad]) == {
            "error": "invalid_doc_source", "message": autoproject_not_found_message(bad),
        }
    private = refused(source_project_ids=[site], source_autoproject_ids=[world.private["id"]])
    assert private["error"] == "invalid_doc_source" and "is private" in private["message"]
    # A bad project list leaves the AutoProject sources alone too.
    assert refused(
        source_project_ids=[world.other_project["id"]], source_autoproject_ids=[],
    )["error"] == "invalid_doc_source"
    assert refused(source_project_ids=[], source_autoproject_ids=[" "])["error"] == (
        "invalid_doc_source"
    )
    resp = api("put", project=world.public_project, source_project_ids=[],
               source_autoproject_ids=[pub])
    assert (resp.status_code, resp.json()["detail"]["error"]) == (
        400, "public_project_no_doc_sources",
    )


def test_routes_with_the_gate_closed(world, api):
    site, pub = world.public_project["id"], world.pub["id"]
    api("put", source_project_ids=[], source_autoproject_ids=[pub])
    fg = world.env.fg
    fg.set_feature_enabled(fg.FEATURE_AUTOPROJECTS, False)
    assert _source_ids(api("get")) == ([], [])
    # One body for an AutoProject that exists and one that does not.
    for ap_id in (pub, world.private["id"], str(uuid.uuid4())):
        resp = api("put", source_project_ids=[site], source_autoproject_ids=[ap_id])
        assert (resp.status_code, resp.json()["detail"]) == (400, {
            "error": "invalid_doc_source", "message": autoproject_not_found_message(ap_id),
        })
    # Saving what the user is shown keeps the hidden source.
    assert _source_ids(
        api("put", source_project_ids=[site], source_autoproject_ids=[]),
    ) == ([site], [])
    fg.set_feature_enabled(fg.FEATURE_AUTOPROJECTS, True)
    assert _source_ids(api("get")) == ([site], [pub])
