BEGIN IMMEDIATE;

-- codex-cli 0.154.0 exposes the ChatGPT authentication source and the thread
-- model provider as separate protocol fields.  ``account/read.account.type``
-- remains ``chatgpt``; ``thread/read.thread.modelProvider`` is ``openai``.
-- Existing reviewer rows were verified by comparing the latter field with the
-- former value, so make them honestly unproven and let CodexMerger re-read the
-- exact native task before restoring the model/provider proof.  Project-team
-- rows are identity mirrors rather than proofs and can adopt the corrected
-- protocol value directly.
UPDATE reviewer_channels
SET model = NULL,
    provider = NULL,
    model_verified_at = NULL,
    updated_at = CURRENT_TIMESTAMP
WHERE provider = 'chatgpt';

UPDATE project_teams
SET sol_provider = 'openai',
    updated_at = CURRENT_TIMESTAMP
WHERE sol_provider = 'chatgpt';

INSERT INTO schema_migrations(version, applied_at)
VALUES (102, CURRENT_TIMESTAMP);

COMMIT;
