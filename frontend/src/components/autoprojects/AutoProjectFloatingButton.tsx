import { MessageSquare } from 'lucide-react'
import './AutoProjectFloatingButton.css'

/**
 * The floating button's mode, derived from the AutoProject's active run and
 * composer state in AutoProjectMainColumn:
 *
 * - `composer`: idle; jumps to the composer and focuses it.
 * - `answer`: the active run waits on a question (composer unlocked to answer);
 *   jumps to the composer and focuses it.
 * - `waiting`: the active run waits on an approval or connect card (composer
 *   locked); jumps to the latest update where the card sits.
 * - `working`: the agent is actively running (or a start/answer is in flight);
 *   turns into an animated spinner that jumps to the latest update.
 */
export type AutoProjectFloatingButtonMode = 'composer' | 'answer' | 'waiting' | 'working'

export interface AutoProjectFloatingButtonProps {
  mode: AutoProjectFloatingButtonMode
  onJumpToComposer: () => void
  onJumpToLatest: () => void
}

function buttonLabel(mode: AutoProjectFloatingButtonMode): string {
  switch (mode) {
    case 'working':
      return 'Working — jump to latest update'
    case 'waiting':
      return 'Jump to latest update (needs your input)'
    case 'answer':
      return 'Jump to composer to answer'
    case 'composer':
      return 'Jump to composer'
  }
}

/**
 * Floating bottom-left action button on the AutoProject page
 * (AutoProjectMainColumn): jumps to the in-flow composer while idle or
 * answering a question, and turns into an animated spinner while the agent is
 * working that scrolls to the latest update when clicked.
 */
export function AutoProjectFloatingButton({
  mode,
  onJumpToComposer,
  onJumpToLatest,
}: AutoProjectFloatingButtonProps) {
  const working = mode === 'working'
  const attention = mode === 'answer' || mode === 'waiting'
  const label = buttonLabel(mode)
  const onClick = mode === 'working' || mode === 'waiting' ? onJumpToLatest : onJumpToComposer

  return (
    <button
      type="button"
      className={`autoproject-floating-jump${working ? ' autoproject-floating-jump--working' : ''}${attention ? ' autoproject-floating-jump--attention' : ''}`}
      onClick={onClick}
      aria-label={label}
      title={label}
      data-mode={mode}
    >
      {working ? (
        <span className="autoproject-floating-spinner" aria-hidden="true">
          <svg className="autoproject-floating-spinner-ring" viewBox="0 0 24 24" width="22" height="22" fill="none">
            <circle className="autoproject-floating-spinner-track" cx="12" cy="12" r="9" strokeWidth="2.25" />
            <circle
              className="autoproject-floating-spinner-arc"
              cx="12"
              cy="12"
              r="9"
              strokeWidth="2.25"
              strokeLinecap="round"
              strokeDasharray="18 40"
            />
          </svg>
          <span className="autoproject-floating-spinner-core" />
        </span>
      ) : mode === 'waiting' ? (
        <>
          <span className="autoproject-floating-dot" aria-hidden="true" />
          <span>Needs you</span>
        </>
      ) : (
        <>
          <MessageSquare size={15} className="autoproject-floating-icon" aria-hidden="true" />
          <span>{mode === 'answer' ? 'Answer' : 'Composer'}</span>
          {mode === 'answer' && <span className="autoproject-floating-dot" aria-hidden="true" />}
        </>
      )}
    </button>
  )
}
