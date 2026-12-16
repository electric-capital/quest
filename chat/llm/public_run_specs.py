"""Tool wording for a public AutoProject run's prompt.

The shared docs and tables descriptions speak of user docs and projects, which
a public run cannot reach. Only a public prompt documents these tools inline (a
private run reads them in ``system:quest_docs`` / ``system:tables``), so only it
needs the variants. ``copy_file`` differs in one phrase: a public run shows
images from ``autoproject://``. The variants change what the model reads, never
what a tool accepts: the services enforce the targets and scopes.
"""

from __future__ import annotations

import copy

from chat.llm.base import ToolSpec


def _reworded_spec(
    registry: dict[str, ToolSpec], name: str, *,
    description: tuple[str, str] | None = None, required: tuple[str, ...] = (),
    **parameters: dict,
) -> ToolSpec:
    """A copy of tool *name*'s spec with one description passage replaced, the
    given parameter schemas updated and *required* parameters added. A passage
    that is no longer in the description raises at import, so the two wordings
    cannot drift apart silently."""
    spec = copy.deepcopy(registry[name])
    if description is not None:
        old, new = description
        if spec["description"].count(old) != 1:
            raise ValueError(f"{name}: passage not found once: {old[:60]!r}")
        spec["description"] = spec["description"].replace(old, new)
    for param, changes in parameters.items():
        schema = spec["parameters"]["properties"][param]
        schema.update(changes)
        if "enum" in changes and schema.get("default") not in changes["enum"]:
            schema.pop("default", None)
    spec["parameters"]["required"] = [*spec["parameters"].get("required", []), *required]
    return spec


def _public_run_scope(noun: str) -> dict:
    return {
        "enum": ["autoproject", "all"],
        "description": (
            f"'autoproject' = this AutoProject's {noun}, the only ones visible "
            "here; 'all' (default) returns the same."
        ),
    }


def public_run_tool_specs(registry: dict[str, ToolSpec]) -> dict[str, ToolSpec]:
    """The reworded specs by tool name, derived from *registry*'s."""
    return {
        "copy_file": _reworded_spec(
            registry, "copy_file",
            description=("achments, inline images, run_script", "achments, run_script"),
        ),
        "list_docs": _reworded_spec(
            registry, "list_docs",
            description=(
                "documents kept inside Quest, owned by the user (scope 'user') or by a "
                "project (scope 'project'): this conversation's project docs, plus the "
                "read-only public docs this project was given access to -- newest "
                "updated first.",
                "documents kept inside Quest: this AutoProject's docs, newest updated first.",
            ),
            scope=_public_run_scope("docs"),
        ),
        "search_docs": _reworded_spec(registry, "search_docs", scope=_public_run_scope("docs")),
        "create_doc": _reworded_spec(
            registry, "create_doc",
            description=(
                "target 'user' (default) creates one of the user's own docs; user docs "
                "are always private, so target 'user' is refused in a public "
                "conversation (in a public project use target=\"project\"). target "
                "'project' creates a doc of this conversation's project, visible only "
                "from that project's conversations; it takes the project's mode (public "
                "in a public project, private otherwise). No doc's mode can be changed "
                "later. Titles are unique per user (per project for project docs), "
                "case-insensitively.",
                "target must be 'autoproject': a public doc of this AutoProject. No "
                "doc's mode can be changed later. Titles are unique per AutoProject, "
                "case-insensitively.",
            ),
            target={
                "enum": ["autoproject"],
                "description": "Always 'autoproject': a doc of this AutoProject.",
            },
            required=("target",),
        ),
        "add_doc_image": _reworded_spec(
            registry, "add_doc_image",
            workspace_path={
                "description": (
                    "Path of the image in this run's workspace, without a scheme. An "
                    "AutoProject file must be copied there first (`copy_file` from "
                    "`autoproject://` to `chat://`)."
                ),
            },
        ),
        "list_tables": _reworded_spec(
            registry, "list_tables",
            description=(
                "user tables (scope 'user': the user's own and those shared with them; "
                "never in a public conversation), this conversation's project tables "
                "(scope 'project'), and in a private project the read-only public "
                "tables it was given access to.",
                "this AutoProject's tables.",
            ),
            scope=_public_run_scope("tables"),
        ),
    }
