BEGIN IMMEDIATE;
-- INFRA-381: durable per-candidate GitHub pull-request publication
-- journal.
--
-- Genuine gap this closes (lead diagnosis, section 3): candidate submit
-- never creates or verifies a GitHub pull request at the exact candidate
-- head; publication was delegated to the Codex Merger by prompt text
-- only (``prompts/codex-merger.md``), with no durable intent, identity
-- binding, retry, or truthful pending state. A source-cleared candidate
-- could reach ``submit_review`` and refuse there with zero recorded
-- reason for why publication never happened. This table is the durable
-- journal ``PullPublicationJournal`` (``github.py``) proves every claim,
-- attempt, completion and release against, mirroring
-- ``github_merge_effects``/``MergeEffectJournal`` (0005) field-for-field
-- wherever the two share a concept -- one durable row per canonical
-- publication candidate, one live execution claim per row, and a
-- compare-and-set token fencing every write -- so a later slice's
-- ``PullRequestPublisher`` (INFRA-381 S2) can compose it exactly as
-- ``GitHubClient.merge`` already composes the merge journal.
--
-- Identity is ``(project_key, repository, head_ref, head_sha)`` --
-- deliberately NOT keyed on ``pr_number`` (unlike the merge journal,
-- which always has a number to key on): publication starts before any
-- pull request exists, so the durable identity is the exact immutable
-- candidate head itself. A fresh commit on the same branch (a new
-- ``head_sha``) is a DIFFERENT publication candidate and gets its own
-- row -- the prior row is retained as history, never overwritten or
-- deleted, exactly as ``github_merge_effects`` retains one row per
-- exact merge candidate. ``publication_id`` is a separate synthetic
-- primary key (lower hex, minted by ``PullPublicationJournal.claim`` on
-- first insert) rather than the natural key itself, so every write
-- method below (``mark_attempted``/``complete``/``release``/
-- ``record_awaiting_integration_binding``) can address one exact row
-- with a short, stable id the way ``github_merge_effects.effect_id``
-- does, without repeating all four identity columns on every call.
CREATE TABLE IF NOT EXISTS candidate_pull_requests (
    -- Synthetic row identity -- lower hex, minted once per fresh
    -- ``(project_key, repository, head_ref, head_sha)`` and stable for
    -- that row's whole lifetime, including every terminal state below.
    publication_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    repository TEXT NOT NULL,
    head_ref TEXT NOT NULL,
    -- The exact immutable candidate head this row publishes. Part of
    -- the natural key: a new commit on the same branch is a new row,
    -- never an update of this one.
    head_sha TEXT NOT NULL,
    -- The integration branch the pull request targets. Not part of the
    -- natural key (the same head is never legitimately proposed at two
    -- different bases at once in normal submission), but persisted so a
    -- reader never has to re-derive it from ``request_json``.
    base_ref TEXT NOT NULL,
    -- The event id (``events.event_id``) that first drove this
    -- publication attempt (``emission.py`` ``emit``'s own event, or the
    -- freshest re-emission that adopted this row) -- an audit trail
    -- back to the originating submission, never re-derived from
    -- ``request_json``.
    first_event_id TEXT NOT NULL,
    -- 'pending'                      -- claimed, not yet attempted; the
    --                                   default reclaimable pre-send
    --                                   state, exactly like
    --                                   ``github_merge_effects``'s own
    --                                   'pending'. ``release`` also
    --                                   returns a row here with a
    --                                   concrete ``reason`` recorded, so
    --                                   a retryable publication error
    --                                   never masquerades as a false
    --                                   completed submission.
    -- 'attempted'                    -- the durable fence at the
    --                                   external POST boundary
    --                                   (``mark_attempted``): from here
    --                                   on no lease expiry grants a
    --                                   fresh claim to this row: a
    --                                   caller MUST reconcile via
    --                                   ``GitHubClient.
    --                                   discover_pull_request`` before
    --                                   any further write, so a lost
    --                                   response can never cause a
    --                                   second POST.
    -- 'published'                    -- ``complete`` recorded the
    --                                   confirmed pull request
    --                                   (``pr_number``/``response_json``
    --                                   populated); a later ``claim`` for
    --                                   the identical identity adopts
    --                                   this row and mutates nothing.
    -- 'awaiting_integration_binding' -- ``record_awaiting_integration_
    --                                   binding``: this candidate is a
    --                                   stack member of the sole open
    --                                   aggregate/repair-custody pull
    --                                   request (INFRA-372/375) and
    --                                   needs no pull request of its
    --                                   own; ``pr_number`` stays NULL.
    -- 'refused'                      -- reserved for a later slice's
    --                                   permanent (non-retryable)
    --                                   disposition of this exact
    --                                   identity (for example an
    --                                   irreconcilable head/base
    --                                   conflict discovered on GitHub);
    --                                   no method in this journal
    --                                   writes it yet, mirroring how
    --                                   0116 reserved
    --                                   ``ci_repair_custody``'s
    --                                   ``'finalizing'`` state ahead of
    --                                   the slice that uses it.
    state TEXT NOT NULL CHECK (
        state IN (
            'pending', 'attempted', 'published',
            'awaiting_integration_binding', 'refused'
        )
    ),
    -- The confirmed pull-request number once ``complete`` records it;
    -- NULL for every other state, including
    -- 'awaiting_integration_binding' (no own pull request exists).
    pr_number INTEGER,
    -- The concrete, sanitized reason the row is not (yet) published --
    -- written by ``release`` and ``record_awaiting_integration_binding``
    -- only; NULL while 'pending' with no prior attempt, and NULL once
    -- 'published'.
    reason TEXT,
    -- The single live execution claim, exactly as
    -- ``github_merge_effects.claim_token``/``claim_expires_at``: a
    -- competing claim to the SAME row while a live token is held
    -- refuses closed with zero writes; an expired pre-send ``'pending'``
    -- lease may be reclaimed once (crash/restart recovery). Cleared on
    -- every terminal write (``complete``, ``release``,
    -- ``record_awaiting_integration_binding``).
    claim_token TEXT,
    claim_expires_at TEXT,
    -- The complete immutable request this row was claimed under (the
    -- exact create-pull-request binding: head/base/title/body), and the
    -- exact confirmed GitHub response once published -- both persisted
    -- verbatim JSON, exactly as ``github_merge_effects`` persists
    -- ``request_json``/``response_json``, so a replay can prove the
    -- identical binding rather than trusting a caller's say-so.
    request_json TEXT NOT NULL,
    response_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (publication_id),
    UNIQUE (project_key, repository, head_ref, head_sha)
);

-- Every reader that resolves "is there a live or resolved publication
-- for this project" (a delivery re-tick deciding whether to re-attempt,
-- a reporting query) filters on this prefix.
CREATE INDEX IF NOT EXISTS candidate_pull_requests_project_state_idx
    ON candidate_pull_requests(project_key, state);

INSERT INTO schema_migrations(version, applied_at) VALUES (120, CURRENT_TIMESTAMP);
COMMIT;
