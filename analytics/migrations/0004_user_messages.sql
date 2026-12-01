-- The user_messages ledger: one row per message a person actually sent
-- (analytics/ledger.py record_user_message): web composer sends (standalone
-- chats, project chats, human follow-ups in routine conversations),
-- AutoProject run prompts, and Slack DMs / thread replies. Automated prompts
-- (scheduled and one-click routine kickoffs, inference API calls, cross-user
-- subagent prompts, system nudges) are never recorded. Ids and discriminators
-- only: message content is never stored.
--
-- Same shape rules as skill_loads and tool_calls: no primary key, no indexes,
-- plain-string discriminators (USER_MESSAGE_CHANNELS / USER_MESSAGE_SOURCES
-- in analytics/ledger.py), ids with no FK so rows outlive what they name,
-- NULL for "not captured".
CREATE TABLE user_messages (
    created_at      TIMESTAMP NOT NULL,   -- UTC
    conversation_id VARCHAR   NOT NULL,
    user_id         INTEGER   NOT NULL,
    channel         VARCHAR   NOT NULL,   -- web / slack / autoproject
    source          VARCHAR   NOT NULL,   -- live / backfill
    project_id      VARCHAR,              -- NULL outside a project conversation
    routine_id      VARCHAR,              -- non-NULL when the user typed a follow-up in a routine conversation
    autoproject_id  VARCHAR               -- non-NULL for an AutoProject run prompt
);
