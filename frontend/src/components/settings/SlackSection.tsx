import { useState, useEffect, useCallback } from 'react';
import { fetchSettings, updateSettings } from '../../api/client';
import {
  getSelectableModels, getModelDisplayName, isRetiredModel, resolveEffectiveModel,
} from '../../constants/models';
import { useSaveStatus } from '../../hooks/useSaveStatus';
import { SettingsSaveGutter } from './SettingsSaveGutter';
import './SlackSection.css';

// Mirrors MIN/MAX_INTERVAL_MINUTES in chat/slack_notifier.py.
const MIN_NOTIFY_INTERVAL_MINUTES = 5;
const MAX_NOTIFY_INTERVAL_MINUTES = 1440;
const DEFAULT_NOTIFY_INTERVAL_MINUTES = 60;

interface SlackBaseline {
  model: string;
  notifyEnabled: boolean;
  notifyInterval: string;
}

export function SlackSection() {
  const [model, setModel] = useState<string>('');
  const [notifyEnabled, setNotifyEnabled] = useState(true);
  const [notifyInterval, setNotifyInterval] = useState<string>(
    String(DEFAULT_NOTIFY_INTERVAL_MINUTES)
  );
  const [saved, setSaved] = useState<SlackBaseline | null>(null);
  const [loading, setLoading] = useState(true);
  const { saveStatus, saveError, runSave, resetSaveStatus } = useSaveStatus();

  useEffect(() => {
    const load = async () => {
      setLoading(true);
      try {
        const response = await fetchSettings();
        const storedModel = response.settings.slack_default_model ?? '';
        const loadedModel = storedModel ? resolveEffectiveModel(storedModel) : '';
        // Absent/null means enabled; false is the only stored off state.
        const loadedNotifyEnabled =
          response.settings.slack_pending_notifications_enabled !== false;
        const loadedNotifyInterval = String(
          response.settings.slack_pending_notification_interval_minutes ??
            DEFAULT_NOTIFY_INTERVAL_MINUTES
        );
        setModel(loadedModel);
        setNotifyEnabled(loadedNotifyEnabled);
        setNotifyInterval(loadedNotifyInterval);
        setSaved({
          model: loadedModel,
          notifyEnabled: loadedNotifyEnabled,
          notifyInterval: loadedNotifyInterval,
        });
      } catch (error) {
        console.error('Failed to load settings:', error);
      } finally {
        setLoading(false);
      }
    };
    load();
  }, []);

  const parsedInterval = parseInt(notifyInterval, 10);
  const intervalValid =
    Number.isFinite(parsedInterval) &&
    parsedInterval >= MIN_NOTIFY_INTERVAL_MINUTES &&
    parsedInterval <= MAX_NOTIFY_INTERVAL_MINUTES;

  const dirty =
    saved !== null &&
    (model !== saved.model ||
      notifyEnabled !== saved.notifyEnabled ||
      notifyInterval !== saved.notifyInterval);

  const handleDiscard = useCallback(() => {
    if (!saved) return;
    setModel(saved.model);
    setNotifyEnabled(saved.notifyEnabled);
    setNotifyInterval(saved.notifyInterval);
    resetSaveStatus();
  }, [saved, resetSaveStatus]);

  const handleSave = useCallback(async () => {
    await runSave(async () => {
      // Backend treats an empty string as "clear" (stored as NULL). Sending
      // null would be silently dropped by the exclude_none filter in the
      // settings update handler. The interval uses 0 as its "clear" value;
      // the server default is sent as 0 so a later default change applies.
      const effectiveInterval = intervalValid
        ? parsedInterval
        : DEFAULT_NOTIFY_INTERVAL_MINUTES;
      await updateSettings({
        slack_default_model: model,
        slack_pending_notifications_enabled: notifyEnabled,
        slack_pending_notification_interval_minutes:
          effectiveInterval === DEFAULT_NOTIFY_INTERVAL_MINUTES ? 0 : effectiveInterval,
      });
      const normalizedInterval = String(effectiveInterval);
      setNotifyInterval(normalizedInterval);
      setSaved({
        model,
        notifyEnabled,
        notifyInterval: normalizedInterval,
      });
    }, 'Failed to save Slack settings:');
  }, [model, notifyEnabled, intervalValid, parsedInterval, runSave]);

  return (
    <div className="settings-section">
      <h3>Slack</h3>
      <p className="settings-description">
        Choose which model Quest uses when it starts a new conversation from a Slack DM.
        Leave as "Server default" to use the server's configured model.
      </p>
      {loading ? (
        <div className="settings-loading">Loading...</div>
      ) : (
        <>
          <div className="slack-settings-row">
            <label htmlFor="slack-default-model" className="slack-settings-label">
              Default model for Slack DMs
            </label>
            <select
              id="slack-default-model"
              className="slack-settings-select"
              value={model}
              onChange={(e) => setModel(e.target.value)}
            >
              <option value="">Server default</option>
              {/* Keep a stored deprecated/retired model visible so saving other
                  settings doesn't silently switch it. */}
              {model && !getSelectableModels().some((m) => m.id === model) && (
                <option value={model}>
                  {getModelDisplayName(model)} ({isRetiredModel(model) ? 'retired' : 'deprecated'})
                </option>
              )}
              {getSelectableModels().map((m) => (
                <option key={m.id} value={m.id}>{m.name}</option>
              ))}
            </select>
          </div>
          <div className="slack-settings-row">
            <label className="slack-settings-checkbox-label">
              <input
                type="checkbox"
                checked={notifyEnabled}
                onChange={(e) => setNotifyEnabled(e.target.checked)}
              />
              Remind me on Slack about my inbox and unread conversations
            </label>
            <p className="slack-settings-hint">
              While you have requests waiting for approval, suggested memories
              to review or unread conversations, Quest sends you a Slack DM at
              most once per interval.
            </p>
          </div>
          <div className="slack-settings-row">
            <label htmlFor="slack-notify-interval" className="slack-settings-label">
              Reminder interval (minutes)
            </label>
            <input
              id="slack-notify-interval"
              type="number"
              className="slack-settings-number"
              min={MIN_NOTIFY_INTERVAL_MINUTES}
              max={MAX_NOTIFY_INTERVAL_MINUTES}
              value={notifyInterval}
              disabled={!notifyEnabled}
              onChange={(e) => setNotifyInterval(e.target.value)}
            />
            {notifyEnabled && !intervalValid && (
              <p className="slack-settings-hint slack-settings-hint-error">
                Enter a value between {MIN_NOTIFY_INTERVAL_MINUTES} and{' '}
                {MAX_NOTIFY_INTERVAL_MINUTES} minutes.
              </p>
            )}
          </div>
          <SettingsSaveGutter
            dirty={dirty}
            saveStatus={saveStatus}
            saveError={saveError}
            saveDisabled={notifyEnabled && !intervalValid}
            onSave={handleSave}
            onDiscard={handleDiscard}
          />
        </>
      )}
    </div>
  );
}
