-- coord schema v1
-- Canonical coordination state. Lives in the AgentDB SQLite file.

PRAGMA journal_mode = WAL;

-- Mirror of AgentDB documents table (created only if absent; never alters existing).
CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY,
  domain TEXT,
  content TEXT,
  metadata TEXT,
  embedding BLOB,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS coord_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS coord_agents (
    agent_id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    app TEXT NOT NULL,
    session_id TEXT,
    label TEXT,
    role TEXT,
    capabilities TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'online',
    pid INTEGER,
    host TEXT,
    registered_at TEXT NOT NULL,
    last_seen REAL NOT NULL,
    inbox_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS coord_tasks (
    task_id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT,
    status TEXT NOT NULL DEFAULT 'todo',
    owner TEXT,
    required_role TEXT,
    priority INTEGER NOT NULL DEFAULT 5,
    risk TEXT NOT NULL DEFAULT 'normal',
    lease_until REAL,
    version INTEGER NOT NULL DEFAULT 1,
    depends_on TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS coord_workspaces (
    id TEXT PRIMARY KEY,
    coordinator TEXT NOT NULL,
    coordinator_directory TEXT,
    request_key TEXT NOT NULL,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    directory TEXT NOT NULL UNIQUE,
    git_dir TEXT NOT NULL,
    branch TEXT NOT NULL,
    base TEXT NOT NULL,
    base_commit TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (coordinator, request_key)
);

CREATE UNIQUE INDEX IF NOT EXISTS coord_workspace_name
    ON coord_workspaces(coordinator, git_dir, name_key) WHERE status <> 'removed';

CREATE TABLE IF NOT EXISTS coord_integration_queues (
    workspace_id TEXT PRIMARY KEY REFERENCES coord_workspaces(id),
    items TEXT NOT NULL,
    head TEXT NOT NULL,
    state TEXT NOT NULL,
    position INTEGER NOT NULL,
    error TEXT
);

CREATE TABLE IF NOT EXISTS coord_workspace_create_requests (
    coordinator TEXT NOT NULL,
    request_key TEXT NOT NULL,
    workspace_id TEXT NOT NULL REFERENCES coord_workspaces(id),
    PRIMARY KEY (coordinator, request_key)
);

CREATE TABLE IF NOT EXISTS coord_workflow_tasks (
    id TEXT PRIMARY KEY,
    request_key TEXT NOT NULL UNIQUE,
    coordinator TEXT NOT NULL,
    requester TEXT NOT NULL,
    coordinator_directory TEXT NOT NULL,
    parent_id TEXT REFERENCES coord_workflow_tasks(id),
    workspace_id TEXT REFERENCES coord_workspaces(id),
    role TEXT NOT NULL,
    title TEXT NOT NULL,
    brief TEXT NOT NULL,
    repository TEXT NOT NULL,
    directory TEXT NOT NULL,
    git_dir TEXT NOT NULL,
    branch TEXT NOT NULL,
    base TEXT NOT NULL,
    base_commit TEXT,
    managed INTEGER NOT NULL,
    writable INTEGER NOT NULL,
    status TEXT NOT NULL,
    session_id TEXT UNIQUE,
    initial_sent INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1,
    report TEXT,
    error TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS coord_workflow_directory ON coord_workflow_tasks(coordinator_directory, status);
CREATE INDEX IF NOT EXISTS coord_workflow_parent ON coord_workflow_tasks(parent_id);

CREATE TABLE IF NOT EXISTS coord_resource_artifacts (
    task_id TEXT PRIMARY KEY REFERENCES coord_workflow_tasks(id),
    directory TEXT NOT NULL UNIQUE,
    root TEXT NOT NULL,
    cleaned INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS coord_resource_cleanup (
    allocation_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    attempted_at REAL NOT NULL,
    outcome TEXT NOT NULL,
    detail TEXT,
    artifact_bytes INTEGER,
    PRIMARY KEY (allocation_id, kind)
);

CREATE TABLE IF NOT EXISTS coord_experience_publications (
    task_id TEXT PRIMARY KEY REFERENCES coord_workflow_tasks(id)
);

CREATE TABLE IF NOT EXISTS coord_experience_trials (
    task_id TEXT PRIMARY KEY REFERENCES coord_workflow_tasks(id),
    budget_limits TEXT NOT NULL,
    delivered_at TEXT
);

CREATE TABLE IF NOT EXISTS coord_workflow_acceptance (
    task_id TEXT PRIMARY KEY REFERENCES coord_workflow_tasks(id),
    checks TEXT NOT NULL,
    require_independent_review INTEGER NOT NULL,
    max_acceptance_returns INTEGER NOT NULL,
    automatic_returns INTEGER NOT NULL DEFAULT 0,
    auto_accept INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS coord_workflow_acceptance_results (
    task_id TEXT NOT NULL REFERENCES coord_workflow_tasks(id),
    revision INTEGER NOT NULL,
    request_key TEXT,
    report TEXT NOT NULL,
    outcome TEXT NOT NULL,
    review_task_id TEXT REFERENCES coord_workflow_tasks(id),
    PRIMARY KEY (task_id, revision),
    UNIQUE (task_id, request_key)
);

CREATE TABLE IF NOT EXISTS coord_workflow_dependencies (
    task_id TEXT NOT NULL REFERENCES coord_workflow_tasks(id),
    dependency_id TEXT NOT NULL REFERENCES coord_workflow_tasks(id),
    PRIMARY KEY (task_id, dependency_id),
    CHECK (task_id <> dependency_id)
);

CREATE INDEX IF NOT EXISTS coord_workflow_dependency ON coord_workflow_dependencies(dependency_id);

CREATE TABLE IF NOT EXISTS coord_workflow_checkpoints (
    task_id TEXT NOT NULL REFERENCES coord_workflow_tasks(id),
    request_key TEXT NOT NULL,
    revision INTEGER NOT NULL,
    progress TEXT NOT NULL,
    next_step TEXT NOT NULL,
    saved_at TEXT NOT NULL,
    PRIMARY KEY (task_id, request_key)
);

CREATE INDEX IF NOT EXISTS coord_workflow_checkpoint_task ON coord_workflow_checkpoints(task_id);

CREATE TABLE IF NOT EXISTS coord_pending_handoffs (
    task_id TEXT PRIMARY KEY REFERENCES coord_workflow_tasks(id),
    revision INTEGER NOT NULL,
    session_id TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS coord_workflow_recovery (
    task_id TEXT PRIMARY KEY REFERENCES coord_workflow_tasks(id),
    session_generation INTEGER NOT NULL DEFAULT 1,
    replaced_session TEXT,
    checkpoint_revision INTEGER,
    revision_text TEXT,
    revision_notice TEXT
);

CREATE TABLE IF NOT EXISTS coord_workflow_messages (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES coord_workflow_tasks(id),
    recipient TEXT NOT NULL,
    text TEXT NOT NULL,
    retry_after REAL NOT NULL DEFAULT 0,
    delivered INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS coord_workflow_direct_messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    request_key TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES coord_workflow_tasks(id),
    coordinator TEXT NOT NULL,
    git_dir TEXT NOT NULL,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    from_address TEXT NOT NULL,
    to_address TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'delivered', 'discarded')),
    retry_after REAL NOT NULL DEFAULT 0,
    UNIQUE(sender, request_key)
);

CREATE INDEX IF NOT EXISTS coord_workflow_direct_scope
    ON coord_workflow_direct_messages(coordinator, git_dir, seq);
CREATE INDEX IF NOT EXISTS coord_workflow_direct_pending
    ON coord_workflow_direct_messages(seq) WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS coord_workflow_direct_recipient
    ON coord_workflow_direct_messages(recipient) WHERE state = 'pending';

CREATE TABLE IF NOT EXISTS coord_messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    workspace TEXT NOT NULL,
    thread_id TEXT,
    from_agent TEXT NOT NULL,
    to_agent TEXT,
    kind TEXT NOT NULL DEFAULT 'notify',
    priority INTEGER NOT NULL DEFAULT 5,
    summary TEXT NOT NULL,
    body TEXT,
    requires_ack INTEGER NOT NULL DEFAULT 0,
    hop_count INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL,
    expires_at REAL
);

CREATE TABLE IF NOT EXISTS coord_deliveries (
    message_seq INTEGER NOT NULL,
    agent_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    delivered_at REAL,
    acked_at REAL,
    PRIMARY KEY (message_seq, agent_id)
);

CREATE TABLE IF NOT EXISTS coord_locks (
    workspace TEXT NOT NULL,
    resource TEXT NOT NULL,
    owner TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    reason TEXT,
    acquired_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (workspace, resource)
);

CREATE TABLE IF NOT EXISTS coord_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    workspace TEXT NOT NULL,
    type TEXT NOT NULL,
    actor TEXT,
    subject TEXT,
    payload TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS coord_approvals (
    approval_id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    action TEXT NOT NULL,
    risk TEXT NOT NULL,
    details TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    decided_by TEXT,
    decided_at REAL,
    nonce TEXT NOT NULL,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_coord_agents_workspace ON coord_agents(workspace, status);
CREATE INDEX IF NOT EXISTS idx_coord_tasks_workspace ON coord_tasks(workspace, status);
CREATE INDEX IF NOT EXISTS idx_coord_tasks_owner ON coord_tasks(owner, status);
CREATE INDEX IF NOT EXISTS idx_coord_messages_workspace_seq ON coord_messages(workspace, seq);
CREATE INDEX IF NOT EXISTS idx_coord_messages_to ON coord_messages(to_agent, seq);
CREATE INDEX IF NOT EXISTS idx_coord_deliveries_agent ON coord_deliveries(agent_id, state);
CREATE INDEX IF NOT EXISTS idx_coord_events_workspace_seq ON coord_events(workspace, seq);
CREATE INDEX IF NOT EXISTS idx_coord_approvals_workspace ON coord_approvals(workspace, status);
CREATE INDEX IF NOT EXISTS idx_coord_locks_expires ON coord_locks(expires_at);

CREATE TABLE IF NOT EXISTS coord_scheduling_policies (
    coordinator TEXT NOT NULL,
    coordinator_directory TEXT NOT NULL,
    max_parallel INTEGER CHECK (max_parallel >= 1),
    max_depth INTEGER CHECK (max_depth >= 0),
    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    PRIMARY KEY (coordinator, coordinator_directory)
);

CREATE TABLE IF NOT EXISTS coord_task_scheduling (
    task_id TEXT PRIMARY KEY REFERENCES coord_workflow_tasks(id) ON DELETE CASCADE,
    priority INTEGER NOT NULL DEFAULT 0 CHECK (priority BETWEEN -10 AND 10),
    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    awaiting_slot INTEGER NOT NULL DEFAULT 0 CHECK (awaiting_slot IN (0, 1)),
    bypasses INTEGER NOT NULL DEFAULT 0 CHECK (bypasses >= 0)
);

CREATE TABLE IF NOT EXISTS coord_budget_limits (
    coordinator TEXT NOT NULL,
    origin TEXT NOT NULL,
    tokens INTEGER,
    cost_usd REAL,
    active_ms INTEGER,
    PRIMARY KEY (coordinator, origin)
);

CREATE TABLE IF NOT EXISTS coord_budget_sessions (
    session_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES coord_workflow_tasks(id),
    sampled_at INTEGER,
    unavailable INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    model TEXT,
    mixed_model INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS coord_budget_task ON coord_budget_sessions(task_id);

CREATE TABLE IF NOT EXISTS coord_budget_executions (
    session_id TEXT NOT NULL REFERENCES coord_budget_sessions(session_id),
    started_at INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    finished INTEGER NOT NULL,
    PRIMARY KEY (session_id, started_at)
);

CREATE TABLE IF NOT EXISTS coord_decisions (
    id TEXT PRIMARY KEY,
    project_directory TEXT NOT NULL,
    decision_key TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    components TEXT NOT NULL,
    replaces TEXT NOT NULL,
    reviewed_conflicts TEXT NOT NULL,
    review_note TEXT,
    coordinator TEXT NOT NULL,
    request_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    superseded_by TEXT REFERENCES coord_decisions(id) DEFERRABLE INITIALLY DEFERRED,
    UNIQUE (project_directory, request_key)
);

CREATE UNIQUE INDEX IF NOT EXISTS coord_decisions_active_key
ON coord_decisions(project_directory, decision_key) WHERE superseded_by IS NULL;

CREATE TABLE IF NOT EXISTS coord_workflow_activity (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES coord_workflow_tasks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    status TEXT,
    previous_status TEXT,
    revision INTEGER NOT NULL,
    reference INTEGER,
    created_at TEXT NOT NULL DEFAULT (STRFTIME('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS coord_workflow_activity_task
    ON coord_workflow_activity(task_id, kind, reference);

CREATE TRIGGER IF NOT EXISTS coord_workflow_activity_create
AFTER INSERT ON coord_workflow_tasks
BEGIN
    INSERT INTO coord_workflow_activity (task_id, kind, status, revision)
    VALUES (NEW.id, 'created', NEW.status, NEW.revision);
END;

CREATE TRIGGER IF NOT EXISTS coord_workflow_activity_status
AFTER UPDATE OF status, revision ON coord_workflow_tasks
WHEN OLD.status <> NEW.status OR OLD.revision <> NEW.revision
BEGIN
    INSERT INTO coord_workflow_activity (task_id, kind, status, previous_status, revision)
    VALUES (NEW.id, CASE
        WHEN NEW.status = 'accepted' THEN 'accepted'
        WHEN NEW.status = 'cancelled' THEN 'cancelled'
        WHEN NEW.revision > OLD.revision AND OLD.status = 'failed' THEN 'retried'
        WHEN NEW.revision > OLD.revision AND NEW.status IN ('running', 'start') THEN 'revised'
        ELSE 'status'
    END, NEW.status, OLD.status, NEW.revision);
END;

CREATE TRIGGER IF NOT EXISTS coord_workflow_activity_checkpoint
AFTER INSERT ON coord_workflow_checkpoints
BEGIN
    INSERT INTO coord_workflow_activity (task_id, kind, revision, reference)
    VALUES (NEW.task_id, 'checkpoint', NEW.revision, NEW.rowid);
END;

CREATE TRIGGER IF NOT EXISTS coord_workflow_activity_acceptance
AFTER INSERT ON coord_workflow_acceptance_results
BEGIN
    INSERT INTO coord_workflow_activity (task_id, kind, revision, reference)
    VALUES (NEW.task_id, 'acceptance_check', NEW.revision, NEW.rowid);
END;

-- schema v9: dynamic Coord roles and desktop configuration
CREATE TABLE IF NOT EXISTS coord_roles (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'worker',
    writable INTEGER NOT NULL DEFAULT 0,
    reviewer INTEGER NOT NULL DEFAULT 0,
    builtin INTEGER NOT NULL DEFAULT 0,
    protected INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    archived_at REAL
);

CREATE TABLE IF NOT EXISTS coord_acceptance_defaults (
    role_id TEXT PRIMARY KEY REFERENCES coord_roles(id),
    checks TEXT NOT NULL DEFAULT '[]',
    require_independent_review INTEGER NOT NULL DEFAULT 0,
    max_acceptance_returns INTEGER NOT NULL DEFAULT 1,
    auto_accept INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS coord_task_templates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    acceptance TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS coord_project_rules (
    project_directory TEXT PRIMARY KEY,
    rules TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    updated_by TEXT NOT NULL DEFAULT ''
);

INSERT OR IGNORE INTO coord_roles
    (id, label, description, kind, writable, reviewer, builtin, protected, enabled, archived, created_at, updated_at)
VALUES
    ('coord-coordinator', 'Координатор', 'Встроенная роль координатора', 'coordinator', 0, 0, 1, 1, 1, 0, 0, 0),
    ('coord-builder', 'Разработчик', 'Встроенная роль разработчика', 'worker', 1, 0, 1, 1, 1, 0, 0, 0),
    ('coord-reviewer', 'Ревьюер', 'Встроенная роль независимого ревьюера', 'worker', 0, 1, 1, 1, 1, 0, 0, 0),
    ('coord-tester', 'Тестировщик', 'Встроенная роль тестировщика', 'worker', 1, 0, 1, 1, 1, 0, 0, 0),
    ('coord-researcher', 'Исследователь', 'Встроенная роль исследователя', 'worker', 0, 0, 1, 1, 1, 0, 0, 0);
