import type { SaveStatus } from './SaveActions';
import './SettingsSaveGutter.css';

export interface SettingsSaveGutterProps {
  /** Whether the form has unsaved edits compared to the loaded/saved baseline. */
  dirty: boolean;
  saveStatus: SaveStatus;
  saveError?: string;
  /** Disable Save even while dirty (e.g. validation error). */
  saveDisabled?: boolean;
  onSave: () => void;
  onDiscard: () => void;
}

/**
 * Floating bottom gutter for settings pages that save explicitly.
 *
 * Sticks to the bottom edge of the scrolling settings pane (and anchors to the
 * bottom of short panes via the flex spacer above it) so Save and Discard stay
 * visible at the bottom right regardless of scroll position.
 */
export function SettingsSaveGutter({
  dirty,
  saveStatus,
  saveError = '',
  saveDisabled = false,
  onSave,
  onDiscard,
}: SettingsSaveGutterProps) {
  const isSaving = saveStatus === 'saving';

  return (
    <>
      <div className="settings-save-gutter-spacer" aria-hidden="true" />
      <div
        className={`settings-save-gutter${dirty ? ' is-dirty' : ''}`}
        role="region"
        aria-label="Save changes"
      >
        <div className="settings-save-gutter-status" aria-live="polite">
          {saveStatus === 'error' ? (
            <span className="settings-save-status error" role="alert">
              {saveError || 'Failed to save'}
            </span>
          ) : saveStatus === 'saved' && !dirty ? (
            <span className="settings-save-status saved">Saved</span>
          ) : dirty ? (
            <span className="settings-save-gutter-unsaved">
              <span className="settings-save-gutter-dot" aria-hidden="true" />
              Unsaved changes
            </span>
          ) : null}
        </div>
        <div className="settings-save-gutter-actions">
          <button
            type="button"
            className="settings-discard-button"
            onClick={onDiscard}
            disabled={!dirty || isSaving}
          >
            Discard
          </button>
          <button
            type="button"
            className="settings-save-button"
            onClick={onSave}
            disabled={!dirty || saveDisabled || isSaving}
          >
            {isSaving ? 'Saving...' : 'Save'}
          </button>
        </div>
      </div>
    </>
  );
}
