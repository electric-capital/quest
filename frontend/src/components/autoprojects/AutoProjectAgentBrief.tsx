import { useEffect, useId, useRef, useState } from 'react'
import { ChevronDown, ChevronRight, History, Pencil } from 'lucide-react'
import type { FileSource } from '../../api/fileApi'
import type { AutoProject, AutoProjectAgentBriefState } from '../../api/types'
import { useIsMobile } from '../../hooks/useIsMobile'
import { useClampOverflow } from '../../hooks/useClampOverflow'
import { AutoProjectBriefEditor } from './AutoProjectBriefEditor'
import { AutoProjectBriefMarkdown } from './AutoProjectBriefMarkdown'
import { briefAttribution, parseBriefSource } from './autoprojectBriefSource'
import { AutoProjectTimeAgo } from './AutoProjectBriefControls'

const EMPTY_TEXT =
  'No agent brief yet. Updates write internal notes here (entity IDs, folder locations, technical details) for future runs, or add your own.'

/**
 * The Agent Brief card (AutoProjectPage's main column, under the user-facing
 * Brief): internal notes and technical documentation kept by runs via
 * `update_autoproject_agent_brief` and editable by the user.
 *
 * Appears COLLAPSED by default when loading the page so internal details
 * (system IDs, folder locations, schemas) stay out of the user's way while
 * remaining one click away to inspect, edit, or browse History.
 */
export function AutoProjectAgentBrief({
  autoproject,
  onAgentBrief,
  onStale,
  historyOpen,
  onOpenHistory,
  onOpenFile,
}: {
  autoproject: AutoProject
  onAgentBrief: (agentBrief: AutoProjectAgentBriefState) => void
  onStale: () => void
  historyOpen: boolean
  onOpenHistory: () => void
  onOpenFile: (workspacePath: string, filename: string, source: FileSource) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const [editing, setEditing] = useState(false)
  const editButtonRef = useRef<HTMLButtonElement>(null)
  const returnFocusRef = useRef(false)
  const headingId = useId()
  const bodyId = useId()

  useEffect(() => {
    if (editing || !returnFocusRef.current) return
    returnFocusRef.current = false
    editButtonRef.current?.focus()
  }, [editing])

  const leaveEditor = () => {
    returnFocusRef.current = true
    setEditing(false)
  }

  const toggleExpanded = () => {
    if (expanded && editing) return
    setExpanded((open) => !open)
  }

  const content = autoproject.agent_brief ?? ''
  const version = autoproject.agent_brief_version ?? 0
  const hasAgentBrief = content.trim() !== ''
  const attribution = briefAttribution(autoproject.agent_brief_source ?? null, autoproject.agent_brief_run_seq ?? null)
  const byUpdate = parseBriefSource(autoproject.agent_brief_source ?? null).kind === 'run'
  const updatedAt = autoproject.agent_brief_updated_at ?? null

  let body
  if (editing) {
    body = (
      <AutoProjectBriefEditor
        kind="agent_brief"
        autoproject={autoproject}
        onSaved={(agentBrief) => {
          onAgentBrief(agentBrief)
          leaveEditor()
        }}
        onCancel={leaveEditor}
        onStale={onStale}
      />
    )
  } else if (hasAgentBrief) {
    body = <AutoProjectAgentBriefBody autoprojectId={autoproject.id} content={content} onOpenFile={onOpenFile} />
  } else {
    body = <p className="autoproject-card-empty">{EMPTY_TEXT}</p>
  }

  return (
    <section className="autoproject-card autoproject-agent-brief" aria-labelledby={headingId}>
      <div className={`autoproject-card-head${expanded ? '' : ' autoproject-card-head--collapsed'}`}>
        <h2 id={headingId} className="autoproject-card-title">
          <button
            type="button"
            className="autoproject-card-collapse-button"
            aria-expanded={expanded}
            aria-controls={bodyId}
            disabled={editing}
            onClick={toggleExpanded}
          >
            {expanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
            <span>Agent brief</span>
          </button>
        </h2>
        {!editing && (
          <p className="autoproject-card-meta">
            {hasAgentBrief && (attribution || updatedAt) ? (
              byUpdate && updatedAt ? (
                <>
                  Internal notes
                  <span aria-hidden="true"> · </span>
                  Updated <AutoProjectTimeAgo iso={updatedAt} />
                  {attribution && (
                    <>
                      <span aria-hidden="true"> · </span>
                      {attribution.toLowerCase()}
                    </>
                  )}
                </>
              ) : (
                <>
                  Internal notes
                  {attribution && (
                    <>
                      <span aria-hidden="true"> · </span>
                      {attribution}
                    </>
                  )}
                  {updatedAt && (
                    <>
                      <span aria-hidden="true"> · </span>
                      <AutoProjectTimeAgo iso={updatedAt} />
                    </>
                  )}
                </>
              )
            ) : (
              'Internal notes for future runs'
            )}
          </p>
        )}
        {(expanded || historyOpen) && (
          <div className="autoproject-card-actions">
            {expanded && !editing && (
              <button
                ref={editButtonRef}
                type="button"
                className="autoproject-ctl-button"
                onClick={() => setEditing(true)}
                aria-label={hasAgentBrief ? 'Edit agent brief' : 'Write the agent brief'}
              >
                <Pencil size={13} aria-hidden="true" />
                Edit
              </button>
            )}
            {version > 0 && (
              <button
                type="button"
                className="autoproject-ctl-button"
                onClick={onOpenHistory}
                aria-expanded={historyOpen}
                aria-label="Agent brief history"
              >
                <History size={13} aria-hidden="true" />
                History
              </button>
            )}
          </div>
        )}
      </div>
      {expanded && (
        <div id={bodyId} className="autoproject-card-body">
          {body}
        </div>
      )}
    </section>
  )
}

function AutoProjectAgentBriefBody({
  autoprojectId,
  content,
  onOpenFile,
}: {
  autoprojectId: string
  content: string
  onOpenFile: (workspacePath: string, filename: string, source: FileSource) => void
}) {
  const isMobile = useIsMobile()
  const [expanded, setExpanded] = useState(false)
  const bodyRef = useRef<HTMLDivElement>(null)
  const bodyId = useId()
  const overflows = useClampOverflow(bodyRef, isMobile && !expanded, content, false)

  const clampable = isMobile && overflows
  const clamped = isMobile && !expanded
  return (
    <>
      <div
        ref={bodyRef}
        id={bodyId}
        className={`autoproject-brief-body${clamped ? ' clamp' : ''}${clamped && overflows ? ' clamped' : ''}`}
      >
        <AutoProjectBriefMarkdown autoprojectId={autoprojectId} content={content} onOpenFile={onOpenFile} />
      </div>
      {clampable && (
        <button
          type="button"
          className="autoproject-brief-toggle"
          aria-expanded={expanded}
          aria-controls={bodyId}
          onClick={() => setExpanded((v) => !v)}
        >
          {expanded ? 'Show less' : 'Show full agent brief'}
        </button>
      )}
    </>
  )
}
