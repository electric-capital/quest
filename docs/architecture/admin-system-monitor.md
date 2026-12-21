# Admin System Reports

Admin-only operator dashboard at `/admin/system-reports` (titled "System Reports"; the pre-rename `/admin/system-monitor` URL redirects, and the API prefix keeps the historical `system-monitor` name). A left-hand nav switches between the report sections below.

## Overview

System Reports gives admins a global view of activity and spend across all users. Unlike [Admin Impersonation](admin-impersonation.md), nothing here switches identity -- it is read-only observation. The page is a thin frame: a header, a section nav (`SECTIONS` in `AdminSystemReportsPage.tsx` -- adding a report is one entry plus its component; a left-hand sidebar on desktop and a sticky horizontal pill strip at `<= 768px`), and the selected section. Each section owns its own data fetching, error state, and styling; every report table scrolls horizontally inside `.report-table-scroll` with a sticky lead column at narrow viewports (`<= 1024px`) so fixed-layout columns remain readable on phones and tablets. Section choice is local component state, not a URL segment.

Admin gating is enforced on the backend by `admin_router` (`chat/routes/__init__.py`), which attaches `forbid_impersonation` (`auth/session.py`) and `require_admin` (`chat/auth.py`) to every admin route (returning 403 for impersonation sessions and non-admins). The frontend menu-item hide and page-level guard are UX niceties, not security boundaries.

## Key Files

**Backend:**
- `chat/routes/admin.py` -- System Reports handlers (`admin_latest_active_*`, `admin_usage_report`, `admin_most_expensive_conversations`, `admin_user_report`, `admin_model_report`, `admin_provider_report`, `admin_docs_report`, `admin_tables_report`, `admin_memories_report`, `admin_skills_report`, `admin_tool_calls_report`), `_admin_conversation_view`, `_provider_report_view` and `_resolve_range_window`
- `chat/usage_report.py` -- `build_usage_report()`, pure fold of per-day usage buckets into rolling windows, lifetime total and daily / weekly / monthly series
- `chat/feature_usage_report.py` -- `build_docs_report()`, `build_tables_report()` and `build_memories_report()`, pure per-user folds behind Docs, Tables and Memories
- `db/conversation_store.py` -- `list_latest_active_conversations()`, `get_conversations_with_users()`, `list_conversation_activity_rows()`, `list_group_conversation_rows()` and `group_conversation_ids_query()`
- `db/project_store.py` / `db/autoproject_store.py` -- `list_latest_active_projects()` / `list_latest_active_autoprojects()`
- `db/llm_call_store.py` -- `_collect_usage_buckets()` grouped aggregation over the `llm_calls_*` raw tables behind `get_usage_by_model_for_conversations()`, `get_usage_by_conversation_group()`, `get_most_expensive_conversations()`, `get_usage_by_user()`, `get_usage_by_model()`, `get_usage_by_provider()` (with `classify_call_provider()`), `get_daily_usage_buckets()`, and `get_latest_context_tokens_for_conversations()`
- `db/user_store.py` -- `list_user_signup_dates()` for Total Usage new-user counts
- `db/llm_pricing.py` -- date-ranged USD list-price tables and `estimate_cost_usd()` (used only for calls without a provider-reported amount)
- `db/doc_store.py` / `db/table_store.py` -- `list_all_doc_rows()` / `list_all_table_rows()`, metadata-only projections behind Docs and Tables
- `db/memory_store.py`, `db/memory_suggestion_store.py`, `db/dream_run_store.py`, `db/project_memory_store.py`, `db/project_memory_suggestion_store.py`, `db/doc_memory_store.py`, `db/doc_note_suggestion_store.py` -- text-free projections behind Memories
- `analytics/reports.py` -- `query_skill_usage()`, `query_tool_calls()`, `query_daily_user_messages()`, `query_user_message_counts_by_user()`, `query_user_message_counts_by_conversation()`, and `build_skills_report()` / `build_tool_calls_report()`; `db/skill_store.py` -- `list_skill_labels()`
- `chat/storage.py` -- `count_user_message_active_days()`, `user_message_active_days()`, and `count_transcript_user_messages()` (no-analytics fallback)

**Frontend:**
- `frontend/src/pages/AdminSystemReportsPage.tsx` / `.css` -- shell page (admin guard, header, left nav, section container, `AdminOpsMenu`)
- `frontend/src/components/LatestActiveConversationsTable.tsx` / `.css`, `LatestProjectsTable.tsx`, `LatestAutoProjectsTable.tsx`, `PolledReport.tsx` -- polling sections and shared `usePolledReport` / `PolledReportFrame`
- `frontend/src/components/TotalUsageReport.tsx` / `.css`, `UsageBarChart.tsx`, `frontend/src/utils/usageReport.ts` -- Total Usage matrix and dependency-free SVG charts
- `frontend/src/components/TopConversationsTable.tsx` / `.css`, `UsersReportTable.tsx` / `.css`, `ModelsReportTable.tsx` / `.css`, `ProvidersReportTable.tsx` / `.css` -- ranged spend/activity sections
- `frontend/src/components/FeatureUsageReport.tsx` / `.css`, `DocsReportTable.tsx`, `TablesReportTable.tsx`, `MemoriesReportTable.tsx`, `SkillsReportTable.tsx`, `ToolCallsReportTable.tsx` -- shared `FeatureUsageReportFrame` / `useRangedAdminReport` and feature-adoption sections
- `frontend/src/components/ReportDateRange.tsx` / `.css` -- shared date-range picker; `ConversationUsageCell.tsx` / `.css` -- shared per-model token-usage cell
- `frontend/src/components/AdminOpsMenu.tsx`, `frontend/src/App.tsx`, `quest.py` (`serve_spa_admin`) -- menu entry, route and SPA catch-all
- `frontend/src/api/client.ts`, `frontend/src/api/config.ts`, `frontend/src/api/types.ts`, `frontend/src/utils/formatters.ts` -- report fetchers, endpoint builders, response types and formatters

See [Admin System Reports API](../api/admin-system-monitor-api.md) for the endpoint contracts.

## Shared Row Columns

The two conversation-level sections render the same conversation row shape (assembled by `_admin_conversation_view` in `chat/routes/admin.py`):

- **Token usage** -- per-model provider-native breakdown plus a bold coarse total ("N tokens · M calls · ~$X"); see below.
- **Context** -- `latest_context_tokens`: input-side token count of the latest TOP_LEVEL call in any provider table (what the next turn re-reads), batched by `get_latest_context_tokens_for_conversations()`.
- **Messages** -- `user_message_count`: lifetime human-sent messages, batched from `user_messages` ([Analytics Store](analytics.md#user_messages)) so deleted rows keep their count, with `ChatStorage.count_transcript_user_messages()` fallback.
- **Active days** -- `active_days`: lifetime distinct UTC user-message days from `ChatStorage.count_user_message_active_days()`.

**Per-model token usage and cost.** Token consumption is broken down per model used by the conversation (including sub-agent models) in the shared `ConversationUsageCell` component. The route handlers attach `usage_by_model` (provider-discriminated per-model line items with native-field `metrics`, `estimated_cost_usd` and `cost_source`, heaviest-first) and `usage_total` (a coarse `{call_count, total_tokens, estimated_cost_usd, cost_source}` magnitude).

Costs come from two sources, and every figure says which (`cost_source`): OpenRouter calls carry the USD amount OpenRouter reported charging for the request (`llm_calls_openrouter.cost`, plus `upstream_inference_cost` on bring-your-own-key rows, captured because the provider opts in with `usage: {"include": true}`), which is used as-is -- so OpenRouter's time-of-day pricing, BYOK fees and catalog drift since the model's pricing snapshot are all reflected; every other call (Vertex-served Gemini and Claude report token counts only, Fireworks / NEAR AI / self-hosted instances report no per-request cost, and OpenRouter rows recorded before capture existed have NULL cost) is a list-price estimate computed server-side from `db/llm_pricing.py`. The grouped query groups on a per-call "has reported cost" flag next to the long-context flag (context > 200K tokens, so tier-priced models like Gemini Pro's >200K rates are costed against each call's own context size) and a pricing-period column (the latest rate change of any model at or before the call's `created_at`, from `pricing_period_starts()` -- dated table entries plus retired instance pricing snapshots -- so a price change never reprices earlier calls); reported buckets sum the reported amounts, estimated buckets are priced at their period's rates, and the buckets merge back into one displayed entry per model whose `cost_source` is `"reported"`, `"estimated"` or `"mixed"`. A model with neither reported amounts nor a pricing entry shows no per-model dollar figure and nulls out the conversation total (a partial sum would read as the full cost).

The cell renders each line item in a provider-specific format (`formatModelUsageRow`): Gemini rows as `prompt P (cached C) · out O (+T thoughts)`, Anthropic rows as `in I · cache-r R · cache-w W · out O`, each suffixed with `· $X` when priced (green `tokens-cost` span; `<$0.01` below a cent; the `~` prefix marks a figure that includes an estimate -- `formatCost` in `ConversationUsageCell.tsx` drops it only for `"reported"`); the row tooltip (`formatModelUsageTooltip`) shows the full native field names and values plus the call count and a 4-decimal cost line naming its source (`describeCostSource`), including the Anthropic 5m/1h cache-write TTL split (tooltip-only). See [Database -- llm_call_store](database.md#data-access-layer) for the query.

**Title resolution.** The route handlers call `ChatStorage._resolve_list_title` with the row dict, so titles use the same precedence (`custom_name`, then `auto_title`, then a generated default) as the sidebar.

## Latest Conversations Section

Renders the global top-N most-recently-active conversations across all users. Each row shows the resolved title, owner (display name + email), the shared columns above, the conversation's last-used model, and a relative-time last-active label.

**Routine badge and filter.** Conversations created by a routine (`Conversation.routine_id` set -- covers both scheduled runs and one-click manual runs; the two are not distinguishable at the conversation level) get a ⏰ prefix on the title cell. An "Include Routines" checkbox in the section header (on by default) controls whether routine conversations appear: turning it off re-fetches with `include_routines=false` so the server filters them out in SQL and the list stays full-length, while a client-side filter pass on the rows already in hand makes the toggle take effect instantly before the re-fetch lands.

**Activity definition.** "Active" is keyed off `Conversation.last_message_at`, the canonical most-recent-activity column already maintained by the conversation store. The store layer bumps this column on user input, model output, and tool-call completion -- exactly the signals an operator dashboard cares about. The query orders by this column descending; see `list_latest_active_conversations()` in `db/conversation_store.py`.

**Polling cadence.** The section polls every 60 seconds (`usePolledReport` in `PolledReport.tsx`, shared with the Projects and AutoProjects sections) with three guards: interval polls are skipped while `document.hidden` and a `visibilitychange` listener fetches as soon as the tab is visible again; a ref dedupes overlapping requests; unmount cancels pending state updates.

**Freshness indicator and manual refresh.** The header shows a seconds-granularity elapsed label ("Updated 5s ago") on a 1s ticker, anchored only on a *successful* fetch, so during failed polls it keeps growing while the error strip shows what went wrong. The refresh button re-fetches at once, bypassing the hidden-tab guard, and is disabled with a spinning icon while a fetch is in flight.

## Projects and AutoProjects Sections

The 20 most recently active [projects](projects.md) and [AutoProjects](autoprojects.md) across all users. Both poll like Latest Conversations and show the owner and the shared **Token usage** cell, fed one merged entry per model across the row's conversations over their whole lifetime (`get_usage_by_conversation_group()`). A count column replaces Context and Model, which have no project-level meaning.

**Projects** (`AdminActiveProject`): activity is the newest `last_message_at` among the project's conversations, so a project without a conversation is not listed. **Conversations** counts them, routine-created ones in a sub-line; routine runs count toward usage. **Messages** sums `user_message_count` across the project's surviving conversations (human follow-ups in routines included; automated routine kickoffs excluded). **Active days** is the union of distinct UTC user-message days across the *non-routine* conversations (one chat-history read each, in a worker thread), so scheduled runs do not read as a person being active. Public and archived projects carry a badge.

**AutoProjects** (`AdminActiveAutoProject`): ordered by `last_activity_at`, so one without a run still appears, whatever the state of the feature gate. **Updates** counts its runs, failed ones in a sub-line. **Active days** is the distinct UTC days on which a run started: every run begins with the user's one message, so it is the same measure read from `autoproject_runs` instead of the chat histories.

Calls of a deleted conversation or run drop out of the row (the link was on the deleted row) but stay in Total Usage, Users and Models.

## Total Usage Section

The instance-wide overview: how much Quest is being used, by how many people, at what cost, and whether that is going up or down. One parameter-less fetch of `GET /admin/system-monitor/usage-report` (on mount and via the refresh button; no date picker -- the periods are fixed) renders two things.

**Comparison matrix.** One row per rolling window (`WINDOW_DAYS` in `chat/usage_report.py`, plus "All time") and one column per metric: **Conversations** (with routine runs in a detail line), **Messages** (human-sent messages from `user_messages`; `n/a` when the store is closed), **Active users** (distinct users with a non-routine call), **New users**, **Calls**, **Tokens** and **Cost**. Each window cell shows its change vs the preceding period of the same length, coloured by `good` on `METRIC_COLUMNS` in `TotalUsageReport.tsx`. The lifetime row has no deltas.

Costs follow the dashboard-wide provenance rules (`~` marks a figure that includes list-price estimates, dropped only for fully provider-reported spend) with one deliberate departure from the null-on-unpriced convention: a window containing calls on a model without a pricing entry shows its priceable portion as a lower bound (`≥ ~$6.03`, toned down, tooltip explains) instead of `n/a`, because a single unpriced model would otherwise blank the lifetime figure for good; the delta of such a cell stays `n/a`.

**Trend charts.** Six bar charts -- Messages, Conversations, Active users, Calls, Cost, Tokens -- over one of three gap-free series picked by a granularity dropdown: daily for the last 90 days, weekly (Monday-start ISO weeks) for the last 52 weeks, or monthly for the last 24 months, each ending with the in-progress period that contains today. `UsageBarChart` is a dependency-free SVG sized to its container via `ResizeObserver` (so axis text never distorts on narrow screens): one bar per period on a "nice" axis ceiling (even ceilings for whole-number metrics so the mid gridline is an integer -- `niceCeil` / `niceCeilEven` in `utils/usageReport.ts`), width-adaptive x-axis ticks, and a hover/tap readout in the chart header (the hovered or tapped period and its figure, defaulting to the latest period) rather than a positioned tooltip; each bar also carries a native `<title>`. The in-progress last bar is drawn lighter and labelled "in progress"; on the Cost chart, a period that also contains unpriced calls plots its priceable portion as a hatched bar labelled "excludes unpriced calls" (the series points carry both the null-on-unpriced `cost_usd` and the never-null `known_cost_usd`).

Distinct counts are computed per period from per-day (conversation, model) buckets (`get_daily_usage_buckets()` folded by `build_usage_report()` in `chat/usage_report.py`), so a week's conversations or users are not the sum of its days. See [Admin System Reports API](../api/admin-system-monitor-api.md) for the exact response contract.

## Top Conversations Section

Renders the top-30 most-expensive conversations for a selected date range, ranked most-expensive-first with a rank column and a prominent green "Est. cost" column. It adds a **Compactions** column: how often the history was compacted (`compaction_count()` in `chat/compaction.py`; 0 once deleted).

**Date range selector.** The shared `ReportDateRange` component (also used by the Users and Models sections): a preset dropdown (Today, Last 7 / 30 / 90 days, Last 12 months, All time -- see `RANGE_PRESETS` in `ReportDateRange.tsx`) plus a "Custom range" option that swaps in two date inputs (either side may be left empty for an open-ended bound). Presets resolve to UTC dates ("Last N days" includes today, so the window starts N-1 days back; "Today" is the current UTC date alone) because the `llm_calls_*` rows are stamped in UTC; the backend interprets the inclusive `start`/`end` dates as UTC midnights.

**Ranking.** Server-side in `get_most_expensive_conversations()`: the same tier-bucketed grouped queries as the batch aggregation, filtered to the `created_at` window instead of a conversation-id list, ranked by each conversation's *known* cost (the sum of per-model figures that could be priced -- reported or estimated) so a conversation mixing priced and unpriced models still ranks by what can be priced -- while the displayed total keeps the null-when-partial convention (the FE shows "n/a" with a tooltip pointing at the per-model tooltips).

Ties break on total tokens. Only calls inside the window count toward the ranking and the displayed sums; the Context, Active days and Compactions columns are whole-conversation values.

**Deleted conversations.** The `llm_calls_*` tables are append-only and outlive conversation deletion, so a deleted conversation can still rank. It renders with a "(deleted conversation)" title, no last-active timestamp, and its owner resolved from the call rows' `user_id` (one `users` lookup per distinct missing owner).

**Fetching.** No polling -- this is an on-demand report. The section fetches on mount, on every range change, and via a manual refresh button; a monotonic fetch counter discards stale responses so a slow wide-range query can never overwrite a newer selection.

## Users Section

Renders one row per user for the selected date range (same `ReportDateRange` picker and fetch-on-demand pattern as Top Conversations, incl. the stale-response guard), sorted by known in-range cost. Columns per row (`AdminUserReportRow`):

- **Active days** -- distinct UTC days with at least one user message across the user's *non-routine* conversations, clipped to the range: the server unions per-conversation day sets (`ChatStorage.user_message_active_days()`) so one day spent in several chats counts once. Unlike the conversation tables' lifetime `active_days`, this one IS range-clipped.
- **Convos** -- distinct non-routine conversations with at least one recorded call in the range, with non-zero project and AutoProject subsets in sub-lines underneath (the routine count and standalone share ride in the cell tooltip).
- **Messages** -- messages the user actually sent in the range (from the `user_messages` ledger, falling back to `chat_history.json` when the store is closed), with non-zero project (including human follow-ups in routine conversations) and AutoProject subsets in sub-lines underneath (standalone and Slack channel splits ride in the cell tooltip). Outlives conversation deletion when served from the ledger.
- **Cost / Routine cost** -- the in-range spend split on the conversation rows' `routine_id`, with non-zero or unpriced project and AutoProject subsets rendered as sub-lines inside the non-routine **Cost** cell (routine runs stay exclusively in **Routine cost**); each split independently follows the null-when-any-model-unpriced convention, so an unpriced model in one split never hides another, and carries its own `cost_source` (`cost_excluding_routines_source` / `cost_projects_source` / `cost_autoprojects_source` / `cost_routines_source`) so each figure drops the `~` only when its whole split is provider-reported. A zero main split renders as an em dash, an unpriced split as "n/a" with a tooltip.
- **By routine** -- the routine split itemized per routine so the most expensive routines stand out: one row per routine with at least one call in the range (`routine_costs`), showing the routine name, its project name (routine names are only unique per project) and the routine's cost with its own `cost_source`, ranked by the priceable portion (an unpriced routine shows "n/a" but still sorts by what CAN be priced); the row tooltip carries the run count and the 4-decimal figure.

  The `RoutineCostsCell` collapses past the top five rows behind a "+N more" toggle (`ROUTINE_ROWS_COLLAPSED` in `UsersReportTable.tsx`). Names come from one batched `get_routine_labels()` lookup in `db/routine_store.py`; a routine deleted mid-request shows as "(deleted routine)" (routine deletes null the conversations' `routine_id`, so steadily-deleted routines simply fold into the non-routine split).
- **Token usage** -- the shared `ConversationUsageCell`, fed per-user aggregates: one merged entry per model across ALL the user's conversations in range, routines included (`get_usage_by_user()` in `db/llm_call_store.py` folds the same tier-bucketed (conversation, model) buckets by the call rows' `user_id`, so the tier pricing stays exact).

The roster comes from `list_all_users()` -- zero-activity users keep their row so the report doubles as a "who is not using Quest" view. Calls whose conversation row was deleted count as non-routine (routine provenance dies with the row) and contribute no active days (the chat history file is gone); calls whose *user* was deleted keep their spend on a placeholder "(unknown user)" row. See [Admin System Reports API](../api/admin-system-monitor-api.md) for the exact row contract.

## Models Section

Renders one row per model id with at least one recorded call in the selected date range (same `ReportDateRange` picker and fetch-on-demand pattern as Top Conversations and Users, incl. the stale-response guard), sorted by known in-range cost, so an admin can see which models carry the spend and who drives it. Columns per row (`AdminModelReportRow`):

- **Model** -- the catalog display name (`getModelDisplayName()`, falling back to the raw id) over the raw model id; the row tooltip adds the provider.
- **Cost** -- the model's total in-range spend across every user, conversation and call type (`usage_total.estimated_cost_usd`); `null`/"n/a" only when the model has no pricing entry and reported no amounts, with the usual `cost_source` provenance so the `~` drops only for fully provider-reported figures.
- **Users** -- distinct users (per the call rows' `user_id`, so deleted users and deleted conversations still count) with at least one call to the model in range; the tooltip adds the distinct conversation count.
- **Top users** -- the model's ten most expensive users (`top_users`), ranked by the priceable portion of their spend on this model (ties: call count), each showing name (or email) and cost with its own `cost_source`; the tooltip carries email, call count and the 4-decimal figure. `TopUsersCell` collapses past the top five behind a "+N more" toggle (`TOP_USER_ROWS_COLLAPSED` in `ModelsReportTable.tsx`). Identity comes from one `list_all_users()` roster lookup; a deleted user shows as "(unknown user)".
- **Routine cost** -- the share of the model's spend accrued in routine-created conversations, split on the surviving conversation rows' `routine_id` exactly like the Users report (calls of deleted conversations count as non-routine). Zero renders as an em dash.
- **Subagent cost** -- the share accrued by sub-agent calls, from the call rows' own `call_type` (`ApiCallType.SUB_AGENT`, i.e. `agent_task` / nested sub-agents), attributed to the model the sub-agent actually ran on: an Opus sub-agent spawned from a Gemini conversation lands on the Opus row. Cross-user subagent conversations (`origin="user_subagent"`) are ordinary top-level calls here. The two shares are independent (a sub-agent inside a routine run counts in both), so they need not sum to the total.
- **Token usage** -- the shared `ConversationUsageCell` fed a single-entry `usage_by_model` list (this model, merged across conversations and call types) so the provider-native token fields and exact-numbers tooltip render like everywhere else.

Aggregation is `get_usage_by_model()` in `db/llm_call_store.py`: `_collect_usage_buckets(by_call_type=True)` widens the tier-bucketed grouped query with the rows' `call_type`, and the fold merges the (conversation, model, call_type) buckets per model while tracking distinct users/conversations, the two cost shares and per-user spend for the top-N list. See [Admin System Reports API](../api/admin-system-monitor-api.md) for the exact row contract.

## Inference Providers Section

Renders one row per inference provider with at least one recorded call in the selected date range (Vertex AI combining Gemini and Claude on Vertex, each configured or deleted [provider instance](inference-providers.md) with bare legacy OpenRouter ids folded into `openrouter`, and legacy `genapi` rows when present), sorted by known in-range cost descending. Built on `FeatureUsageReportFrame` (`ProvidersReportTable.tsx`).

Aggregation is `get_usage_by_provider()` in `db/llm_call_store.py` (`_collect_usage_buckets(by_call_type=True, by_backend=True, include_duration=True)` classified by `classify_call_provider()`) projected against the live provider configuration by `_provider_report_view()` in `chat/routes/admin.py`. Each row shows the provider identity and status (`configured`, `unconfigured`, `deleted`, `legacy`), total spend with its share of known spend (showing a `≥` lower bound via `known_cost_usd` when a provider mixes priced and unpriced models, like Total Usage), distinct users and conversations (with routine runs), average call latency across positive-duration calls (excluding 0ms backfilled rows), routine and sub-agent cost shares, and the per-model `ConversationUsageCell` breakdown. See [Admin System Reports API](../api/admin-system-monitor-api.md) for the endpoint contract.

## Docs, Tables and Memories Sections

Three feature-adoption reports answering "who uses this, and how much": one row per user who has anything of the feature, for a selected date range (the same `ReportDateRange` picker and fetch-on-demand pattern as Users, incl. the stale-response guard). The three sections share one frame, fetch hook and cell helpers (`FeatureUsageReport.tsx`), so they read as one report in three shapes. Each table mixes **lifetime** columns (what the user owns now) with **range-clipped** columns (green: what happened inside the selected range), and the header summary gives the instance totals and the number of users with rows out of the whole roster (`total_users`). Only metadata rows are read: no doc body or title, table row, schema or memory text ever reaches the dashboard. Row contracts are in [Admin System Reports API](../api/admin-system-monitor-api.md); the folds are the pure builders in `chat/feature_usage_report.py`, run in a worker thread like the other report handlers.

**Docs** (`AdminDocsReportRow`): **Docs** owned now with the user / project split in the sub-line, **Public** (docs of public projects and AutoProjects), **Shared** (docs with at least one share grant, the "everyone" row included), **By model** (docs whose latest body write came from a model: `last_write_source` of the `conversation:` or `action_request:` forms, as opposed to `ui`), **Size** (sum of the cached `content_size`), **Images** (sum of `asset_count`), then the range columns **Created** and **Updated** and the lifetime **Last activity** (newest `updated_at`). Sorted by docs updated in range, then docs owned, then email.

**Tables** (`AdminTablesReportRow`): the same layout with **Rows** (sum of the cached `row_count`) and **Columns** (sum of the schema lengths) in place of size and images; a History restore (`revert:` source) counts as a human write. No `table.db` is opened.

**Memories** (`AdminMemoriesReportRow`): **Memories** (active personal memories, archived ones in the sub-line), **Chars** (characters stored in the active ones), **Created** in range, the **Suggestions** funnel (suggestions the model raised in the user's conversations in range, split by their *current* status into accepted / dismissed / pending, with the acceptance rate in the tooltip), **Dreams** ([dreams](dreaming.md) started in range, with the failed ones, the summed list-price cost of their model calls and the user's newest dream of any date in the sub-line; the lifetime count is in the tooltip), the **Dream proposals** funnel (the changes those reviews proposed in range, the same status split; a dream suggestion never counts in the conversation funnel, so the two funnels compare how people respond to each source), **Project memories** (active memories across the projects the user owns, with the number of those projects and the archived and created-in-range counts in the sub-line), the **Project suggestions** funnel (raised in the user's conversations, so attributed to the suggester, not the project owner) and **Last activity** (newest memory or suggestion timestamp of any kind; a dream run itself is not user activity, only the suggestions it raised). The header summary adds the dreams run in range with their cost (a `≥` lower bound when a run used an unpriced model, as in Total Usage) and the dream suggestions' acceptance rate. The row also carries the [doc notes](doc-notes.md) figures, doc memories per doc owner and [doc note suggestions](doc-notes-review.md#counts-inbox-and-report) per reviewer, which have no column but count in the sort: in-range activity (memories created plus suggestions raised, of every kind, dreams included), then memories held, then email.

A dream's cost is the `estimated_cost_usd` of its `dream_runs` row (dreams are not in the `llm_calls_*` tables; see [Dreaming](dreaming.md#the-dream)), so it is always an estimate and never appears in the Total Usage, Top Conversations, Users or Models figures. A run that failed before calling the model costs nothing; one that called an unpriced model nulls the user's in-range sum ("cost n/a") rather than under-reporting it.

**"Updated in range" counts items, not writes.** `updated_at` is one timestamp per doc or table, bumped by any change (body, rename, share), so a doc written ten times in the range counts once, and a doc renamed in the range counts as updated. True write counts would need the per-doc revision snapshots (pruned by age and count) or every table's change log; see [Design Decisions](#design-decisions).

## Skills Section

"Which skills are actually used, by whom, through which path", answered from the `skill_loads` ledger of the [Analytics Store](analytics.md#skill_loads) rather than by scanning transcripts: one row per skill with at least one load in the selected range, on the shared feature-usage frame. The ledger query (`query_skill_usage()`) groups per skill, conversation and user; the fold (`build_skills_report()`, both in `analytics/reports.py`) joins what `quest.db` knows -- the skill's name, kind and creator from `list_skill_labels()` (any owner; an id with no row and no system-catalog entry is reported as **deleted**, keeping its history) and which conversations a routine created -- and sorts by conversations, then loads, then name.

Columns (`AdminSkillsReportRow`): **Skill** (kind badge, name, creator), **Conversations** (distinct conversations with a load in range), **Routine convos** (of those, routine-created: by the `conversations` row, or by the `routine_id` the ledger row carried, so a deleted routine conversation keeps its attribution), **Users** (distinct), **Loads** (every load event in range, split in the sub-line into auto-loads, composer loads, model calls and rows the `skill_reads.json` backfill imported) and **Last used**. Loads are events, not conversations: an auto-loaded skill counts once per turn, so the load figure is a weight of how often the body was in context, while the conversation figure is the adoption count. The header summary carries the backfill status; until the import has run, history before the ledger existed is simply absent.

## Tool Calls Section

"Which tools does the model call, how often, by whom", answered from the `tool_calls` ledger of the [Analytics Store](analytics.md#tool_calls): one row per `(tool, service)` bucket called in the selected range (a `tool_call` meta-tool call counts under the tool it routed to, and `authed_get` / `authed_post` calls break out by the plugin or module that registered the matching endpoint pattern), on the shared frame. `query_tool_calls()` groups per tool, service, conversation and user; `build_tool_calls_report()` attributes routine calls like the Skills fold and sorts by calls, then conversations, then name.

Columns (`AdminToolCallsReportRow`): **Tool** (name, service badge on `authed_get` / `authed_post` rows, and share of all calls), **Calls** (every call in range, whoever issued it; the sub-line splits out sub-agent, sandbox-script, `tool_call`-routed and backfill-imported calls), **Routine calls**, **Conversations** and **Users** (distinct; a script call without a launching conversation counts for its user only), **Last call**. Arguments and outputs are never recorded. The header summary carries the backfill status.

## Last-Model Caveat

`last_model` is sourced from `Conversation.model`, which is set on first turn and overwritten only by the explicit `PATCH /conversations/{id}/model` change. Per-message model is not persisted anywhere. In practice this equals the last used model unless a user just switched models without sending again -- in that case `last_model` reflects the *next* model they intend to use, not the model that produced the most recent output. Documented at the `last_model` field in `db/conversation_store.py:list_latest_active_conversations()`.

## Design Decisions

**Why a shell page with a section nav?**
The page is explicitly designed to grow. Each section owns its own data fetching so new reports can be added by appending to `SECTIONS` in `AdminSystemReportsPage.tsx` without touching unrelated code.

**Why does the API prefix still say `system-monitor`?**
The UI was renamed to "System Reports"; the REST prefix (`/app/api/admin/system-monitor/...`) kept its original name to avoid churning working endpoints. Only the browser-facing route moved (`/admin/system-reports`, with a redirect from the old path).

**Why poll the latest-conversations endpoint instead of pushing via the persistent WebSocket?**
The realtime infrastructure is per-user-scoped; broadcasting global activity to admins would require a new fan-out channel. For an internal dashboard with a small admin audience, 60s polling plus an on-demand manual refresh is cheap and avoids new protocol surface.

**Why do the Skills and Tool Calls sections read ledgers instead of the transcripts?**
A transcript scan re-reads every `chat_history.json` overlapping the range on each refresh, cannot see auto-loads at all (they leave no message), misses sandbox-script calls (never persisted) and gets slower with every conversation. A ledger row is written once at the moment of the event, knows its source, and aggregates in one grouped query -- see [Analytics Store](analytics.md) for why the ledgers are not in `quest.db`.

**Why rank by known cost instead of skipping unpriced conversations?**
Hiding spend because one model lacks a pricing entry would make the report silently lossy; ranking by the priceable portion keeps every conversation visible while the null total flags the estimate as incomplete.

**Why prefer the provider-reported amount over the pricing table?**
OpenRouter's catalog prices drift after the model's pricing snapshot is taken, several models carry weekday peak-hour multipliers the snapshot does not model, and cache-hit discounts on cheap models (DeepSeek's ~3% cache-read rate) make estimates sensitive to fields the estimate can only approximate. The amount OpenRouter charged is the ground truth, so a call that has it is never re-estimated; the `cost_source` flag keeps the two kinds of figure distinguishable instead of silently mixing them. Vertex-served Gemini and Claude return token counts only (billing lives in Cloud Billing), so those stay estimates.

**Why does the user report scan chat_history.json files for active days?**
User-message days are not derivable from the `llm_calls_*` tables (a call's `created_at` is a model-turn signal, not a user-message signal, and resumed turns blur it further). The report is fetch-on-demand and admin-only, and the scan prunes by each conversation row's `created_at`/`last_message_at` bounds before touching a file, so narrow ranges read few files.

**Why do the report handlers build their rows in `asyncio.to_thread`?**
Every chat_history.json read (active days on all three conversation/user reports, the legacy title fallback in `_resolve_list_title`) is a synchronous parse of a file that can run to many megabytes for a long tool-call conversation, and the user report reads one per non-routine conversation in range. Done on the event loop, that would freeze the persistent WebSocket for the duration: no heartbeats, no streaming events for every live run on the instance, and a stall past the socket's 60s deadlines closes the connection and drops the run's transient lifecycle envelopes (see [Realtime -- Run-State Reconcile on Subscribe](realtime.md#run-state-reconcile-on-subscribe)). The row-building loops therefore run in a worker thread; the async DB lookups they depend on are resolved on the loop first.

**Why do Total Usage's active users exclude routine runs?**
A scheduled routine running overnight on someone's behalf produces call rows under their user id, but it is not that person using Quest. Counting it would make the active-user figure read as engagement it is not; the routine runs still count as conversations (with their own sub-count) so the activity is not hidden, just attributed honestly. Deleted conversations lose their routine link, so their calls count as organic -- the same convention as the Users report.

**Why does Total Usage show a cost lower bound instead of `n/a`?**
The other sections null out a figure as soon as one model in it is unpriced, which is right for a per-conversation or per-user figure the admin can drill into. The Total Usage matrix aggregates everything, so one unpriced model used once would blank the lifetime cost permanently and every window it falls in. Showing the priceable portion marked `≥` keeps the information while still flagging it as incomplete; the chart does the same with hatched bars.

**Why hand-rolled SVG charts instead of a chart library?**
Four bar charts with gridlines, ticks and a hover readout are ~150 lines of SVG; a charting dependency would add hundreds of kilobytes to the bundle for an admin-only page, and the frontend already prefers dependency-free utilities (the CSV parser, the markdown renderers) where the need is this bounded.

**Why do the Docs / Tables / Memories reports read only the metadata rows?**
A per-user adoption view needs counts, sizes and timestamps, all of which the `docs` / `data_tables` / `memories` rows (and the suggestion rows) already carry. Counting actual writes would mean listing every doc's `revisions/` directory (snapshots are pruned past `DOC_REVISION_RETENTION_DAYS` and `DOC_REVISION_MAX_COUNT`, so old activity is gone anyway) or opening every table's `table.db` for its change log, one file per item on an admin request; the one-timestamp-per-item "updated in range" figure is cheap, honest about what it is, and enough to see who is active. Nothing a user wrote -- doc bodies, titles, table rows, memory text -- leaves the store: the report exists to see adoption, not to read content.

**Why does the Memories report attribute project and doc memories to the owner but their suggestions to the suggester?**
A project memory belongs to the project and a doc memory to the doc, each owned by one user, so those figures on a row are the memories of what that user owns, whoever wrote them. A suggestion is raised in one person's conversation (the `user_id` on the row) and is that person's to accept or dismiss, so the funnel measures how that person responds to the model's suggestions, whichever project or doc they were working on.

**Why hide the menu item while impersonating?**
Mirrors the existing impersonation UI affordance: while pretending to be another user, admin-only entry points are hidden to avoid identity-confusion during debugging sessions. Backend admin checks still 403 even if the link is hit directly during impersonation.
