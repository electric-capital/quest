"""Filesystem plugin discovery, validation, and registry fan-out.

Plugins are directories under ``plugins/`` (repo root) whose ``plugin.py``
exports ``get_plugin() -> QuestPlugin``. At startup (quest.py, after the
core registries are populated) :func:`load_plugins` discovers, validates,
and registers each one. A plugin that raises on import, fails validation,
or errors during registration is logged and skipped -- a broken plugin must
never take down the server.

Discovery is a filesystem scan, not Python entry points: a fork adds a
proprietary integration by committing a directory into ``plugins/`` (and
un-ignoring it), with zero merge surface against upstream. Directories
whose name starts with ``_`` or ``.`` are skipped (``plugins/_example`` is
the in-repo smoke-test fixture, loaded only by tests).

Extra search roots can be supplied via the ``QUEST_PLUGIN_PATH``
environment variable -- an ``os.pathsep``-separated list of directories,
each traversed exactly like the in-tree ``plugins/`` dir
(``<root>/*/plugin.py``). The in-tree dir scans first, then the listed
roots in order, so on a duplicate plugin id the in-tree plugin wins (the
later duplicate fails validation and is skipped like any broken plugin).
External plugins are imported as standalone modules; unlike in-tree
plugins they cannot use ``plugins.<name>.*`` package imports, so a
multi-file external plugin manages its own imports (e.g. extends
``sys.path`` from its ``plugin.py``).

Namespacing rules enforced at load time:

- plugin ``id``: ``^[a-z][a-z0-9_]*$``, unique across plugins, and not a
  core credential-store service name.
- action-request type names and tool names: prefixed ``<id>_`` (except
  the ``unprefixed_action_types`` / ``unprefixed_tools`` grandfather
  lists for core-migrated integrations).
- system skill ids: ``system:<id>`` or ``system:<id>_...``.
- ``script_tool_allowlist``: subset of the plugin's own tool names.
- tool names must not collide with the public-project tool allowlist
  (plugin surface is always blocked in public projects), except the
  core-owned ``_PUBLIC_ALLOWLIST_MIGRATED_TOOLS`` exemptions.
- user connections: ``form`` kind needs ``fields`` + ``verify`` and no
  api_key / oauth fields; field keys short identifiers, never
  ``description`` / ``account`` / ``connection``; ``multi_connection``
  oauth / api_key specs need ``account_from``; ``connection_limit`` in
  1..50; every tool of a multi-connection plugin declares a
  ``connection`` parameter and every one of its authed_get service
  entries sets ``accepts_connection`` (which no other plugin may set).

Plugins do NOT mount ``/api/*`` HTTP routes (see config/plugin_types.py)
-- bespoke behavior lives in ``tools`` handlers instead. The one
exception: an oauth-kind user connection supplies a browser-facing
``oauth_router`` whose routes must all live under the plugin's
``/auth/<id>`` namespace (:func:`plugin_auth_prefix`: underscores in the
id are written as hyphens; validated here, mounted by quest.py via
:func:`mount_plugin_oauth_routers` after load).

Two lifecycle hooks bracket a plugin's life: ``post_load`` runs once
right after registration (inside :func:`load_plugins`) and
``on_shutdown`` runs once from the app lifespan's shutdown phase via
:func:`shutdown_plugins`.
"""

import hashlib
import importlib.util
import logging
import os
import re
import sys
from pathlib import Path
from typing import Callable

from config.plugin_types import (
    CredentialField,
    HelpLink,
    PluginTool,
    QuestPlugin,
    UserConnectionSpec,
)

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
PLUGINS_DIR = PROJECT_ROOT / "plugins"

# os.pathsep-separated list of extra plugin search roots, each scanned
# like the in-tree plugins/ dir.
PLUGIN_PATH_ENV = "QUEST_PLUGIN_PATH"

_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# Tool names that live in the core public-project allowlist
# (chat.llm.tool_schemas.PUBLIC_TOOL_CALL_ALLOWLIST) but are served by a
# core-migrated plugin, mapped to the ONLY plugin id allowed to register
# them. Public-project availability stays a core decision -- the allowlist
# itself is core-owned and plugins cannot extend it -- this mapping merely
# exempts the named (tool, plugin) pairs from the "plugin tools never in
# the public allowlist" validation rule so the migrated tool keeps working.
_PUBLIC_ALLOWLIST_MIGRATED_TOOLS: dict[str, str] = {
    # Outbound-only self-DM with a fixed recipient; see the rationale on
    # the allowlist entry in chat/llm/tool_schemas.py.
    "send_slack_dm_to_self": "slack",
}

# Loaded-and-registered plugins, in load order.
_LOADED: list[QuestPlugin] = []


def get_loaded_plugins() -> tuple[QuestPlugin, ...]:
    """Return the successfully registered plugins, in load order."""
    return tuple(_LOADED)


def get_loaded_plugin(plugin_id: str) -> QuestPlugin | None:
    """Return the loaded plugin with the given id, or None."""
    for plugin in _LOADED:
        if plugin.id == plugin_id:
            return plugin
    return None


# Plugin ids whose /auth/<id> namespace (plugin_auth_prefix) is taken by
# core routers: auth/connections.py and auth/service_key.py.
_RESERVED_PLUGIN_IDS = frozenset({"connections", "service_key"})


def plugin_auth_prefix(plugin_id: str) -> str:
    """The URL namespace of a plugin's oauth-kind connection router.

    ``/auth/<id>`` with the id's underscores written as hyphens
    (``google_admin`` -> ``/auth/google-admin``), matching the core
    ``/auth/google-services`` style. Plugin ids cannot contain hyphens, so
    two ids never map to the same namespace.
    """
    return "/auth/" + plugin_id.replace("_", "-")


def plugin_server_available(plugin: QuestPlugin) -> bool:
    """Whether a plugin's server-level configuration makes it available.

    Mirrors the admin credential card's "configured" computation: a plugin
    with a ``credential_schema`` is available only when its store file
    exists and its ``is_configured`` predicate (default: any stored config
    counts) accepts the stored config. A plugin without a credential schema
    has no server-level switch and is always available.

    This is one half of the combined per-user gate: a plugin service counts
    as connected in ``get_user_connected_services()`` only when the server
    is configured AND the user is connected, so an admin disabling the
    server config immediately hides the plugin's skills/tools for keyed
    users instead of leaving them to fail at call time.
    """
    if not plugin.credential_schema:
        return True
    from config.service_credentials import read_service_credentials
    config = read_service_credentials(plugin.id)
    if config is None:
        return False
    predicate = plugin.is_configured or (lambda _config: True)
    try:
        return bool(predicate(config))
    except Exception:
        logger.exception(
            "Plugin %r is_configured predicate raised; treating as unavailable",
            plugin.id,
        )
        return False


def plugin_is_connectionless(plugin: QuestPlugin) -> bool:
    """Whether a plugin has nothing to connect, server-side or per-user.

    A plugin that declares neither a ``credential_schema`` (no admin card)
    nor a ``user_connection`` (no Data Connections row) wraps a free,
    public upstream -- the in-tree SEC EDGAR plugin -- and is reachable by
    every user of every deployment. Its ``connected_services`` key is
    therefore always true, which must not read as the user having
    connected something: GET /me's ``has_any_service_connected`` (the
    first-run "open Settings" nudge) skips these ids like the capability
    pseudo-keys. Such a plugin's skills are normally ungated
    (``requires=None``), its tools unadvertised-gated (no
    ``requires_service``).
    """
    return not plugin.credential_schema and plugin.user_connection is None


def connectionless_plugin_ids() -> frozenset[str]:
    """Ids of the loaded plugins with nothing to connect (see
    :func:`plugin_is_connectionless`)."""
    return frozenset(p.id for p in _LOADED if plugin_is_connectionless(p))


def _extra_plugin_roots() -> list[Path]:
    """Extra plugin search roots from the QUEST_PLUGIN_PATH env var.

    An ``os.pathsep``-separated list of directories. Empty entries and
    repeats (including the in-tree ``plugins/`` dir) are dropped; an
    entry that is not a directory is logged and skipped so a typo'd path
    is visible instead of silently loading nothing.
    """
    roots: list[Path] = []
    seen: set[Path] = {PLUGINS_DIR.resolve()}
    for part in os.environ.get(PLUGIN_PATH_ENV, "").split(os.pathsep):
        part = part.strip()
        if not part:
            continue
        root = Path(part).expanduser().resolve()
        if root in seen:
            continue
        seen.add(root)
        if not root.is_dir():
            logger.warning(
                "%s entry %s is not a directory; skipping",
                PLUGIN_PATH_ENV, part,
            )
            continue
        roots.append(root)
    return roots


def _import_plugin_module(plugin_py: Path):
    """Import a plugin's plugin.py under a stable synthetic module name."""
    module_name = f"quest_plugin_{plugin_py.parent.name.lstrip('_')}"
    existing = sys.modules.get(module_name)
    if existing is not None \
            and getattr(existing, "__file__", None) != str(plugin_py):
        # A same-named directory in another search root already claimed
        # the name; disambiguate instead of clobbering its module.
        digest = hashlib.sha256(str(plugin_py).encode("utf-8")).hexdigest()[:8]
        module_name = f"{module_name}_{digest}"
    spec = importlib.util.spec_from_file_location(module_name, plugin_py)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot build import spec for {plugin_py}")
    module = importlib.util.module_from_spec(spec)
    # Register in sys.modules first so dataclasses / relative imports inside
    # the plugin module behave normally.
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def plugin_tool_skill(plugin: QuestPlugin, tool: PluginTool) -> str:
    """The system skill id documenting *tool* (see ``PluginTool.skill``):
    the explicit ``skill`` when it is one of the plugin's own skills, else
    the plugin's single skill. Raises ValueError when neither resolves --
    a tool no skill documents would be offered by no prompt."""
    name = tool.spec.get("name", "")
    skill_ids = [skill.id for skill in plugin.system_skills]
    if tool.skill is not None:
        if tool.skill not in skill_ids:
            raise ValueError(
                f"Plugin {plugin.id!r} tool {name!r} names skill {tool.skill!r}, "
                f"which is not one of the plugin's system skills {skill_ids}"
            )
        return tool.skill
    if len(skill_ids) != 1:
        raise ValueError(
            f"Plugin {plugin.id!r} tool {name!r} must set PluginTool.skill: the "
            f"plugin declares {len(skill_ids)} system skills, so there is no "
            "default skill to document it"
        )
    return skill_ids[0]


def validate_plugin(plugin: QuestPlugin, existing_ids: set[str]) -> None:
    """Validate a plugin manifest. Raises ValueError on any violation."""
    if not isinstance(plugin, QuestPlugin):
        raise ValueError(
            f"get_plugin() must return a QuestPlugin, got {type(plugin).__name__}"
        )
    pid = plugin.id
    if not _PLUGIN_ID_RE.match(pid or ""):
        raise ValueError(
            f"Plugin id {pid!r} is invalid (must match {_PLUGIN_ID_RE.pattern})"
        )
    if pid in existing_ids:
        raise ValueError(f"Duplicate plugin id: {pid!r}")
    from config.service_credentials import KNOWN_SERVICES
    if pid in KNOWN_SERVICES:
        raise ValueError(f"Plugin id {pid!r} collides with a core service name")
    from api.instructions import PSEUDO_SERVICE_KEYS
    if pid in PSEUDO_SERVICE_KEYS:
        # The connected-services map carries feature-gate pseudo-keys (e.g.
        # "docs"); a plugin of that id would have its connected state
        # overwritten by the gate.
        raise ValueError(f"Plugin id {pid!r} is reserved (connected-services pseudo-key)")
    if pid in _RESERVED_PLUGIN_IDS:
        # plugin_auth_prefix() would mount the plugin's OAuth router on a
        # core /auth/ namespace (/auth/connections, /auth/service-key).
        raise ValueError(f"Plugin id {pid!r} is reserved (core /auth/ route namespace)")
    if not (plugin.label or "").strip():
        raise ValueError(f"Plugin {pid!r} must have a non-empty label")

    prefix = f"{pid}_"

    # Action-request handlers: string type names, <id>_-prefixed unless
    # grandfathered via unprefixed_action_types (core-migrated plugins
    # whose type names are persisted in old action_requests rows).
    handler_type_names = {str(h.type_name) for h in plugin.action_request_handlers}
    for type_name in handler_type_names:
        if not type_name.startswith(prefix) \
                and type_name not in plugin.unprefixed_action_types:
            raise ValueError(
                f"Plugin {pid!r} action-request type {type_name!r} must be "
                f"prefixed {prefix!r}"
            )
    stray = set(plugin.unprefixed_action_types) - handler_type_names
    if stray:
        raise ValueError(
            f"Plugin {pid!r} unprefixed_action_types names types it does "
            f"not declare handlers for: {sorted(stray)}"
        )

    # Tools: spec shape + <id>_ prefix (unless grandfathered via
    # unprefixed_tools -- core-migrated plugins whose tool names are baked
    # into transcripts, sandbox scripts, and skill prose) + never in the
    # public allowlist (except the core-owned migration exemptions above).
    from chat.llm.tool_schemas import PUBLIC_TOOL_CALL_ALLOWLIST
    tool_names: set[str] = set()
    for tool in plugin.tools:
        name = tool.spec.get("name", "")
        if not name.startswith(prefix) and name not in plugin.unprefixed_tools:
            raise ValueError(
                f"Plugin {pid!r} tool {name!r} must be prefixed {prefix!r}"
            )
        if name in tool_names:
            raise ValueError(f"Plugin {pid!r} declares tool {name!r} twice")
        if name in PUBLIC_TOOL_CALL_ALLOWLIST \
                and _PUBLIC_ALLOWLIST_MIGRATED_TOOLS.get(name) != pid:
            raise ValueError(
                f"Plugin {pid!r} tool {name!r} collides with the "
                "public-project tool allowlist"
            )
        if not callable(tool.handler):
            raise ValueError(f"Plugin {pid!r} tool {name!r} handler is not callable")
        if "core" in tool.spec or "skill" in tool.spec:
            raise ValueError(
                f"Plugin {pid!r} tool {name!r} spec must not set 'core' or "
                "'skill'; use PluginTool.skill"
            )
        plugin_tool_skill(plugin, tool)  # raises when unresolvable
        tool_names.add(name)
    stray_tools = set(plugin.unprefixed_tools) - tool_names
    if stray_tools:
        raise ValueError(
            f"Plugin {pid!r} unprefixed_tools names tools it does not "
            f"declare: {sorted(stray_tools)}"
        )

    if plugin.post_load is not None and not callable(plugin.post_load):
        raise ValueError(f"Plugin {pid!r} post_load is not callable")
    if plugin.on_shutdown is not None and not callable(plugin.on_shutdown):
        raise ValueError(f"Plugin {pid!r} on_shutdown is not callable")

    # Script allowlist: subset of the plugin's own tools.
    extra = set(plugin.script_tool_allowlist) - tool_names
    if extra:
        raise ValueError(
            f"Plugin {pid!r} script_tool_allowlist names tools it does not "
            f"declare: {sorted(extra)}"
        )

    # User connection: recognized kind + callable hooks + per-kind fields.
    user_connection = plugin.user_connection
    if user_connection is not None:
        if user_connection.kind not in ("api_key", "oauth", "form"):
            raise ValueError(
                f"Plugin {pid!r} user_connection kind "
                f"{user_connection.kind!r} is unknown"
            )
        if not callable(user_connection.connected):
            raise ValueError(
                f"Plugin {pid!r} user_connection.connected is not callable"
            )
        if user_connection.validate_key is not None \
                and not callable(user_connection.validate_key):
            raise ValueError(
                f"Plugin {pid!r} user_connection.validate_key is not callable"
            )
        if user_connection.needs_reauth is not None \
                and not callable(user_connection.needs_reauth):
            raise ValueError(
                f"Plugin {pid!r} user_connection.needs_reauth is not callable"
            )
        _validate_connection_extras(pid, user_connection)
        if user_connection.kind == "form":
            _validate_form_connection(pid, user_connection)
        elif user_connection.kind == "api_key":
            if user_connection.oauth_router is not None:
                raise ValueError(
                    f"Plugin {pid!r} api_key user_connection must not set "
                    "oauth_router"
                )
            for link in user_connection.key_help_links:
                if not isinstance(link, HelpLink):
                    raise ValueError(
                        f"Plugin {pid!r} user_connection.key_help_links entries "
                        "must be HelpLink instances"
                    )
                if not (isinstance(link.label, str) and link.label.strip()):
                    raise ValueError(
                        f"Plugin {pid!r} user_connection.key_help_links entry "
                        "has an empty label"
                    )
                if not (isinstance(link.url, str) and link.url.startswith("https://")):
                    raise ValueError(
                        f"Plugin {pid!r} user_connection.key_help_links entry "
                        f"{link.label!r} must be an https:// URL"
                    )
        else:  # oauth
            if user_connection.key_help_links:
                raise ValueError(
                    f"Plugin {pid!r} oauth user_connection must not set "
                    "key_help_links (api_key-only field)"
                )
            for field in ("validate_key", "key_placeholder", "key_help"):
                if getattr(user_connection, field) is not None:
                    raise ValueError(
                        f"Plugin {pid!r} oauth user_connection must not set "
                        f"{field} (api_key-only field)"
                    )
            router = user_connection.oauth_router
            routes = getattr(router, "routes", None)
            if router is None or routes is None:
                raise ValueError(
                    f"Plugin {pid!r} oauth user_connection must supply an "
                    "oauth_router (fastapi.APIRouter)"
                )
            # Confine the router to the plugin's /auth/<id> namespace so an
            # oauth plugin can never claim core or other plugins' routes.
            # route.path includes the router's own prefix.
            auth_prefix = plugin_auth_prefix(pid)
            for route in routes:
                route_path = getattr(route, "path", "")
                if route_path != auth_prefix \
                        and not route_path.startswith(auth_prefix + "/"):
                    raise ValueError(
                        f"Plugin {pid!r} oauth_router route {route_path!r} "
                        f"is outside the plugin's {auth_prefix!r} namespace"
                    )
            disconnect_url = user_connection.disconnect_url
            if disconnect_url is not None:
                if user_connection.multi_connection:
                    raise ValueError(
                        f"Plugin {pid!r} multi_connection user_connection "
                        "must not set disconnect_url (connections are "
                        "removed per connection)"
                    )
                has_post_route = any(
                    getattr(route, "path", None) == disconnect_url
                    and "POST" in (getattr(route, "methods", None) or ())
                    for route in routes
                )
                if not (
                    isinstance(disconnect_url, str)
                    and disconnect_url.startswith(auth_prefix + "/")
                    and has_post_route
                ):
                    raise ValueError(
                        f"Plugin {pid!r} user_connection.disconnect_url "
                        f"{disconnect_url!r} must be a POST route of the "
                        f"plugin's oauth_router under {auth_prefix + '/'!r}"
                    )
            if not all(
                isinstance(scope, str) and scope
                for scope in user_connection.scopes
            ):
                raise ValueError(
                    f"Plugin {pid!r} user_connection.scopes must be "
                    "non-empty strings"
                )

        # A multi-connection plugin's tools must all take the optional
        # ``connection`` argument (resolved via
        # config/user_connections.resolve_connection), so a plugin cannot
        # half-convert and leave some tools pinned to the default row.
        if user_connection.multi_connection:
            for tool in plugin.tools:
                name = tool.spec.get("name", "")
                params = tool.spec.get("parameters") or {}
                props = params.get("properties") if isinstance(params, dict) else None
                if not isinstance(props, dict) or "connection" not in props:
                    raise ValueError(
                        f"Plugin {pid!r} is multi_connection but tool "
                        f"{name!r} does not declare a 'connection' parameter"
                    )
                prop = props["connection"]
                if not isinstance(prop, dict) or prop.get("type") != "string":
                    raise ValueError(
                        f"Plugin {pid!r} tool {name!r} 'connection' parameter "
                        "must be of type string"
                    )
                if "connection" in (params.get("required") or ()):
                    raise ValueError(
                        f"Plugin {pid!r} tool {name!r} 'connection' parameter "
                        "must be optional (omitted = the default connection)"
                    )

    # System skills: system:<id> namespace, plus the catalog's own static
    # checks (description length etc.) so a skill that would fail catalog
    # registration is rejected here, at validation time. Only the duplicate-id
    # check remains registration-only (it needs the live catalog state).
    from chat.system_skills import validate_system_skill_definition
    skill_prefix = f"system:{pid}"
    for skill in plugin.system_skills:
        if skill.id != skill_prefix and not skill.id.startswith(skill_prefix + "_"):
            raise ValueError(
                f"Plugin {pid!r} system skill id {skill.id!r} must be "
                f"{skill_prefix!r} or {skill_prefix!r}_..."
            )
        validate_system_skill_definition(skill)

    # Services: key + entry shape (authed_get re-validates on registration).
    for service in plugin.services:
        if not isinstance(service, dict) or not service.get("key") \
                or not isinstance(service.get("entry"), dict):
            raise ValueError(
                f"Plugin {pid!r} services entries must be "
                "{'key': '<hostname[/prefix]>', 'entry': {...}} dicts"
            )
        # authed_get's ``connection`` argument reaches a service's loader
        # only when its entry sets ``accepts_connection``. A multi-connection
        # plugin must opt every entry in (no half-converted services); any
        # other plugin must not (single-connection loaders keep their
        # ``(user)`` signature -- invariant 5). register_service checks the
        # loader's signature.
        multi = bool(
            plugin.user_connection is not None
            and plugin.user_connection.multi_connection
        )
        accepts = bool(service["entry"].get("accepts_connection"))
        if multi and not accepts:
            raise ValueError(
                f"Plugin {pid!r} is multi_connection but authed_get service "
                f"{service['key']!r} does not set 'accepts_connection': True"
            )
        if accepts and not multi:
            raise ValueError(
                f"Plugin {pid!r} authed_get service {service['key']!r} sets "
                "'accepts_connection' but the plugin is not multi_connection"
            )


# Form-field keys must be short identifiers; three are reserved for the
# generic connection layer (the connection's description, its account
# address, and the tool argument).
_FORM_FIELD_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_RESERVED_FORM_FIELD_KEYS = frozenset({"description", "account", "connection"})
_CONNECTION_LIMIT_RANGE = (1, 50)


def _validate_connection_extras(pid: str, spec: UserConnectionSpec) -> None:
    """Checks shared by every connection kind: multi-connection fields."""
    if not isinstance(spec.multi_connection, bool):
        raise ValueError(
            f"Plugin {pid!r} user_connection.multi_connection must be a bool"
        )
    low, high = _CONNECTION_LIMIT_RANGE
    limit = spec.connection_limit
    if isinstance(limit, bool) or not isinstance(limit, int) \
            or not low <= limit <= high:
        raise ValueError(
            f"Plugin {pid!r} user_connection.connection_limit must be an "
            f"int in {low}..{high}, got {limit!r}"
        )
    for hook in (
        "account_from", "row_warning", "field_options", "verify", "revoke",
    ):
        value = getattr(spec, hook)
        if value is not None and not callable(value):
            raise ValueError(
                f"Plugin {pid!r} user_connection.{hook} is not callable"
            )
    if spec.multi_connection and spec.kind in ("api_key", "oauth") \
            and spec.account_from is None:
        raise ValueError(
            f"Plugin {pid!r} multi_connection {spec.kind} user_connection "
            "must supply account_from"
        )
    if spec.disconnect_url is not None and spec.kind != "oauth":
        raise ValueError(
            f"Plugin {pid!r} {spec.kind} user_connection must not set "
            "disconnect_url (oauth-only field)"
        )
    if spec.kind != "form":
        for attr in ("fields", "field_options", "verify"):
            if getattr(spec, attr):
                raise ValueError(
                    f"Plugin {pid!r} {spec.kind} user_connection must not set "
                    f"{attr} (form-only field)"
                )


def _validate_form_connection(pid: str, spec: UserConnectionSpec) -> None:
    """Rules for the schema-driven ``form`` connection kind."""
    if spec.oauth_router is not None or spec.scopes:
        raise ValueError(
            f"Plugin {pid!r} form user_connection must not set oauth_router "
            "or scopes (oauth-only fields)"
        )
    if spec.validate_key is not None or spec.key_placeholder is not None \
            or spec.key_help is not None or spec.key_help_links:
        raise ValueError(
            f"Plugin {pid!r} form user_connection must not set validate_key "
            "or key_* (api_key-only fields)"
        )
    if not spec.multi_connection:
        # The generic connection routes serve only multi-connection
        # plugins, so a single-connection form would have no way to
        # connect.
        raise ValueError(
            f"Plugin {pid!r} form user_connection requires "
            "multi_connection=True"
        )
    if not spec.fields:
        raise ValueError(f"Plugin {pid!r} form user_connection needs fields")
    if spec.verify is None:
        raise ValueError(
            f"Plugin {pid!r} form user_connection needs a verify hook"
        )
    for f in spec.fields:
        if not isinstance(f, CredentialField):
            raise ValueError(
                f"Plugin {pid!r} form user_connection fields must be "
                "CredentialField instances"
            )
        if not isinstance(f.key, str) or not _FORM_FIELD_KEY_RE.fullmatch(f.key):
            raise ValueError(
                f"Plugin {pid!r} form field key {f.key!r} is invalid (must "
                f"match {_FORM_FIELD_KEY_RE.pattern})"
            )
        if f.key in _RESERVED_FORM_FIELD_KEYS:
            raise ValueError(
                f"Plugin {pid!r} form field key {f.key!r} is reserved"
            )
    # Same type / select / reference rules as the admin card, except that
    # select fields may take their choices from field_options(). Which keys
    # that hook covers is only known at runtime, so with the hook present
    # every select field may leave ``options`` empty.
    from config.service_specs import _validate_fields
    runtime_keys = frozenset(
        f.key for f in spec.fields if f.type == "select"
    ) if spec.field_options is not None else frozenset()
    _validate_fields(
        pid, spec.fields, allow_select=True, runtime_option_keys=runtime_keys,
    )


def get_user_connection_spec(service: str) -> UserConnectionSpec | None:
    """The loaded plugin's user-connection spec for ``service``, or None."""
    plugin = get_loaded_plugin(service)
    return plugin.user_connection if plugin is not None else None


def discover_plugins(
    plugins_dir: Path | None = None,
    include_hidden: bool = False,
) -> list[QuestPlugin]:
    """Scan plugin roots for ``*/plugin.py``, import, validate, return manifests.

    With ``plugins_dir=None`` the roots are the in-tree ``plugins/`` dir
    followed by the ``QUEST_PLUGIN_PATH`` extras in listed order (the
    in-tree dir scans first, so its plugins win duplicate-id conflicts);
    an explicit ``plugins_dir`` scans exactly that directory (tests).
    Broken or invalid plugins are logged and skipped. ``include_hidden``
    additionally scans ``_``-prefixed directories (used by tests to load
    the ``plugins/_example`` fixture).
    """
    if plugins_dir is not None:
        roots = [plugins_dir]
    else:
        roots = [PLUGINS_DIR, *_extra_plugin_roots()]
    plugins: list[QuestPlugin] = []
    seen_ids: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            if not include_hidden and child.name.startswith(("_", ".")):
                continue
            plugin_py = child / "plugin.py"
            if not plugin_py.is_file():
                continue
            try:
                module = _import_plugin_module(plugin_py)
                get_plugin = getattr(module, "get_plugin", None)
                if not callable(get_plugin):
                    raise ValueError("plugin.py does not export get_plugin()")
                plugin = get_plugin()
                validate_plugin(plugin, seen_ids)
            except Exception:
                logger.exception(
                    "Skipping broken plugin %s (import/validation failed)",
                    child,
                )
                continue
            seen_ids.add(plugin.id)
            plugins.append(plugin)
    return plugins


def _preflight_registration(plugin: QuestPlugin) -> None:
    """Check a manifest against the LIVE registries before touching them.

    :func:`validate_plugin` covers everything static about a manifest; the
    one class of problem it cannot see is a collision with what is already
    registered (a core entry, or an earlier plugin). Every registration
    function below also refuses duplicates, but checking them all up front
    means the common failure -- a name clash -- is reported in one error
    naming every conflict, with nothing mutated. Raises ValueError.
    """
    from chat.system_skills import CATALOG
    from chat.action_request_types import registry as ar_registry
    from chat.llm.tool_schemas import ACTION_REQUEST_TYPE_ENUM, TOOL_CALL_REGISTRY
    from chat.gemini_api.tool_dispatch import TOOL_CALL_HANDLERS
    from chat.gemini_api.authed_get import _SERVICE_REGISTRY
    from config.service_credentials import KNOWN_SERVICES
    from config.service_specs import get_service_spec

    conflicts: list[str] = []
    if plugin.credential_schema and (
        plugin.id in KNOWN_SERVICES or get_service_spec(plugin.id) is not None
    ):
        conflicts.append(f"credential service {plugin.id!r}")
    for service in plugin.services:
        if service["key"] in _SERVICE_REGISTRY:
            conflicts.append(f"authed_get service {service['key']!r}")
    for skill in plugin.system_skills:
        if skill.id in CATALOG:
            conflicts.append(f"system skill {skill.id!r}")
    for handler in plugin.action_request_handlers:
        type_name = str(handler.type_name)
        if type_name in ar_registry._REGISTRY or type_name in ACTION_REQUEST_TYPE_ENUM:
            conflicts.append(f"action-request type {type_name!r}")
    for tool in plugin.tools:
        name = tool.spec.get("name", "")
        if name in TOOL_CALL_REGISTRY or name in TOOL_CALL_HANDLERS:
            conflicts.append(f"tool {name!r}")
    if conflicts:
        raise ValueError(
            f"Plugin {plugin.id!r} collides with already-registered entries: "
            + ", ".join(conflicts)
        )


# Undo journal per registered plugin id: the exact inverse of every
# registration step that succeeded, in order. Each closure removes ONLY
# what its step added (the add functions refuse duplicates, so a step that
# succeeded owns its entry outright), which is what lets a rollback or an
# unregister never touch a core entry or another plugin's.
_REGISTRATIONS: dict[str, list[Callable[[], None]]] = {}


def _run_undo(journal: list[Callable[[], None]]) -> None:
    """Run undo steps newest-first; a failing step is logged, the rest run."""
    while journal:
        undo = journal.pop()
        try:
            undo()
        except Exception:
            logger.exception("Plugin registry rollback step failed")


def register_plugin(plugin: QuestPlugin) -> None:
    """Fan a validated manifest out into the core registries, atomically.

    Collisions with live registry entries are rejected up front by
    :func:`_preflight_registration`; every step that then succeeds records
    its inverse in an undo journal, and a failure at ANY later step runs
    the journal before re-raising, so a plugin is either fully registered
    or leaves no trace (the loader logs and skips it, and a corrected
    manifest registers cleanly afterwards). The journal is kept per plugin
    id for :func:`unregister_plugin`.
    """
    from chat.system_skills import CATALOG, register_system_skill
    from chat.action_request_types import registry as ar_registry
    from chat.action_request_types.registry import register_handler
    from chat.llm import tool_schemas
    from chat.llm.tool_schemas import register_action_request_type
    from chat.gemini_api import script_tool_call
    from chat.gemini_api.tool_dispatch import (
        register_dynamic_tool,
        unregister_dynamic_tool,
    )
    from chat.gemini_api.authed_get import _SERVICE_REGISTRY, register_service
    from chat.gemini_api.script_tool_call import extend_script_allowlist
    import config.service_credentials as service_credentials
    import config.service_specs as service_specs
    from config.service_specs import register_plugin_credentials

    if plugin.id in _REGISTRATIONS:
        raise ValueError(f"Plugin {plugin.id!r} is already registered")
    _preflight_registration(plugin)

    journal: list[Callable[[], None]] = []
    try:
        # Admin credential surface: plugins that declare a credential_schema
        # get a generic Settings card and a data/service_credentials/<id>.json
        # store file (schema-driven -- see config/service_specs.py).
        if plugin.credential_schema:
            register_plugin_credentials(plugin)

            def _undo_credentials(pid=plugin.id):
                service_specs._PLUGIN_SPECS.pop(pid, None)
                service_credentials.KNOWN_SERVICES = tuple(
                    s for s in service_credentials.KNOWN_SERVICES if s != pid
                )
            journal.append(_undo_credentials)

        for service in plugin.services:
            register_service(service["key"], service["entry"], owner=plugin.id)
            journal.append(
                lambda key=service["key"]: _SERVICE_REGISTRY.pop(key, None)
            )

        for skill in plugin.system_skills:
            register_system_skill(skill)
            journal.append(lambda sid=skill.id: CATALOG.pop(sid, None))

        for handler in plugin.action_request_handlers:
            type_name = str(handler.type_name)
            register_handler(handler)
            journal.append(
                lambda key=type_name: ar_registry._REGISTRY.pop(key, None)
            )
            register_action_request_type(type_name)

            def _undo_action_type(key=type_name):
                if key in tool_schemas.ACTION_REQUEST_TYPE_ENUM:
                    tool_schemas.ACTION_REQUEST_TYPE_ENUM.remove(key)
            journal.append(_undo_action_type)

        for tool in plugin.tools:
            spec = dict(tool.spec)
            if tool.requires_service:
                spec["requires_service"] = tool.requires_service
            if tool.mutating:
                spec["mutating"] = True
            spec["skill"] = plugin_tool_skill(plugin, tool)
            register_dynamic_tool(spec, tool.handler)
            journal.append(
                lambda name=spec["name"]: unregister_dynamic_tool(name)
            )

        if plugin.script_tool_allowlist:
            added = frozenset(plugin.script_tool_allowlist) \
                - script_tool_call.SCRIPT_TOOL_CALL_ALLOWLIST
            extend_script_allowlist(plugin.script_tool_allowlist)

            def _undo_allowlist(names=added):
                script_tool_call.SCRIPT_TOOL_CALL_ALLOWLIST = (
                    script_tool_call.SCRIPT_TOOL_CALL_ALLOWLIST - names
                )
            journal.append(_undo_allowlist)
    except BaseException:
        _run_undo(journal)
        raise

    _REGISTRATIONS[plugin.id] = journal


def unregister_plugin(plugin: QuestPlugin) -> None:
    """Inverse of :func:`register_plugin`, plus ``_LOADED`` removal.

    Replays the plugin's undo journal, so it removes exactly the entries
    that plugin's registration added and nothing else (a manifest naming
    a core entry it never got to register cannot pop that core entry).
    A plugin with no journal (never registered, or already unregistered)
    only has its ``_LOADED`` row dropped.

    The server never unloads plugins at runtime; this exists for test
    suites (tests/plugin_support.py fixtures and the loader tests) that
    register a plugin into the live registries and must restore them
    afterwards.
    """
    _run_undo(_REGISTRATIONS.pop(plugin.id, []))
    _LOADED[:] = [p for p in _LOADED if p.id != plugin.id]


def mount_plugin_oauth_routers(app) -> None:
    """Mount loaded plugins' oauth-kind connection routers onto the app.

    Called once from quest.py after :func:`load_plugins` (and before the
    SPA catch-all route is added). Validation has already confined every
    route to the plugin's ``/auth/<id>`` namespace, so a mount can never
    shadow core routes. A router that fails to mount is logged and
    skipped, matching the loader's broken-plugin posture (the plugin's
    other surfaces stay registered; its Connect flow 404s).

    Every mounted route gets the ``forbid_impersonation`` dependency: a
    plugin's ``/auth/<id>`` namespace stores and removes the user's
    connection credentials, which an admin impersonation session may not do.
    Applied here so no plugin has to remember it.
    """
    from fastapi import Depends

    from auth.session import forbid_impersonation

    for plugin in get_loaded_plugins():
        spec = plugin.user_connection
        if spec is None or spec.kind != "oauth" or spec.oauth_router is None:
            continue
        try:
            app.include_router(
                spec.oauth_router,
                dependencies=[Depends(forbid_impersonation)],
            )
        except Exception:
            logger.exception(
                "Failed to mount plugin %r oauth router; its Connect flow "
                "will 404", plugin.id,
            )


async def shutdown_plugins() -> None:
    """Run every loaded plugin's ``on_shutdown`` hook. Never raises.

    Called once from the quest.py lifespan's shutdown phase. Hooks run in
    reverse load order; a sync hook is called directly and a coroutine
    function's awaitable is awaited. A failing hook is logged and the
    remaining hooks still run -- teardown must never abort the shutdown.
    """
    import inspect

    for plugin in reversed(_LOADED):
        hook = plugin.on_shutdown
        if hook is None:
            continue
        try:
            result = hook()
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("Plugin %r on_shutdown hook failed", plugin.id)


def load_plugins(plugins_dir: Path | None = None) -> tuple[QuestPlugin, ...]:
    """Discover and register all plugins. Never raises.

    Called once from quest.py after the core registries are populated.
    Returns the successfully registered plugins.
    """
    for plugin in discover_plugins(plugins_dir=plugins_dir):
        try:
            register_plugin(plugin)
        except Exception:
            logger.exception(
                "Skipping plugin %r (registration failed)", plugin.id,
            )
            continue
        _LOADED.append(plugin)
        if plugin.post_load is not None:
            # Plugin-owned one-time startup work (e.g. legacy credential
            # migrations). A failing hook is logged but the plugin stays
            # loaded -- its registered surfaces are already live.
            try:
                plugin.post_load()
            except Exception:
                logger.exception(
                    "Plugin %r post_load hook failed", plugin.id,
                )
        logger.info(
            "Loaded plugin %r (%s): %d skill(s), %d action type(s), "
            "%d tool(s), %d service(s)",
            plugin.id, plugin.label,
            len(plugin.system_skills), len(plugin.action_request_handlers),
            len(plugin.tools), len(plugin.services),
        )
    return get_loaded_plugins()
