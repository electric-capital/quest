/**
 * ProvidersReportTable - System Reports "Inference Providers" section.
 *
 * Fetches /admin/system-monitor/provider-report for a selected date range and
 * renders one row per inference provider with at least one call in range
 * (Vertex AI combining Gemini + Claude on Vertex, each configured or deleted
 * provider instance, and legacy genapi rows when present): total cost (with a
 * >= lower bound when a provider mixes priced and unpriced models), spend
 * share, distinct users and conversations, average call latency, routine and
 * sub-agent cost shares, and the per-model token breakdown.
 */

import { useMemo } from 'react';
import { fetchAdminProviderReport } from '../api/client';
import type {
  AdminCostSource,
  AdminProviderReportRow,
  AdminProviderReportStatus,
} from '../api/types';
import { formatCompactNumber, formatNumber } from '../utils/formatters';
import {
  ConversationUsageCell,
  describeCostSource,
  formatCost,
} from './ConversationUsageCell';
import {
  FeatureUsageReportFrame,
  SubLine,
  plural,
  useRangedAdminReport,
} from './FeatureUsageReport';
import './ProvidersReportTable.css';

const UNPRICED_TITLE =
  'Some models on this provider have no pricing entry and reported no amounts, so the exact cost cannot be computed';

const PARTIAL_COST_TITLE =
  'Lower bound: this provider also has calls on a model without a pricing entry; per-model figures are in the token-usage column';

const STATUS_BADGES: Record<
  Exclude<AdminProviderReportStatus, 'configured'>,
  { label: string; title: string }
> = {
  deleted: {
    label: 'deleted',
    title: 'This provider instance is no longer configured; historical calls remain recorded',
  },
  legacy: {
    label: 'legacy',
    title: 'Historical calls made over the retired direct Gemini transport before Vertex AI',
  },
  unconfigured: {
    label: 'unconfigured',
    title: 'This provider is currently missing credentials or endpoint configuration',
  },
};

export function formatDurationMs(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms) || ms <= 0) return '—';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const totalSeconds = ms / 1000;
  if (totalSeconds < 60) return `${totalSeconds.toFixed(1)}s`;
  let minutes = Math.floor(totalSeconds / 60);
  let seconds = Math.round(totalSeconds % 60);
  if (seconds === 60) {
    minutes += 1;
    seconds = 0;
  }
  return seconds > 0 ? `${minutes}m ${seconds}s` : `${minutes}m`;
}

function combineCostSources(sources: (AdminCostSource | null)[]): AdminCostSource | null {
  let combined: AdminCostSource | null = null;
  for (const s of sources) {
    if (!s) continue;
    if (combined === null) {
      combined = s;
    } else if (combined !== s) {
      return 'mixed';
    }
  }
  return combined;
}

function SplitCostCell({
  cost,
  source,
}: {
  cost: number | null;
  source: AdminCostSource | null;
}) {
  if (cost === null) {
    return (
      <span className="cell-empty" title={UNPRICED_TITLE}>
        n/a
      </span>
    );
  }
  if (cost === 0) {
    return <span className="cell-empty">&mdash;</span>;
  }
  return (
    <span className="cost-value" title={describeCostSource(source)}>
      {formatCost(cost, source)}
    </span>
  );
}

function ProviderTotalCostCell({
  row,
  totalKnownCost,
}: {
  row: AdminProviderReportRow;
  totalKnownCost: number;
}) {
  const exact = row.usage_total.estimated_cost_usd;
  const share =
    totalKnownCost > 0 && row.known_cost_usd > 0
      ? (() => {
          const pct = Math.round((row.known_cost_usd / totalKnownCost) * 100);
          return `${pct === 0 ? '<1' : pct}% of spend`;
        })()
      : null;

  let main: React.ReactNode;
  if (exact !== null) {
    if (exact === 0) {
      main = <span className="cell-empty">&mdash;</span>;
    } else {
      main = (
        <span className="cost-value" title={describeCostSource(row.usage_total.cost_source)}>
          {formatCost(exact, row.usage_total.cost_source)}
        </span>
      );
    }
  } else if (row.known_cost_usd > 0) {
    main = (
      <span
        className="cost-value-partial"
        title={`${PARTIAL_COST_TITLE} (${describeCostSource(row.known_cost_source)})`}
      >
        &ge; {formatCost(row.known_cost_usd, row.known_cost_source)}
      </span>
    );
  } else {
    main = (
      <span className="cell-empty" title={UNPRICED_TITLE}>
        n/a
      </span>
    );
  }

  return (
    <>
      {main}
      <SubLine parts={[share]} />
    </>
  );
}

function providerSubParts(row: AdminProviderReportRow): (string | null)[] {
  const showKind = row.kind_label && row.kind_label !== row.label;
  const showId = row.provider_id !== row.kind && row.provider_id !== row.label;
  return [
    showKind ? row.kind_label : null,
    showId ? row.provider_id : null,
    plural(row.model_count, 'model'),
  ];
}

function formatProviderTooltip(row: AdminProviderReportRow): string {
  const lines = [
    `${row.label} (${row.kind_label})`,
    `ID: ${row.provider_id}`,
    `Status: ${row.status}`,
    `${plural(row.model_count, 'model')} used in range`,
  ];
  return lines.join('\n');
}

export function ProvidersReportTable() {
  const { data, error, isRefreshing, load, range } = useRangedAdminReport(
    fetchAdminProviderReport,
  );
  const rows = data?.providers ?? null;

  const { summary, totalKnownCost } = useMemo(() => {
    if (!rows) return { summary: null, totalKnownCost: 0 };
    const totalCalls = rows.reduce((acc, r) => acc + r.usage_total.call_count, 0);
    const totalTokens = rows.reduce((acc, r) => acc + r.usage_total.total_tokens, 0);
    const knownCost = rows.reduce((acc, r) => acc + r.known_cost_usd, 0);
    const hasUnpriced = rows.some((r) => r.usage_total.estimated_cost_usd === null);
    const costSource = combineCostSources(rows.map((r) => r.known_cost_source));

    const parts = [
      plural(rows.length, 'provider'),
      plural(totalCalls, 'call'),
      `${formatCompactNumber(totalTokens)} tokens`,
    ];
    if (knownCost > 0) {
      const formatted = formatCost(knownCost, costSource);
      parts.push(hasUnpriced ? `≥ ${formatted}` : formatted);
    }
    return {
      summary: `${parts.join(' · ')} in range`,
      totalKnownCost: knownCost,
    };
  }, [rows]);

  return (
    <div className="providers-report">
      <FeatureUsageReportFrame
        title="Inference Providers"
        summary={summary}
        summaryTitle="Inference providers with at least one recorded model call in the selected range, summed across every user and model"
        range={range}
        isRefreshing={isRefreshing}
        onRefresh={() => load()}
        loading={rows === null}
        emptyMessage={rows && rows.length === 0 ? 'No provider calls in this range.' : null}
        error={error}
      >
        <table>
          <thead>
            <tr>
              <th className="col-provider">Provider</th>
              <th
                className="col-cost"
                title="Total spend on this provider in range (~ marks a list-price estimate; ≥ marks a lower bound excluding unpriced models)"
              >
                Cost
              </th>
              <th
                className="col-users"
                title="Distinct users with at least one call on this provider in range"
              >
                Users
              </th>
              <th
                className="col-conversations"
                title="Distinct conversations with at least one call on this provider in range (routine runs shown below when present)"
              >
                Convos
              </th>
              <th
                className="col-latency"
                title="Average API call duration across calls with a recorded duration (> 0ms) in range"
              >
                Avg latency
              </th>
              <th
                className="col-routine-cost"
                title="Share of this provider's spend accrued in routine-created conversations in range"
              >
                Routine cost
              </th>
              <th
                className="col-subagent-cost"
                title="Share of this provider's spend accrued by sub-agent calls in range"
              >
                Subagent cost
              </th>
              <th className="col-tokens">Token usage</th>
            </tr>
          </thead>
          <tbody>
            {(rows ?? []).map((row) => {
              const badge =
                row.status === 'configured' ? null : STATUS_BADGES[row.status];
              return (
                <tr key={row.provider_id}>
                  <td className="col-provider" title={formatProviderTooltip(row)}>
                    <span className="provider-cell-name">
                      {badge && (
                        <span
                          className={`kind-badge provider-status-${row.status}`}
                          title={badge.title}
                        >
                          {badge.label}
                        </span>
                      )}
                      {row.label}
                    </span>
                    <SubLine parts={providerSubParts(row)} />
                  </td>
                  <td className="col-cost">
                    <ProviderTotalCostCell row={row} totalKnownCost={totalKnownCost} />
                  </td>
                  <td
                    className="col-users"
                    title={`${plural(row.user_count, 'distinct user')} on ${row.label} in range`}
                  >
                    {formatNumber(row.user_count)}
                  </td>
                  <td
                    className="col-conversations"
                    title={
                      `${plural(row.conversation_count, 'distinct conversation')} on ${row.label} in range` +
                      (row.routine_conversation_count > 0
                        ? ` (${plural(row.routine_conversation_count, 'routine run')})`
                        : '')
                    }
                  >
                    {formatNumber(row.conversation_count)}
                    <SubLine
                      parts={[
                        row.routine_conversation_count > 0
                          ? `${formatNumber(row.routine_conversation_count)} routine`
                          : null,
                      ]}
                    />
                  </td>
                  <td
                    className="col-latency"
                    title={
                      row.avg_duration_ms !== null
                        ? `Average ${formatNumber(row.avg_duration_ms)} ms across ${plural(row.timed_call_count, 'timed call')}`
                        : 'No calls with a recorded duration in range'
                    }
                  >
                    {row.avg_duration_ms !== null ? (
                      formatDurationMs(row.avg_duration_ms)
                    ) : (
                      <span className="cell-empty">&mdash;</span>
                    )}
                  </td>
                  <td className="col-routine-cost">
                    <SplitCostCell
                      cost={row.cost_routines_usd}
                      source={row.cost_routines_source}
                    />
                  </td>
                  <td className="col-subagent-cost">
                    <SplitCostCell
                      cost={row.cost_subagents_usd}
                      source={row.cost_subagents_source}
                    />
                  </td>
                  <td className="col-tokens">
                    <ConversationUsageCell
                      usageByModel={row.usage_by_model}
                      usageTotal={row.usage_total}
                    />
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </FeatureUsageReportFrame>
    </div>
  );
}
