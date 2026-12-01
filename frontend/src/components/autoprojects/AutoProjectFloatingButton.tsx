import { SquarePen } from 'lucide-react'
import { QuestLogo } from '../QuestLogo'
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
 *   shows the animated Quest logo spinner with a "Working" label and scrolls
 *   to the latest update when clicked.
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
      return 'New Request — jump to composer'
  }
}

/**
 * Floating bottom-left action button on the AutoProject page
 * (AutoProjectMainColumn): jumps to the in-flow composer while idle or
 * answering a question, and switches to an animated Quest logo spinner
 * labelled "Working" while the agent is working that scrolls to the latest
 * update when clicked.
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
        <>
          <QuestLogo animated className="autoproject-floating-logo" />
          <span>Working</span>
        </>
      ) : mode === 'waiting' ? (
        <>
          <span className="autoproject-floating-dot" aria-hidden="true" />
          <span>Needs you</span>
        </>
      ) : (
        <>
          <SquarePen size={15} className="autoproject-floating-icon" aria-hidden="true" />
          <span>{mode === 'answer' ? 'Answer' : 'New Request'}</span>
          {mode === 'answer' && <span className="autoproject-floating-dot" aria-hidden="true" />}
        </>
      )}
    </button>
  )
}
