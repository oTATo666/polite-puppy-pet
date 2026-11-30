-- 0002: scheduler_runs 增加运行模式，健康判定只认 nightly 的成功记录。
-- 目的：新增任何运行模式（dry_run / manual / 未来更多）都不再污染 26h 死人开关。
ALTER TABLE scheduler_runs ADD COLUMN mode TEXT NOT NULL DEFAULT 'nightly';

CREATE INDEX IF NOT EXISTS idx_runs_mode_status
    ON scheduler_runs(mode, status, finished_at);
