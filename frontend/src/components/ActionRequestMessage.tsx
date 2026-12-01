import React, { useState, useEffect } from 'react';
import { resolveActionRequest } from '../api/client';
import { endpoints } from '../api/config';
import type { ActionRequestMessage as ActionRequestMessageType, PreviewField } from '../api/types';
import { emitRequestCountChange } from '../services/requestEvents';
import { useGlobalRealtimeSync } from '../hooks/useRealtimeSync';
import { ReviseFeedbackForm } from './ReviseFeedbackForm';
import { ActionRequestPreviewFields, selectableChanges } from './ActionRequestPreviewFields';
import {
  SkippedChangesLine,
  approveLabelFor,
  skippedItemsOf,
  skippedResultsOf,
} from './DocEditGroupPreview';
import { AnimatedWidthButton } from './AnimatedWidthButton';
import './ActionRequestMessage.css';

interface ActionRequestMessageProps {
  message: ActionRequestMessageType;
  conversationId: string;
}

type PendingAction = 'approve' | 'revise' | 'stop' | null;

/**
 * Wrapped in React.memo to prevent re-renders when parent re-renders
 * with the same props. Action request messages are static once created,
 * so memoization prevents unnecessary re-renders during streaming.
 */
export const ActionRequestMessage = React.memo(function ActionRequestMessage({ message, conversationId }: ActionRequestMessageProps) {
  const [status, setStatus] = useState<'open' | 'denied' | 'executed' | 'stopped'>(message.status);
  // Which button's request is in flight, so only THAT button relabels
  // (Stop -> "Stopping...") instead of the Approve button showing
  // "Processing..." for every action.
  const [pendingAction, setPendingAction] = useState<PendingAction>(null);
  const isProcessing = pendingAction !== null;
  const [error, setError] = useState<string | null>(null);
  const [previewFields, setPreviewFields] = useState<PreviewField[] | undefined>(message.preview_fields);
  const [approveLabel, setApproveLabel] = useState<string>(message.approve_label || 'Approve');
  // Server-derived collapsed-card fields (see the handler's resolved_label /
  // summary_snippet); refreshed from the API on mount for old messages that
  // predate them.
  const [resolvedLabel, setResolvedLabel] = useState<string | undefined>(message.resolved_label);
  const [summarySnippet, setSummarySnippet] = useState<string | undefined>(message.summary_snippet);
  // True while the inline revise-with-feedback textarea is showing in
  // place of the Approve/Revise/Stop button row.
  const [reviseMode, setReviseMode] = useState(false);
  // Persisted deny feedback (shown under the "Denied" status when the
  // card is collapsed). Populated from the message itself if present
  // and refreshed from the API on mount when the status flips.
  const initialFeedback = (message.feedback as string | undefined)
    ?? (message.result && typeof message.result === 'object'
      ? (message.result as Record<string, unknown>).feedback as string | undefined
      : undefined)
    ?? null;
  const [feedback, setFeedback] = useState<string | null>(initialFeedback ?? null);
  // Resolved cards collapse to a one-line summary; this re-expands them so
  // the reasoning and preview fields stay accessible after a decision.
  const [expanded, setExpanded] = useState(false);
  // Partial approval of a card with separately skippable changes (a
  // write_doc multi_edit): the unticked changes by position, with the
  // reason typed for each. Sent as the resolve body's skipped_items.
  const [skippedEdits, setSkippedEdits] = useState<Record<number, string>>({});
  // What the executed card left out (result.skipped), for the collapsed
  // line; from the message, the resolve response, the WS event or the
  // mount refetch.
  const [skippedResults, setSkippedResults] = useState(() => skippedResultsOf(message.result));

  // On mount, if the stored status is 'open', check the database for the current status.
  // Also fetch preview_fields from the server for old messages that lack them.
  useEffect(() => {
    if (message.request_id) {
      const needsStatusCheck = message.status === 'open';
      const needsPreview = !message.preview_fields;
      const needsResolvedMeta = message.resolved_label === undefined;
      if (needsStatusCheck || needsPreview || needsResolvedMeta) {
        fetch(endpoints.actionRequest(message.request_id), { credentials: 'include' })
          .then((res) => {
            if (res.ok) return res.json();
            return null;
          })
          .then((data) => {
            if (data) {
              if (data.status !== 'open') {
                setStatus(data.status);
              }
              if (data.preview_fields) {
                setPreviewFields(data.preview_fields);
              }
              if (data.approve_label) {
                setApproveLabel(data.approve_label);
              }
              if (data.resolved_label) {
                setResolvedLabel(data.resolved_label);
              }
              if (typeof data.summary_snippet === 'string') {
                setSummarySnippet(data.summary_snippet);
              }
              // Surface persisted deny feedback (lives in result.feedback)
              // so a reload still shows the user's reason.
              const result = data.result as Record<string, unknown> | null | undefined;
              const fb = result && typeof result === 'object'
                ? (result.feedback as string | undefined)
                : undefined;
              if (fb) setFeedback(fb);
              if (result) setSkippedResults(skippedResultsOf(result));
            }
          })
          .catch(() => {
            // Ignore fetch errors on mount check
          });
      }
    }
  }, [message.request_id, message.status, message.preview_fields, message.resolved_label]);

  // Persistent WS: live-flip the card when this action request is resolved
  // from anywhere (another tab, REST call, headless resume), and re-check
  // open cards after a WS reconnect.
  useGlobalRealtimeSync({
    enabled: Boolean(message.request_id),
    onEvent: (event) => {
      if (event.type !== 'wait_handle_resolved') return false;
      if (event.request_id !== message.request_id) return false;
      const eventStatus = event.status;
      // Map wait-handle status to action-request status. Accepted means the
      // request was executed; rejected means denied; stopped means the
      // user halted the loop (the model hears about it with their next
      // message); cancelled / timed_out we treat as still resolved (the
      // model loop will close the card on its next turn but visually we
      // collapse it).
      if (eventStatus === 'accepted') {
        setStatus('executed');
        if (event.response?.result) setSkippedResults(skippedResultsOf(event.response.result));
      } else if (eventStatus === 'stopped') {
        setStatus('stopped');
      } else if (
        eventStatus === 'rejected'
        || eventStatus === 'cancelled'
        || eventStatus === 'timed_out'
      ) {
        setStatus('denied');
        const fb = typeof event.response?.feedback === 'string'
          ? event.response.feedback
          : undefined;
        if (fb) setFeedback(fb);
      }
      return false;
    },
    onRefresh: () => {
      if (!message.request_id || status !== 'open') return;
      fetch(endpoints.actionRequest(message.request_id), { credentials: 'include' })
        .then((res) => (res.ok ? res.json() : null))
        .then((data) => {
          if (!data) return;
          if (data.status && data.status !== 'open') setStatus(data.status);
          const result = data.result as Record<string, unknown> | null | undefined;
          const fb = result && typeof result === 'object'
            ? (result.feedback as string | undefined)
            : undefined;
          if (fb) setFeedback(fb);
          if (result) setSkippedResults(skippedResultsOf(result));
        })
        .catch(() => {
          // Ignore transient fetch errors on reconnect check
        });
    },
  });

  const handleApprove = async () => {
    setPendingAction('approve');
    setError(null);
    try {
      const result = await resolveActionRequest(
        message.request_id, 'execute', undefined,
        { skippedItems: skippedItemsOf(skippedEdits) },
      );
      setStatus(result.status as 'executed');
      setSkippedResults(skippedResultsOf(result.result));
      emitRequestCountChange();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to execute request');
    } finally {
      setPendingAction(null);
    }
  };

  // subagent_return cards live in a read-only subagent conversation the
  // target user cannot type into, so "stop and wait for the next message"
  // has no meaning there: they keep the hard Deny that ends the run.
  // Every other card gets Stop, which discards the request AND halts the
  // conversation loop; the composer unlocks and the model only learns of
  // it (verdict "stopped") together with the user's next message.
  const isSubagentReturn = message.request_type === 'subagent_return';

  const handleStopOrDeny = async () => {
    setPendingAction('stop');
    setError(null);
    try {
      const result = await resolveActionRequest(
        message.request_id,
        isSubagentReturn ? 'deny' : 'stop',
      );
      setStatus(result.status as 'denied' | 'stopped');
      emitRequestCountChange();
    } catch (e) {
      setError(e instanceof Error
        ? e.message
        : (isSubagentReturn ? 'Failed to deny request' : 'Failed to stop request'));
    } finally {
      setPendingAction(null);
    }
  };

  const enterReviseMode = () => {
    setError(null);
    setReviseMode(true);
  };

  const cancelReviseMode = () => {
    setReviseMode(false);
  };

  const submitRevise = async (rawFeedback: string) => {
    const trimmed = rawFeedback.trim();
    if (!trimmed) return;
    setPendingAction('revise');
    setError(null);
    try {
      const result = await resolveActionRequest(
        message.request_id,
        'deny',
        trimmed,
      );
      setStatus(result.status as 'denied');
      // Reflect the feedback locally so the collapsed card shows it
      // immediately without waiting for a refetch.
      setFeedback(trimmed);
      setReviseMode(false);
      emitRequestCountChange();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to send revision');
    } finally {
      setPendingAction(null);
    }
  };

  const toggleEdit = (position: number) => {
    setSkippedEdits((prev) => {
      const next = { ...prev };
      if (position in next) delete next[position];
      else next[position] = '';
      return next;
    });
  };
  const setEditReason = (position: number, reason: string) => {
    setSkippedEdits((prev) => ({ ...prev, [position]: reason }));
  };
  const selectable = selectableChanges(previewFields);
  const approve = approveLabelFor(approveLabel, selectable, Object.keys(skippedEdits).length);

  const renderPreview = (selectableNow: boolean) => (
    <ActionRequestPreviewFields
      previewFields={previewFields}
      params={message.params}
      conversationId={conversationId}
      classPrefix="action-request-preview"
      editSelection={selectableNow && selectable > 0
        ? { skipped: skippedEdits, onToggle: toggleEdit, onReason: setEditReason }
        : undefined}
    />
  );

  // Collapsed resolved state
  if (status !== 'open') {
    // Both fields are computed server-side by the request type's handler
    // (chat/action_request_types); generic fallbacks cover requests whose
    // handler no longer exists.
    const statusLabel = status === 'executed'
      ? (resolvedLabel || 'Sent')
      : status === 'stopped' ? 'Stopped' : 'Denied';
    const snippet = summarySnippet || '';

    return (
      <div className={`action-request-message collapsed ${status}${expanded ? ' expanded' : ''}`}>
        <div className="action-request-icon">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <path d="M22 2L11 13" />
            <path d="M22 2L15 22L11 13L2 9L22 2Z" />
          </svg>
        </div>
        <div className="action-request-collapsed-body">
          <div className="action-request-collapsed-row">
            <div className="action-request-outcome-text">
              <span className="action-request-outcome-status">{statusLabel}:</span>{' '}
              <span className="action-request-id">#{message.request_id}</span>{' '}
              <span className="action-request-outcome-content">{message.display_name}{snippet ? ` -- ${snippet}` : ''}</span>
              {status === 'denied' && feedback && (
                <div className="action-request-feedback">
                  <span className="action-request-feedback-label">Feedback:</span>
                  {feedback}
                </div>
              )}
              {status === 'executed' && (
                <SkippedChangesLine skipped={skippedResults} classPrefix="action-request" />
              )}
            </div>
            <button
              className="action-request-expand-toggle"
              onClick={() => setExpanded((prev) => !prev)}
              aria-expanded={expanded}
              title={expanded ? 'Hide details' : 'Show details'}
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M6 9L12 15L18 9" />
              </svg>
            </button>
          </div>
          {expanded && (
            <div className="action-request-expanded-details">
              {message.reasoning && (
                <div className="action-request-reasoning">{message.reasoning}</div>
              )}
              {renderPreview(false)}
            </div>
          )}
        </div>
      </div>
    );
  }

  // Open state
  return (
    <div className="action-request-message pending">
      <div className="action-request-icon">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
          <path d="M22 2L11 13" />
          <path d="M22 2L15 22L11 13L2 9L22 2Z" />
        </svg>
      </div>
      <div className="action-request-body">
        <div className="action-request-header">
          <span className="action-request-display-name">{message.display_name}</span>
          <span className="action-request-id">#{message.request_id}</span>
        </div>

        {message.reasoning && (
          <div className="action-request-reasoning">{message.reasoning}</div>
        )}

        {renderPreview(!reviseMode)}

        {error && (
          <div className="action-request-error">{error}</div>
        )}

        {reviseMode ? (
          <ReviseFeedbackForm
            onSubmit={submitRevise}
            onCancel={cancelReviseMode}
            isProcessing={isProcessing}
          />
        ) : (
          <div className="action-request-buttons">
            <AnimatedWidthButton
              className="action-request-btn approve"
              onClick={handleApprove}
              disabled={isProcessing || approve.disabled}
              title={approve.title}
            >
              {pendingAction === 'approve' ? 'Processing...' : approve.label}
            </AnimatedWidthButton>
            <button
              className="action-request-btn revise"
              onClick={enterReviseMode}
              disabled={isProcessing}
            >
              Revise
            </button>
            <AnimatedWidthButton
              className={`action-request-btn ${isSubagentReturn ? 'deny' : 'stop'}`}
              onClick={handleStopOrDeny}
              disabled={isProcessing}
              title={isSubagentReturn
                ? 'Deny the return and end the subagent run'
                : 'Discard this request and stop the conversation; the AI resumes with your next message'}
            >
              {pendingAction === 'stop'
                ? (isSubagentReturn ? 'Denying...' : 'Stopping...')
                : (isSubagentReturn ? 'Deny' : 'Stop')}
            </AnimatedWidthButton>
          </div>
        )}
      </div>
    </div>
  );
});
