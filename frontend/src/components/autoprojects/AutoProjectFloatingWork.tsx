import { PanelRight, Square } from 'lucide-react'
import { QuestLogo } from '../QuestLogo'
import { formatElapsed, useElapsedSeconds } from './AutoProjectActivityLine'
import './AutoProjectFloatingWork.css'

export type AutoProjectFloatingWorkMode = 'working' | 'waiting'

export interface AutoProjectFloatingWorkProps {
  /** `working` while a run is starting or executing; `waiting` while waiting on a card. */
  mode: AutoProjectFloatingWorkMode
  /** Live step label (e.g. "Starting", "Reading files", "Waiting for your approval"). */
  label: string
  /** Update number when known (`Update N`), else null (`New update`). */
  seq: number | null
  /** User prompt for the active update, shown truncated under the activity label. */
  prompt?: string | null
  /** ISO timestamp to count elapsed time from, when known. */
  startedAt?: string | null
  /** Scroll the page to the active / newest update. */
  onJumpToUpdate: () => void
  /** Toggle the active run's transcript in the detail panel (when its conversation is known). */
  onViewDetails?: () => void
  /** Whether this active run's transcript is currently open in the detail panel. */
  detailsOpen?: boolean
  /** Stop the active run (when its conversation is known). */
  onStop?: () => void
  stopping?: boolean
  stopError?: string | null
}

/**
 * Floating status bar shown in the AutoProject floating composer dock while an
 * active run is working or waiting on an approval/connect card (when the
 * composer input itself is locked). Displays the animated Quest logo (or a
 * "Needs you" dot while waiting), the live activity label, the update number
 * and truncated prompt, ticking elapsed time, quick navigation to the update
 * and its transcript, and Stop.
 */
export function AutoProjectFloatingWork({
  mode,
  label,
  seq,
  prompt = null,
  startedAt = null,
  onJumpToUpdate,
  onViewDetails,
  detailsOpen = false,
  onStop,
  stopping = false,
  stopError = null,
}: AutoProjectFloatingWorkProps) {
  const elapsed = useElapsedSeconds(startedAt)
  const trimmedPrompt = prompt?.trim() || null
  const seqLabel = seq !== null ? `Update ${seq}` : 'New update'
  const jumpAriaLabel =
    mode === 'waiting'
      ? `${label} — jump to ${seqLabel.toLowerCase()}`
      : `${label} — jump to ${seqLabel.toLowerCase()}`

  return (
    <div
      className={`autoproject-floating-work autoproject-floating-work--${mode}`}
      data-mode={mode}
      data-testid="autoproject-floating-work"
    >
      <div className="autoproject-floating-work-row">
        <button
          type="button"
          className="autoproject-floating-work-body"
          onClick={onJumpToUpdate}
          aria-label={jumpAriaLabel}
          title={jumpAriaLabel}
        >
          <span className="autoproject-floating-work-indicator" aria-hidden="true">
            {mode === 'working' ? (
              <QuestLogo animated className="autoproject-floating-work-logo" />
            ) : (
              <span className="autoproject-floating-work-dot" />
            )}
          </span>
          <span className="autoproject-floating-work-text">
            <span className="autoproject-floating-work-head">
              <span className="autoproject-floating-work-label" aria-live="polite" title={label}>
                {label}
              </span>
              <span className="autoproject-floating-work-seq">{seqLabel}</span>
            </span>
            {trimmedPrompt && (
              <span className="autoproject-floating-work-prompt" title={trimmedPrompt}>
                {trimmedPrompt}
              </span>
            )}
          </span>
        </button>

        <div className="autoproject-floating-work-actions">
          {startedAt && (
            <span className="autoproject-floating-work-elapsed" title="Time since the update started">
              {formatElapsed(elapsed)}
            </span>
          )}
          {mode === 'waiting' && (
            <button
              type="button"
              className="autoproject-floating-work-review"
              onClick={onJumpToUpdate}
            >
              Review
            </button>
          )}
          {onViewDetails && (
            <button
              type="button"
              className="autoproject-floating-work-details"
              aria-pressed={detailsOpen}
              aria-label={detailsOpen ? 'Close details' : 'View details'}
              title={detailsOpen ? 'Close details' : 'View details'}
              onClick={onViewDetails}
            >
              <PanelRight size={15} aria-hidden="true" />
              <span className="autoproject-floating-work-details-label">
                {detailsOpen ? 'Close details' : 'View details'}
              </span>
            </button>
          )}
          {onStop &&
            (stopping ? (
              <button
                type="button"
                className="autoproject-floating-work-stopping"
                disabled
              >
                Stopping...
              </button>
            ) : (
              <button
                type="button"
                className="composer-send composer-stop autoproject-floating-work-stop"
                onClick={onStop}
                title="Stop"
                aria-label="Stop"
              >
                <Square size={14} fill="currentColor" />
              </button>
            ))}
        </div>
      </div>

      {stopError && (
        <div className="autoproject-floating-work-error" role="alert">
          {stopError}
        </div>
      )}
    </div>
  )
}
