"""The Quest Docs access rule -- the ONE place the matrix is documented.

The procedure that applies it lives in ``chat/artifact_access.py``
(shared with Quest Tables); this module maps it to :class:`DocAccess`.

Invariant 3 of the Quest Docs spec: every read/write decision about a doc
goes through :func:`resolve_doc_access`. The model-facing tools, the HTTP
routes, the ``write_doc`` action request (pre-card AND approve time),
``list_docs`` / ``search_docs`` and the system prompt consume the returned
:class:`DocAccess`; none of them re-derive any part of the rule below.

The matrix (rows = the doc, columns = who asks from which conversation;
"recipient" = a share recipient; the last column covers sub_agent,
inference_api, user_subagent and script runs)::

    | Doc                   | Private  | Private      | Public | Public      | Read-only |
    |                       | owner    | recipient    | owner  | recipient   | run kinds |
    |-----------------------|----------|--------------|--------|-------------|-----------|
    | Private, unshared     | Free     | n/a (Hidden) | Hidden | n/a(Hidden) | Read      |
    | Private, shared (any) | Approval | read: Read   | Hidden | Hidden      | Read      |
    |                       |          | write: Appr. |        |             |           |
    | Public, unshared      | Read     | n/a (Hidden) | Free   | n/a(Hidden) | Read (*)  |
    | Public, shared        | Read     | Read         | Free   | read: Read  | Read (*)  |
    |                       |          |              |        | write: Free |           |

(*) scripts included: a sandbox script carries the project, AutoProject and
mode of the conversation that launched it, so it has that conversation's
reach. (Public containers have no tool bridge, so no script reads a public
doc today; the rule needs no special case for it.)

A user doc (neither ``project_id`` nor ``autoproject_id``) is always
private: the "Public" rows only ever describe docs of a public project or
of a public AutoProject, and every "Public owner / Public recipient" cell
of a user doc is Hidden. Their two "Public" columns are the conversations
of the doc's own public project or the runs of its own public AutoProject.
The "Private owner" cell of the Public rows is reached from the owner's
standalone conversations and, like "Private recipient" (project docs
only), from the conversations of a private project that lists the doc's
project or AutoProject under Project Access (rule 2): there a public doc
is readable, never writable. A stored ``mode="public"`` on a user doc (a
leftover of the dropped user-doc mode switch; migration ``e1b7c4d9a2f6``
flips them) is evaluated as ``private`` for every decision below.

(Read-only run kinds read only docs they can see: rules 1-3 below still
apply to them.)

- **Free**: the write tool succeeds without a card.
- **Approval**: the tool refuses with ``approval_required`` and the change
  goes through a ``write_doc`` action request.
- **Read**: readable; writes refuse with ``deny_reason``.
- **Hidden**: behaves exactly like a nonexistent id (:data:`HIDDEN`, no
  ``deny_reason``, reported with ``doc_not_found_message``).

Rules layered on the matrix, applied in this order:

1. No relationship (not the owner, no matching share row) -> Hidden. A
   share row with ``user_id=None`` grants everyone on the install.
2. Project docs follow the matrix only from conversations of that same
   project (and from the UI). From every other conversation they are at
   most readable, in two cases, else Hidden:

   - The OWNER's standalone conversations (``project_id`` None, not
     public) see the docs of all of the owner's projects, whatever their
     mode, read-only (``DENY_OUTSIDE_PROJECT``; for a public doc the
     public-from-private wording applies instead). Share recipients get
     nothing from this: a shared project doc stays Hidden to all of the
     recipient's conversations.
   - A PUBLIC doc (a doc of a public project) is visible, read-only, from
     the conversations of a private project whose owner listed the doc's
     project among the project's **doc sources**
     (``doc_source_project_ids``, Project Settings > Project Access; stored
     in ``project_doc_sources``), so what a chosen public project gathers
     can be read there. Standalone conversations have no doc sources.

   Other projects' conversations see Hidden, public conversations stay
   confined to their own project's docs, and a sandbox script reaches what
   the conversation that launched it reaches (it carries that
   conversation's project and mode; ``chat/sandbox_tokens.py``).
   AutoProject docs (``autoproject_id`` set, in their AutoProject's mode)
   follow the same shape: the matrix applies only from the runs of that
   AutoProject (the caller's ``autoproject_id``) and from the UI. From
   every other conversation only the OWNER reads them, read-only:

   - from the other private standalone conversations, another private
     AutoProject's runs included, whatever the doc's mode
     (``DENY_OUTSIDE_AUTOPROJECT``; the public-from-private wording for a
     public doc);
   - a PUBLIC doc from the conversations of a private project that lists
     the AutoProject under Project Access (``doc_source_autoproject_ids``;
     stored in ``project_autoproject_sources``).

   Other project conversations, every other public conversation (a public
   project's, another public AutoProject's run) and share recipients'
   conversations see Hidden. All of this holds only while the
   ``autoprojects`` gate is open for the calling user
   (``autoprojects_enabled``): without it an AutoProject doc is Hidden
   from everyone, the owner and the UI included.
3. A public conversation never learns of a private doc (Hidden, even for
   the owner and even with a write share).
4. Read-only run kinds (sub-agents, inference-API runs, cross-user subagent
   runs, sandbox scripts) can read whatever they can see and never write.
5. ``ui`` (the HTTP routes): Free for the owner or a write share, else
   Read. Ownership-only operations (rename, delete) are a separate route
   check, not part of this matrix; no doc's mode can be switched.
6. Slack-driven runs cannot open action requests, so an Approval verdict
   becomes a denial there.
7. The owner's **require approval** switch (``docs.require_approval``,
   the "Require approval for agent writes" checkbox in the doc header
   menu): every Free verdict a *conversation* would get becomes Approval
   (``required_by_owner=True`` on the verdict, so the notes say why) --
   the owner's unshared private doc and a public doc in its public
   project or AutoProject included (public conversations open the
   ``write_doc`` card;
   it is one of the public-safe action request types,
   ``PUBLIC_ACTION_REQUEST_TYPES`` in ``chat/llm/tool_schemas.py``).
   Where no approval card can be opened the write is denied instead:
   Slack-driven runs (``DENY_SLACK_APPROVAL_REQUIRED``). Read verdicts,
   Hidden cells, the read-only run kinds and the ``ui`` column (a person
   editing is never approval-gated, invariant 5) are unchanged.

Taint (invariant 1): a private conversation never gets a non-denied write
verdict on a public doc, and a conversation only creates docs in its own
mode -- :func:`creation_mode` for project and AutoProject docs, while user
docs (always private) cannot be created from a public conversation at all.

Callers pass ``is_public=False`` and ``project_id=None`` for the ``ui`` run
kind; a ``script`` caller carries the ``project_id``, ``autoproject_id`` and
``is_public`` of the conversation that launched it (from its sandbox lease)
and no conversation id. A run of a public AutoProject passes
``is_public=True`` with no ``project_id``. Everything but a private project
conversation (a script launched from one included) passes the empty default
``doc_source_project_ids`` / ``doc_source_autoproject_ids``; the doc service
loads the project's sources.

The procedure itself lives in ``chat/artifact_access.py`` (shared with the
Quest Tables resolver, ``chat/tables/access.py``, whose matrix is the same
plus a schema verdict); this module owns the doc verdict type and wording.
A denied verdict keeps the procedure's machine-readable cause beside its
text (``DocAccess.deny_cause``) for the callers that must tell causes
apart; no payload carries it.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from chat import artifact_access
from chat.artifact_access import (
    READ_ONLY_RUN_KINDS,
    RUN_KINDS,
    WRITE_VERDICTS,
    DenyCause,
    WriteVerdict,
)
from chat.docs.constants import DOC_MODES

__all__ = [
    "APPROVAL_REQUIRED_WRITE_NOTE",
    "APPROVAL_WRITE_NOTE",
    "DENY_INFERENCE_API",
    "DENY_OUTSIDE_AUTOPROJECT",
    "DENY_OUTSIDE_PROJECT",
    "DENY_PUBLIC_DOC_FROM_PRIVATE",
    "DENY_READ_ONLY_SHARE",
    "DENY_SCRIPT",
    "DENY_SLACK_APPROVAL_REQUIRED",
    "DENY_SLACK_NEEDS_APPROVAL",
    "DENY_SUB_AGENT",
    "DENY_UI_READ_ONLY",
    "DENY_USER_SUBAGENT",
    "HIDDEN",
    "READ_ONLY_RUN_KINDS",
    "RUN_KINDS",
    "WRITE_VERDICTS",
    "DocAccess",
    "WriteVerdict",
    "creation_mode",
    "effective_share",
    "resolve_doc_access",
    "write_note",
]

# The procedure and RUN_KINDS / READ_ONLY_RUN_KINDS live in
# chat.artifact_access (shared with chat.tables.access) and are re-exported
# here; doc modes are the shared modes.
assert tuple(DOC_MODES) == artifact_access.MODES

# Model/user-facing deny reasons. Tools, routes and docs reference these
# constants; the text never names or hints at a hidden doc.
DENY_SUB_AGENT = "Only the top-level agent writes docs; return the content to it."
DENY_INFERENCE_API = "Inference API runs are read-only; docs cannot be written here."
DENY_USER_SUBAGENT = "Cross-user subagent runs are read-only; return the content to the caller."
DENY_SCRIPT = (
    "Sandbox scripts have read-only access to docs; the agent writes docs with the doc tools."
)
DENY_READ_ONLY_SHARE = "You have read-only access to this shared doc."
DENY_PUBLIC_DOC_FROM_PRIVATE = (
    "Public docs are written only from public conversations; from this private "
    "one the doc is read-only."
)
DENY_OUTSIDE_PROJECT = (
    "This doc belongs to a project and is written only from that project's "
    "conversations or in the Quest UI; here it is read-only."
)
DENY_OUTSIDE_AUTOPROJECT = (
    "This doc belongs to an AutoProject and is written only from that "
    "AutoProject's runs or in the Quest UI; here it is read-only."
)
DENY_SLACK_NEEDS_APPROVAL = (
    "This doc is shared, so changes need an approval card, which Slack-driven "
    "conversations cannot open. Continue from the Quest web UI."
)
DENY_SLACK_APPROVAL_REQUIRED = (
    "The owner requires approval for every change to this doc, and "
    "Slack-driven conversations cannot open approval cards. Continue from "
    "the Quest web UI."
)
DENY_UI_READ_ONLY = "You have read-only access to this doc."

APPROVAL_WRITE_NOTE = "shared private doc: use create_action_request(write_doc)"
APPROVAL_REQUIRED_WRITE_NOTE = (
    "owner requires approval for every change: use create_action_request(write_doc)"
)

# artifact_access deny cause -> doc wording.
_DENY_TEXT = {
    "sub_agent": DENY_SUB_AGENT,
    "inference_api": DENY_INFERENCE_API,
    "user_subagent": DENY_USER_SUBAGENT,
    "script": DENY_SCRIPT,
    "read_only_share": DENY_READ_ONLY_SHARE,
    "public_from_private": DENY_PUBLIC_DOC_FROM_PRIVATE,
    "outside_project": DENY_OUTSIDE_PROJECT,
    "outside_autoproject": DENY_OUTSIDE_AUTOPROJECT,
    "slack_needs_approval": DENY_SLACK_NEEDS_APPROVAL,
    "slack_approval_required": DENY_SLACK_APPROVAL_REQUIRED,
    "ui_read_only": DENY_UI_READ_ONLY,
}
assert set(_DENY_TEXT) == set(artifact_access.DENY_CAUSES)


@dataclass(frozen=True)
class DocAccess:
    """What one caller may do with one doc.

    ``visible=False`` means "behave as if the doc does not exist"; such a
    verdict grants nothing and carries no ``deny_reason``. ``deny_reason``
    is set exactly when a visible doc's write verdict is ``"denied"``.
    ``required_by_owner`` marks an ``"approval"`` verdict that the owner's
    require-approval switch produced (rule 7) -- the only difference is the
    wording of the notes the model sees (:func:`write_note`); it is never
    set on any other verdict.

    ``deny_cause`` is the machine-readable twin of ``deny_reason``: the
    ``artifact_access.DENY_CAUSES`` entry the procedure returned
    (``CoreVerdict.cause``), set by :func:`resolve_doc_access` on every
    denied verdict and only there (never on :data:`HIDDEN`). It is for
    callers that must tell causes apart where the wording is not a key,
    such as the doc notes suggestion gate, which admits the two Slack
    causes (``slack_needs_approval``, ``slack_approval_required``): those
    deny a write only because Slack cannot open a card. It never reaches
    a payload, and equality ignores it (``compare=False``): the reason text
    already maps one-to-one to the cause, so verdicts that differ only in
    ``deny_cause`` compare equal.
    """

    visible: bool
    can_read: bool
    write: WriteVerdict
    deny_reason: str | None
    required_by_owner: bool = False
    deny_cause: DenyCause | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.write not in WRITE_VERDICTS:
            raise ValueError(f"unknown write verdict: {self.write!r}")
        if not self.visible and (
            self.can_read or self.write != "denied" or self.deny_reason is not None
        ):
            raise ValueError("a hidden doc grants nothing and carries no deny_reason")
        if self.visible and (self.deny_reason is not None) != (self.write == "denied"):
            raise ValueError("deny_reason is set exactly when a visible doc's write is denied")
        if self.required_by_owner and self.write != "approval":
            raise ValueError("required_by_owner is set only on an approval verdict")
        if self.deny_cause is not None:
            if self.deny_cause not in artifact_access.DENY_CAUSES:
                raise ValueError(f"unknown deny cause: {self.deny_cause!r}")
            if not self.visible or self.write != "denied":
                raise ValueError("deny_cause is set only on a visible doc's denied verdict")


HIDDEN = DocAccess(visible=False, can_read=False, write="denied", deny_reason=None)
_FREE = DocAccess(visible=True, can_read=True, write="free", deny_reason=None)
_APPROVAL = DocAccess(visible=True, can_read=True, write="approval", deny_reason=None)
_APPROVAL_REQUIRED = DocAccess(
    visible=True, can_read=True, write="approval", deny_reason=None, required_by_owner=True,
)


def _read_only(reason: str, cause: DenyCause) -> DocAccess:
    return DocAccess(
        visible=True, can_read=True, write="denied", deny_reason=reason, deny_cause=cause,
    )


def effective_share(doc: Mapping[str, Any], user_id: int) -> str | None:
    """The permission ``user_id`` holds through ``doc["shares"]``.

    Considers the user's own row and the everyone row (``user_id=None``);
    when both match, the higher permission wins (``write`` > ``read``), so a
    user-specific row never downgrades an everyone grant. Rows with an
    unknown permission grant nothing. Returns ``"write"``, ``"read"`` or
    None. Ownership is not a share; callers check ``owner_id`` separately.
    A missing or None ``shares`` key raises ValueError (fail closed).
    """
    return artifact_access.effective_share(doc, user_id, kind="doc")


def resolve_doc_access(
    doc: Mapping[str, Any],
    *,
    user_id: int,
    is_public: bool,
    project_id: str | None,
    run_kind: str,
    doc_source_project_ids: Collection[str] = (),
    doc_source_autoproject_ids: Collection[str] = (),
    autoproject_id: str | None = None,
    autoprojects_enabled: bool = False,
) -> DocAccess:
    """Decide visibility, readability and the write verdict for one doc.

    ``doc`` is the doc_store dict including ``shares`` (a missing or None
    ``shares`` raises -- never fail open on a partial dict). ``is_public`` /
    ``project_id`` describe the calling conversation; ``run_kind`` is one
    of :data:`RUN_KINDS`; ``doc_source_project_ids`` and
    ``doc_source_autoproject_ids`` are the public projects and public
    AutoProjects whose docs the calling (private) project may read (rule
    2), empty unless the caller is a private project conversation;
    ``autoproject_id`` is the calling run's AutoProject, None outside a run;
    ``autoprojects_enabled`` is whether the ``autoprojects`` gate is open
    for the user (``artifact_access.autoprojects_open``), and an AutoProject
    doc is hidden without it.

    A denied verdict carries both its text (``deny_reason``) and its cause
    (``deny_cause``); :data:`HIDDEN` carries neither.

    Raises ValueError for an unknown ``run_kind`` or doc mode, or a doc
    dict without its ``shares`` list.
    """
    core = artifact_access.resolve_core(
        doc,
        user_id=user_id,
        is_public=is_public,
        project_id=project_id,
        run_kind=run_kind,
        source_project_ids=doc_source_project_ids,
        source_autoproject_ids=doc_source_autoproject_ids,
        autoproject_id=autoproject_id,
        autoprojects_enabled=autoprojects_enabled,
        kind="doc",
    )
    if not core.visible:
        return HIDDEN
    if core.write == "denied":
        return _read_only(_DENY_TEXT[core.cause], core.cause)
    if core.write == "free":
        return _FREE
    return _APPROVAL_REQUIRED if core.required_by_owner else _APPROVAL


def write_note(access: DocAccess) -> str | None:
    """Short ``write_note`` for list/read results: None when writes are free."""
    if access.write == "free":
        return None
    if access.write == "approval":
        return APPROVAL_REQUIRED_WRITE_NOTE if access.required_by_owner else APPROVAL_WRITE_NOTE
    return access.deny_reason


def creation_mode(is_public: bool) -> str:
    """The mode of a doc created from a conversation: always its own mode.

    The creation half of the taint invariant: a private conversation can
    only create private docs and a public one only public docs. User docs
    are always private, so a public conversation creates docs of its
    (public) project or AutoProject only; the service refuses to create a
    user doc there.
    """
    return "public" if is_public else "private"
