-- Break out authed_get and authed_post tool calls by the plugin or module that
-- registered the matching endpoint allow-list pattern (e.g. 'gmail', 'github',
-- 'gcp', 'sec_edgar'). NULL for other tools, for unmatched or invalid URLs,
-- and for pre-migration rows until the one-shot tool_calls_authed_service
-- backfill populates them from surviving transcripts.
ALTER TABLE tool_calls ADD COLUMN service VARCHAR;
