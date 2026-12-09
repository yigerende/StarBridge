CREATE TABLE IF NOT EXISTS refunds (
 id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), email TEXT NOT NULL,
 credentials BYTEA NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
 fee BIGINT NOT NULL CHECK(fee >= 0), fee_status TEXT NOT NULL DEFAULT 'frozen',
 message TEXT NOT NULL DEFAULT '申请已保存，等待退款服务接入。',
 provider_reference TEXT NOT NULL DEFAULT '', created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 CHECK(status IN ('queued','processing','verifying','succeeded','attention','banned','failed','cancelled')),
 CHECK(fee_status IN ('frozen','settled','released'))
);
CREATE INDEX IF NOT EXISTS refunds_user_time ON refunds(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS refunds_target_email ON refunds(lower(email));
CREATE UNIQUE INDEX IF NOT EXISTS refunds_active_account ON refunds(user_id,lower(email))
 WHERE status IN ('queued','processing','verifying','attention');
CREATE TABLE IF NOT EXISTS refund_events (
 id BIGSERIAL PRIMARY KEY, refund_id TEXT NOT NULL REFERENCES refunds(id),
 message TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE refund_events ADD COLUMN IF NOT EXISTS internal BOOLEAN NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS refund_idempotency (
 user_id TEXT NOT NULL REFERENCES users(id), key TEXT NOT NULL, request_hash TEXT NOT NULL,
 refund_ids JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(user_id,key)
);
CREATE TABLE IF NOT EXISTS refund_settings (
 id BOOLEAN PRIMARY KEY DEFAULT true CHECK(id), enabled BOOLEAN NOT NULL DEFAULT false,
 max_parallel INT NOT NULL DEFAULT 2 CHECK(max_parallel BETWEEN 1 AND 8),
 login_attempts INT NOT NULL DEFAULT 2 CHECK(login_attempts BETWEEN 1 AND 3),
 retry_seconds INT NOT NULL DEFAULT 30 CHECK(retry_seconds BETWEEN 5 AND 300),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO refund_settings(id) VALUES(true) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS refund_proxies (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, secret BYTEA NOT NULL, enabled BOOLEAN NOT NULL DEFAULT true,
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS refund_mothers (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE, team_id TEXT NOT NULL UNIQUE,
 secret BYTEA NOT NULL, proxy_id TEXT NOT NULL REFERENCES refund_proxies(id),
 seat_type TEXT NOT NULL DEFAULT 'default' CHECK(seat_type IN ('default','prolite')),
 enabled BOOLEAN NOT NULL DEFAULT true, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS vendor TEXT NOT NULL DEFAULT 'other';
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS country TEXT NOT NULL DEFAULT 'PH';
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS session_minutes INTEGER NOT NULL DEFAULT 60;
-- Retired proxies remain private for already assigned orders and their recovery.
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS refund_execution (
 refund_id TEXT PRIMARY KEY REFERENCES refunds(id), mother_id TEXT NOT NULL REFERENCES refund_mothers(id),
 step TEXT NOT NULL DEFAULT 'assigned' CHECK(step IN ('assigned','inviting','invited','login','ready','submitting','accepted','removing','completed','failed')),
 child_user_id TEXT NOT NULL DEFAULT '', accepted_at TIMESTAMPTZ, completed_at TIMESTAMPTZ,
 lease_token TEXT NOT NULL DEFAULT '', lease_until TIMESTAMPTZ,
 released BOOLEAN NOT NULL DEFAULT false, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Each order pins its child endpoint. Network failover creates a new binding;
-- retries, restarts and fallback checks reuse the most recent encrypted one.
CREATE TABLE IF NOT EXISTS refund_child_proxy_sessions (
 refund_id TEXT NOT NULL REFERENCES refunds(id), generation INTEGER NOT NULL,
 proxy_id TEXT NOT NULL REFERENCES refund_proxies(id), endpoint_secret BYTEA NOT NULL,
 vendor TEXT NOT NULL, country TEXT NOT NULL, session_minutes INTEGER NOT NULL,
 session_ref TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 expires_at TIMESTAMPTZ NOT NULL, PRIMARY KEY(refund_id,generation)
);
CREATE UNIQUE INDEX IF NOT EXISTS refund_child_proxy_session_reference
 ON refund_child_proxy_sessions(session_ref) WHERE session_ref<>'';
-- Removing a mother hides configuration without deleting historical execution
-- references or credentials still needed by its reserved task to finish cleanup.
ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;
-- Dispatch history is independent of resource editing and survives restarts.
ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS last_assigned_at TIMESTAMPTZ;
ALTER TABLE refund_mothers DROP CONSTRAINT IF EXISTS refund_mothers_email_key;
ALTER TABLE refund_mothers DROP CONSTRAINT IF EXISTS refund_mothers_team_id_key;
CREATE UNIQUE INDEX IF NOT EXISTS refund_mothers_active_email ON refund_mothers(email) WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS refund_mothers_active_team ON refund_mothers(team_id) WHERE deleted_at IS NULL;
-- Release a verified-clean mother independently of the unresolved service fee.
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS verification_only BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS mother_released_at TIMESTAMPTZ;
CREATE UNIQUE INDEX IF NOT EXISTS refund_execution_mother_reserved ON refund_execution(mother_id) WHERE NOT released AND mother_released_at IS NULL;
DROP INDEX IF EXISTS refund_execution_mother_serial;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS progress_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE refunds ALTER COLUMN message SET DEFAULT '申请已受理';

ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS child_proxy_id TEXT REFERENCES refund_proxies(id);
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS child_proxy_id TEXT REFERENCES refund_proxies(id);
ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS refresh_secret BYTEA;
ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS plan_type TEXT NOT NULL DEFAULT '';
ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS token_expires_at TIMESTAMPTZ;
ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS auth_failed_fingerprint TEXT;
ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS mother_failover JSONB NOT NULL DEFAULT '{"enabled":true,"max_switches":3,"retry_seconds":30}';
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS mother_switch_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS failed_mothers TEXT[] NOT NULL DEFAULT '{}';

ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS check_json JSONB;
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS check_json JSONB;

ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS mother_interval_seconds INTEGER NOT NULL DEFAULT 0 CHECK(mother_interval_seconds BETWEEN 0 AND 86400);
CREATE INDEX IF NOT EXISTS refund_execution_mother_completed ON refund_execution(mother_id,completed_at DESC) WHERE completed_at IS NOT NULL;
ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS recovery JSONB NOT NULL DEFAULT '{"enabled":true,"max_retries":3,"verify_intervals":[30,60,120,300],"cleanup_intervals":[15,30,60],"alert_seconds":600,"cleanup_failed":true}';
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS recovery_mode TEXT NOT NULL DEFAULT '';
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS recovery_started_at TIMESTAMPTZ;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS retry_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS verify_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS cleanup_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS personal_baseline JSONB;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS last_diagnostic JSONB NOT NULL DEFAULT '{}';
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS terminal_code TEXT NOT NULL DEFAULT '' CHECK (terminal_code IN ('','password_verification_failed'));
CREATE INDEX IF NOT EXISTS refund_execution_recovery_due ON refund_execution(next_attempt_at) WHERE NOT released;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS fallback_phase TEXT NOT NULL DEFAULT '';
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS fallback_cycles INTEGER NOT NULL DEFAULT 0;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS fallback_attempts INTEGER NOT NULL DEFAULT 0;
-- A final entitlement check may finish the order, but must never reinvite it.
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS fallback_final BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS completion_basis TEXT NOT NULL DEFAULT '';
UPDATE refund_settings SET recovery=recovery || '{"plan_fallback":{"enabled":true,"max_cycles":2,"max_attempts":3,"retry_seconds":30}}'::jsonb
 WHERE NOT recovery ? 'plan_fallback';
UPDATE refund_settings SET recovery=recovery || '{"verification_http_statuses":[404]}'::jsonb
 WHERE NOT recovery ? 'verification_http_statuses';
CREATE TABLE IF NOT EXISTS refund_execution_diagnostics (
 id BIGSERIAL PRIMARY KEY, refund_id TEXT NOT NULL REFERENCES refunds(id),
 diagnostic JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS refund_execution_diagnostics_request ON refund_execution_diagnostics(refund_id,id);
CREATE INDEX IF NOT EXISTS refund_events_public_time ON refund_events(refund_id,created_at) WHERE NOT internal;
CREATE INDEX IF NOT EXISTS refund_events_internal_order ON refund_events(refund_id,id) WHERE internal;


ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS accepting boolean NOT NULL DEFAULT false;
ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS service_fee bigint NOT NULL DEFAULT 10000 CHECK(service_fee BETWEEN 0 AND 10000000);
ALTER TABLE ledger ADD COLUMN IF NOT EXISTS refund_order_id text REFERENCES refunds(id);
CREATE UNIQUE INDEX IF NOT EXISTS refund_settle_once ON ledger(refund_order_id) WHERE business='refund' AND kind='charge';
CREATE INDEX IF NOT EXISTS ledger_activity_order ON ledger(user_id,business,(COALESCE(order_id,registration_order_id,refund_order_id)));

-- Child proxy failover is scheduler state; the protocol keeps its original steps.
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS target TEXT NOT NULL DEFAULT 'both' CHECK(target IN ('both','mother','child'));
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS failure_until TIMESTAMPTZ;
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS failure_at TIMESTAMPTZ;
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS failure_code TEXT NOT NULL DEFAULT '';
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS probe_until TIMESTAMPTZ;
ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS child_proxy_backups TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS child_proxy_cooldown_seconds INTEGER NOT NULL DEFAULT 300 CHECK(child_proxy_cooldown_seconds BETWEEN 30 AND 3600);
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS child_proxy_switch_pending BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE refund_execution ADD COLUMN IF NOT EXISTS child_proxy_switches INTEGER NOT NULL DEFAULT 0;

-- Resource recovery survives order settlement; it never writes wallet entries.
ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS query_personal_plan BOOLEAN NOT NULL DEFAULT true;
ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS resource_recovery JSONB NOT NULL DEFAULT '{"failure_limit":3,"cooldown_seconds":300,"watch_seconds":60,"retry_seconds":30,"slow_retry_seconds":300,"fast_attempts":3,"login_failure_limit":3,"login_window_seconds":60,"login_cooldown_seconds":30}';
-- Add only the new wait setting; preserve existing resource/retry policy.
UPDATE refund_settings SET resource_recovery=resource_recovery||'{"post_login_wait_seconds":5}'::jsonb
 WHERE NOT (resource_recovery ? 'post_login_wait_seconds');
UPDATE refund_settings SET resource_recovery=resource_recovery||'{"fallback_plan_wait_seconds":5}'::jsonb
 WHERE NOT (resource_recovery ? 'fallback_plan_wait_seconds');
UPDATE refund_settings SET resource_recovery=resource_recovery||'{"email_password_fallback":true}'::jsonb
 WHERE NOT (resource_recovery ? 'email_password_fallback');
CREATE TABLE IF NOT EXISTS refund_resource_health (
 scope TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0,
 blocked BOOLEAN NOT NULL DEFAULT false, next_at TIMESTAMPTZ,
 reason TEXT NOT NULL DEFAULT '', updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS refund_resource_tasks (
 id TEXT PRIMARY KEY, refund_id TEXT NOT NULL REFERENCES refunds(id),
 mother_id TEXT NOT NULL REFERENCES refund_mothers(id), team_id TEXT NOT NULL,
 email TEXT NOT NULL, user_id TEXT NOT NULL DEFAULT '',
 state TEXT NOT NULL CHECK(state IN ('armed','watching','cleaning','review','done')),
 attempts INTEGER NOT NULL DEFAULT 0, clean_checks INTEGER NOT NULL DEFAULT 0,
 next_at TIMESTAMPTZ NOT NULL DEFAULT now(), watch_until TIMESTAMPTZ,
 lease_token TEXT NOT NULL DEFAULT '', lease_until TIMESTAMPTZ,
 message TEXT NOT NULL DEFAULT '', created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), UNIQUE(refund_id,team_id,email)
);
CREATE INDEX IF NOT EXISTS refund_resource_due ON refund_resource_tasks(next_at) WHERE state NOT IN ('armed','done');
CREATE INDEX IF NOT EXISTS refund_resource_team ON refund_resource_tasks(team_id,state);
CREATE INDEX IF NOT EXISTS refund_resource_child ON refund_resource_tasks(email,state);
-- Preserve imported Session JSON privately; list responses never include it.
ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS session_secret BYTEA;
ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS failure_reset_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS auto_disabled_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE refund_mothers ADD COLUMN IF NOT EXISTS auto_disabled_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS refund_mother_failure_accounts (
 refund_id TEXT NOT NULL REFERENCES refunds(id), mother_id TEXT NOT NULL REFERENCES refund_mothers(id),
 attempt_key TEXT NOT NULL, email TEXT NOT NULL, reason TEXT NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(refund_id,mother_id,attempt_key)
);
CREATE INDEX IF NOT EXISTS refund_mother_failure_window ON refund_mother_failure_accounts(mother_id,created_at);
UPDATE refund_settings SET resource_recovery='{"team_session_failure_limit":3,"mother_failed_accounts":2,"account_failure_limit":4}'::jsonb||resource_recovery
 WHERE NOT (resource_recovery ?& ARRAY['team_session_failure_limit','mother_failed_accounts','account_failure_limit']);
ALTER TABLE refund_resource_health ADD COLUMN IF NOT EXISTS attempt_key TEXT NOT NULL DEFAULT '';
ALTER TABLE refund_resource_health ADD COLUMN IF NOT EXISTS probe_id TEXT NOT NULL DEFAULT '';

-- NULL explicitly skips recovery checks; existing installations default to three.
ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS child_proxy_recovery_success_count integer DEFAULT 3 CHECK(child_proxy_recovery_success_count BETWEEN 1 AND 20);
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS recovery_successes integer NOT NULL DEFAULT 0;
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS recovery_token text NOT NULL DEFAULT '';
ALTER TABLE refund_proxies ADD COLUMN IF NOT EXISTS recovery_checked_at timestamptz;
ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS child_proxy_recovery_interval_seconds integer NOT NULL DEFAULT 5 CHECK(child_proxy_recovery_interval_seconds BETWEEN 1 AND 300);

-- Limit new customer submissions after an explicit upstream account termination.
ALTER TABLE refund_settings ADD COLUMN IF NOT EXISTS deactivated_resubmit_limit INTEGER NOT NULL DEFAULT 0 CHECK(deactivated_resubmit_limit BETWEEN 0 AND 10);
DO $account_limits$
BEGIN
IF to_regclass('refund_account_restrictions') IS NULL THEN
CREATE TABLE refund_account_restrictions (
 email TEXT PRIMARY KEY CHECK(email=lower(email)), reason TEXT NOT NULL,
 first_seen_at TIMESTAMPTZ NOT NULL, last_seen_at TIMESTAMPTZ NOT NULL,
 refund_id TEXT NOT NULL REFERENCES refunds(id), resubmissions INTEGER NOT NULL DEFAULT 0 CHECK(resubmissions>=0),
 cleared_at TIMESTAMPTZ, cleared_by TEXT REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS refund_account_restrictions_time ON refund_account_restrictions(first_seen_at DESC,email);
-- Existing definitive evidence becomes an admission restriction once. Cleared
-- rows stay present, so startup never reinstates a restriction an admin cleared.
WITH evidence AS (
 SELECT lower(r.email) email,r.id refund_id,d.created_at,
 COALESCE(NULLIF(d.diagnostic->'evidence'->>'upstream_code',''),d.diagnostic->'evidence'->>'reason') reason
 FROM refund_execution_diagnostics d JOIN refunds r ON r.id=d.refund_id
 WHERE d.diagnostic->>'code'='account_unavailable' AND d.diagnostic->'evidence'->>'side'='child'
 AND d.diagnostic->>'http_status' ~ '^[45][0-9]{2}$'
), first_failure AS (
 SELECT DISTINCT ON(email) * FROM evidence
 WHERE reason IN ('account_deactivated','account_deleted','account_banned','account_disabled','account_suspended')
 ORDER BY email,created_at,refund_id
)
INSERT INTO refund_account_restrictions(email,reason,first_seen_at,last_seen_at,refund_id,resubmissions)
SELECT e.email,e.reason,e.created_at,(SELECT max(created_at) FROM evidence x WHERE x.email=e.email),e.refund_id,
 (SELECT count(*) FROM refunds r WHERE lower(r.email)=e.email AND r.created_at>e.created_at)
FROM first_failure e ON CONFLICT(email) DO NOTHING;
END IF;
END $account_limits$;
ALTER TABLE refund_account_restrictions ADD COLUMN IF NOT EXISTS failure_count INTEGER NOT NULL DEFAULT 0;

-- Operational switches are separate from menu visibility.
CREATE TABLE IF NOT EXISTS service_controls (
 business text PRIMARY KEY CHECK (business IN ('registration','subscription','refund')),
 enabled boolean NOT NULL DEFAULT true,
 stopping boolean NOT NULL DEFAULT false,
 updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE service_controls ADD COLUMN IF NOT EXISTS last_closed_at timestamptz;
INSERT INTO service_controls(business) VALUES ('registration'),('subscription'),('refund') ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS service_stops (
 business text NOT NULL, order_id text NOT NULL, stopped_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(business,order_id)
);
