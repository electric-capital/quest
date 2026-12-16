import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Folder } from 'lucide-react'
import '../NewProjectModal.css'
import './NewAutoProjectPage.css'
import { apiErrorCode } from '../../api/request'
import { createAutoProject } from '../../api/autoprojectsApi'
import type { AutoProject, CreateAutoProjectRequest } from '../../api/types'
import { AUTOPROJECT_DRAFT_KEY } from '../../constants/drafts'
import { useAppConfig } from '../../contexts/AppConfigContext'
import { useConversationSkills } from '../../contexts/ConversationSkillsContext'
import { useAutoProjectFolders } from '../../hooks/useAutoProjectFolders'
import { autoprojectRunStartErrorMessage } from '../../services/autoprojectRuns'
import { formatFolderPathLabel } from '../../utils/autoprojectFolders'
import { autoprojectPath } from '../../utils/autoprojectsRoute'
import { errorMessage } from '../../utils/errorMessage'
import { UploadProgress, type UploadStatus } from '../UploadProgress'
import { AutoProjectComposer } from './AutoProjectComposer'
import { FolderPickerDialog } from './AutoProjectFolderDialogs'
import { AutoProjectNotice, autoprojectNoticeState } from './AutoProjectNotice'
import {
  initialUploadStatus,
  startAutoProjectRunFromComposer,
  type AutoProjectComposerSubmission,
} from './autoprojectComposerSend'

/**
 * Create refusals about the model alone: retried without it, so they never
 * block the AutoProject.
 */
const MODEL_REFUSALS = new Set(['model_not_allowed', 'invalid_model', 'invalid_thinking_effort'])

/**
 * POST /autoprojects for a first Send. A model the user picked in the composer
 * becomes the AutoProject's default; when the server refuses that model the AutoProject
 * is created without one (the run still carries the pick, and the send path
 * reports a model it refuses).
 */
async function createAutoProjectForSubmission(
  submission: AutoProjectComposerSubmission,
  modelPicked: boolean,
  folderId: string | null,
  isPublic: boolean,
): Promise<AutoProject> {
  const baseBody: CreateAutoProjectRequest = { prompt: submission.text, public: isPublic }
  if (folderId) baseBody.folder_id = folderId
  if (!modelPicked || !submission.model) return createAutoProject(baseBody)
  try {
    return await createAutoProject({
      ...baseBody,
      model: submission.model,
      thinking_effort: submission.thinkingEffort,
    })
  } catch (err) {
    if (!MODEL_REFUSALS.has(apiErrorCode(err) ?? '')) throw err
    console.warn('The AutoProject was created without its default model', err)
    return createAutoProject(baseBody)
  }
}

/**
 * The New AutoProject page (/autoprojects/new): an empty page whose composer creates
 * the AutoProject on the first Send, the AutoProjects twin of the home
 * screen's deferred-create flow (HomeComposer):
 *
 * 1. POST /autoprojects with the prompt: the server cuts the title from it and
 *    keeps `title_is_default`, so the first run may rename the AutoProject. When
 *    the user picked a model in the composer, it (with its thinking level)
 *    also becomes the AutoProject's default model, as later picks on its page
 *    do; a refused model is dropped from the create, never blocking it
 *    (createAutoProjectForSubmission). Without a pick the AutoProject keeps no default and
 *    the run takes the composer's seeded model. A refusal (e.g. 409
 *    `autoprojects_cap_reached`) shows inline and nothing else happens; the
 *    composer has already cleared the text (it cannot be re-seeded, as on
 *    the home screen), but the queued skills are put back.
 * 2. startAutoProjectRunFromComposer: the run conversation, the attachment uploads
 *    (UploadProgress strip meanwhile) and the send.
 * 3. Navigate to the AutoProject page. When the AutoProject exists but its run did not
 *    start, or some attachments failed to upload, the message rides the
 *    router state to the AutoProject page's AutoProjectNotice.
 *
 * The "Public AutoProject" checkbox (the New Project modal's, with its
 * styles) is sent as `public` and cannot be changed after the create. Ticking
 * it puts the composer in its public state before anything is sent; the
 * composer then seeds its model again, so a model picked before no longer
 * counts as the user's pick.
 *
 * The composer is bound to AUTOPROJECT_DRAFT_KEY (AutoProjectComposer's header covers the
 * draft-key rules). Send is guarded against a double submit.
 */
export function NewAutoProjectPage({
  initialFolderId = null,
}: {
  initialFolderId?: string | null
} = {}) {
  const { appName } = useAppConfig()
  const navigate = useNavigate()
  const { setQueuedSkillsForConversation } = useConversationSkills()
  const { folders } = useAutoProjectFolders()
  const [selectedFolderId, setSelectedFolderId] = useState<string | null>(initialFolderId)
  const [pickerOpen, setPickerOpen] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const submittingRef = useRef(false)
  const [error, setError] = useState<string | null>(null)
  const [uploadStatus, setUploadStatus] = useState<UploadStatus | null>(null)
  // Set once the user picks a model in the selector (the seed does not count).
  const modelPickedRef = useRef(false)
  const onModelChange = useCallback(() => {
    modelPickedRef.current = true
  }, [])
  const [isPublic, setIsPublic] = useState(false)
  const onPublicChange = useCallback((checked: boolean) => {
    modelPickedRef.current = false
    setIsPublic(checked)
  }, [])

  useEffect(() => {
    setSelectedFolderId(initialFolderId)
  }, [initialFolderId])

  const selectedFolderLabel = selectedFolderId
    ? formatFolderPathLabel(folders, selectedFolderId)
    : ''

  const handleSubmit = useCallback(
    async (submission: AutoProjectComposerSubmission) => {
      if (submittingRef.current) return
      if (!submission.text) {
        // Only pasted images: an AutoProject needs a prompt (its title is cut from it).
        setError('Write a prompt to start the AutoProject.')
        return
      }
      submittingRef.current = true
      setSubmitting(true)
      setError(null)
      setUploadStatus(initialUploadStatus(submission))

      let autoproject: AutoProject
      try {
        autoproject = await createAutoProjectForSubmission(
          submission,
          modelPickedRef.current,
          selectedFolderId,
          isPublic,
        )
      } catch (err) {
        setError(errorMessage(err, 'The AutoProject could not be created.'))
        // The composer cleared its queued skills on Send (after this call
        // returned, so the restore below lands last); nothing was sent.
        if (submission.skillIds.length > 0) {
          setQueuedSkillsForConversation(AUTOPROJECT_DRAFT_KEY, submission.skillIds)
        }
        submittingRef.current = false
        setSubmitting(false)
        setUploadStatus(null)
        return
      }

      const warnings: string[] = []
      let notice: string | null = null
      try {
        await startAutoProjectRunFromComposer(autoproject.id, submission, {
          onUploadStatus: setUploadStatus,
          onWarning: (message) => warnings.push(message),
        })
        if (warnings.length > 0) notice = warnings.join(' ')
      } catch (err) {
        notice = `The AutoProject was created, but its first prompt was not sent: ${autoprojectRunStartErrorMessage(err)}`
      }
      // The page unmounts on navigation; the reset only matters if it does not.
      submittingRef.current = false
      setSubmitting(false)
      setUploadStatus(null)
      navigate(autoprojectPath(autoproject.id), notice ? { state: autoprojectNoticeState(notice) } : undefined)
    },
    [navigate, selectedFolderId, isPublic, setQueuedSkillsForConversation],
  )

  const onSubmit = useCallback(
    (submission: AutoProjectComposerSubmission) => {
      void handleSubmit(submission)
    },
    [handleSubmit],
  )

  return (
    <div className="autoproject-new-page">
      <div className="autoproject-new-page-inner">
        <h1 className="autoproject-new-page-title">New AutoProject</h1>
        <p className="autoproject-new-page-note">
          AutoProjects are a new way to work with an agent across many iterations on very large pieces
          of work. Notes and files about the AutoProject are accumulated automatically.
        </p>
        {folders.length > 0 && (
          <div className="autoproject-new-page-folder-row">
            <button
              type="button"
              className="autoproject-new-page-folder-btn"
              onClick={() => setPickerOpen(true)}
              disabled={submitting}
              title="Choose destination folder"
            >
              <Folder size={14} aria-hidden="true" />
              <span>
                {selectedFolderLabel ? selectedFolderLabel : 'AutoProjects (Root)'}
              </span>
            </button>
          </div>
        )}
        <label className="new-project-public-row autoproject-new-page-public">
          <input
            type="checkbox"
            checked={isPublic}
            onChange={(e) => onPublicChange(e.target.checked)}
            disabled={submitting}
          />
          <span className="new-project-public-label">
            Public AutoProject
            <span className="new-project-public-hint">
              Updates get internet access from the code sandbox, but no access to your internal data
              or connected services (no email, Slack, memories, or skills). Cannot be changed later.
            </span>
          </span>
        </label>
        {error && (
          <div className="autoproject-new-page-error">
            <AutoProjectNotice message={error} onDismiss={() => setError(null)} />
          </div>
        )}
        {uploadStatus && <UploadProgress status={uploadStatus} />}
        <div className="autoproject-new-page-composer">
          <AutoProjectComposer
            draftKey={AUTOPROJECT_DRAFT_KEY}
            onSubmit={onSubmit}
            isPublic={isPublic}
            busy={submitting}
            placeholder={`Describe the goal of the AutoProject and what ${appName} should do first`}
            onModelChange={onModelChange}
          />
        </div>
      </div>
      <FolderPickerDialog
        isOpen={pickerOpen}
        title="Choose folder"
        confirmLabel="Select"
        busyLabel="Selecting..."
        folders={folders}
        currentFolderId={selectedFolderId}
        requireChange={false}
        busy={false}
        error={null}
        onSelect={(folderId) => {
          setSelectedFolderId(folderId)
          setPickerOpen(false)
        }}
        onClose={() => setPickerOpen(false)}
      />
    </div>
  )
}
