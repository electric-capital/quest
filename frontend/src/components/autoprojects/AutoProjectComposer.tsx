/**
 * AutoProjectComposer: the shared <Composer> set up for AutoProjects, used by the
 * New AutoProject page and the AutoProject page.
 *
 * An AutoProject composer never sends on the conversation it is bound to: every
 * Send starts a run on a fresh run conversation (services/autoprojectRuns.ts), so
 * the composer is bound to a stable draft key (constants/drafts.ts:
 * AUTOPROJECT_DRAFT_KEY on the New AutoProject page, autoprojectDraftKey(autoprojectId) on an
 * AutoProject's page)
 * that only keys the model and skills lookups, exactly like the home
 * screen's HOME_DRAFT_KEY:
 *
 * - `skipSendLocks`: a draft key must never get a provider lock (each run is
 *   a new conversation, so the family may change from run to run);
 * - `deferImageUpload`: pasted images reach the host as raw files, uploaded
 *   once the run conversation exists (startAutoProjectRunFromComposer);
 * - `hideFlags`: AutoProject runs take no conversation flags;
 * - the model is seeded on mount (and on a draft key change) with the
 *   `initialModel` when given (an AutoProject's page passes its model), else the
 *   user's last-used model from a fresh GET /me, and picks are
 *   draft-safe (setDraftModelForConversation: no conversation PATCH). A
 *   user's pick in the selector wins over a seed still being read, is
 *   reported to `onModelChange` (the AutoProject page persists it as the AutoProject's
 *   default model) and marks the submission `modelPicked` (the New AutoProject page
 *   passes it to the create); the seed does neither;
 * - `isPublic` (a public AutoProject, or the New AutoProject page while its
 *   box is ticked) is the shared composer's public state: the warning
 *   banner, the public model menu and last-used model, no Skill button, and
 *   no skills in the submission. Changing it keeps a pick that is allowed
 *   in the new mode and otherwise seeds the model again; a pick that is not
 *   allowed stays shown, and counts as the pick, until that seed lands;
 * - a draft key never keeps "loaded" skills (each run starts from a fresh
 *   context), so the skill picker always offers every skill again;
 * - the unsent text is kept per draft key (store/autoprojectDrafts.ts: in memory,
 *   mirrored to sessionStorage): the composer is seeded from it on mount
 *   (and remounted on a draft key change) and writes every change back, so
 *   switching AutoProjects and coming back keeps what was typed. Attachments are
 *   not kept.
 *
 * Send builds an AutoProjectComposerSubmission and hands it to `onSubmit`; the host
 * creates what it needs and calls startAutoProjectRunFromComposer. The composer
 * clears its text and attachments as Send is pressed, which drops the kept
 * draft too; the host shows the error of a failed start, and the AutoProject page
 * puts the text back into the kept draft.
 *
 * Lock states: `busy` (a submit is in flight) and `disabled` (e.g. a run
 * is working) both lock the input; with `disabled` and `onStop` the Send
 * button becomes Stop. `placeholder` replaces the default input text.
 */

import { useCallback, useEffect, useRef } from 'react';
import type { ComposerAttachmentRef } from '../../api/types';
import { isModelDisallowedFor, type ModelVisibility } from '../../constants/models';
import { useConversationModels } from '../../contexts/ConversationModelsContext';
import { useConversationSkills } from '../../contexts/ConversationSkillsContext';
import { getAutoProjectDraft, setAutoProjectDraft } from '../../store/autoprojectDrafts';
import { Composer } from '../Composer';
import type { AutoProjectComposerSubmission } from './autoprojectComposerSend';

export interface AutoProjectComposerProps {
  /**
   * The draft key (AUTOPROJECT_DRAFT_KEY, or autoprojectDraftKey(autoprojectId)
   * on an AutoProject's page).
   */
  draftKey: string;
  onSubmit: (submission: AutoProjectComposerSubmission) => void;
  /** The runs started here are public (internet access, no internal data). */
  isPublic?: boolean;
  /** A submit is in flight: the input is locked, no Stop. */
  busy?: boolean;
  /** The input is locked for another reason; Stop shows when `onStop` is given. */
  disabled?: boolean;
  /** Called by the Stop button, shown only while `disabled`. */
  onStop?: () => void;
  /** Replaces the default input placeholder. */
  placeholder?: string;
  /** Seed for the model pick (e.g. the AutoProject's model); else the user's last-used model. */
  initialModel?: string | null;
  /** Thinking level seeded with `initialModel`. */
  initialThinkingEffort?: string | null;
  /** A model / thinking level the user picked in the selector (after the draft pick is applied). */
  onModelChange?: (model: string, thinkingEffort: string | null) => void;
}

export function AutoProjectComposer({
  draftKey,
  onSubmit,
  isPublic = false,
  busy = false,
  disabled = false,
  onStop,
  placeholder,
  initialModel = null,
  initialThinkingEffort = null,
  onModelChange,
}: AutoProjectComposerProps) {
  const {
    getModelForConversation,
    getThinkingEffortForConversation,
    setDraftModelForConversation,
    refreshDefaultModel,
  } = useConversationModels();
  const {
    getQueuedSkillsForConversation,
    getLoadedSkillsForConversation,
    setLoadedSkillsForConversation,
  } = useConversationSkills();

  const visibility: ModelVisibility = isPublic ? 'public' : 'private';

  // The model the user picked in the selector, while it is the one shown;
  // null while a seed is.
  const pickRef = useRef<{ draftKey: string; model: string } | null>(null);

  // Seed the draft's model on mount and whenever the draft key or the mode
  // changes, unless the user's pick is allowed there: the given model, else
  // the freshly-read last-used model for the mode. A pick made meanwhile is
  // a new object, so the late response leaves it alone.
  useEffect(() => {
    if (pickRef.current?.draftKey !== draftKey) pickRef.current = null;
    const pick = pickRef.current;
    if (pick && !isModelDisallowedFor(pick.model, visibility)) return;
    if (initialModel) {
      pickRef.current = null;
      setDraftModelForConversation(draftKey, initialModel, visibility, initialThinkingEffort);
      return;
    }
    let cancelled = false;
    refreshDefaultModel(visibility).then((resolved) => {
      if (cancelled || pickRef.current !== pick) return;
      pickRef.current = null;
      setDraftModelForConversation(draftKey, resolved.model, visibility, resolved.thinkingEffort);
    });
    return () => {
      cancelled = true;
    };
    // Seeded once per draft key and mode; a later initialModel change must
    // not overwrite the user's pick.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draftKey, visibility]);

  // The composer marks sent skills as loaded on its draft key; a run starts
  // from a fresh context, so drop them again.
  const loadedSkills = getLoadedSkillsForConversation(draftKey);
  useEffect(() => {
    if (loadedSkills.length > 0) setLoadedSkillsForConversation(draftKey, []);
  }, [draftKey, loadedSkills, setLoadedSkillsForConversation]);

  const handleSend = useCallback(
    (
      text: string,
      model: string,
      skillIds?: string[],
      _attachments?: ComposerAttachmentRef[],
      _flags?: string[],
      files?: File[],
      imageFiles?: File[],
      thinkingEffort: string | null = null,
    ) => {
      const queued = skillIds && skillIds.length > 0
        ? skillIds
        : getQueuedSkillsForConversation(draftKey);
      onSubmit({
        text: text.trim(),
        model: model || getModelForConversation(draftKey) || null,
        modelPicked: pickRef.current !== null,
        thinkingEffort: model ? thinkingEffort : getThinkingEffortForConversation(draftKey),
        // A public run loads no skills, whatever was queued before the switch.
        skillIds: isPublic ? [] : queued,
        files: files ?? [],
        imageFiles: imageFiles ?? [],
      });
    },
    [
      draftKey,
      isPublic,
      onSubmit,
      getModelForConversation,
      getThinkingEffortForConversation,
      getQueuedSkillsForConversation,
    ],
  );

  // Only the selector calls this (the seed above goes straight to the
  // context), so the host hears user picks only.
  const handleModelChange = useCallback(
    (model: string, thinkingEffort: string | null) => {
      pickRef.current = { draftKey, model };
      setDraftModelForConversation(draftKey, model, visibility, thinkingEffort);
      onModelChange?.(model, thinkingEffort);
    },
    [draftKey, visibility, onModelChange, setDraftModelForConversation],
  );

  const handleTextChange = useCallback(
    (text: string) => setAutoProjectDraft(draftKey, text),
    [draftKey],
  );

  return (
    <Composer
      // Remount per draft key so each key's kept text seeds its own input.
      key={draftKey}
      conversationId={draftKey}
      initialText={getAutoProjectDraft(draftKey)}
      onTextChange={handleTextChange}
      onSend={handleSend}
      onStop={disabled ? onStop : undefined}
      isFirstMessage
      isStreaming={busy || disabled}
      skipSendLocks
      deferImageUpload
      hideFlags
      isPublicProject={isPublic}
      publicNoun="AutoProject"
      placeholder={placeholder}
      onModelChange={handleModelChange}
    />
  );
}
