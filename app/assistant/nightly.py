"""夜间日报编排：业务窗口锁定 + 幂等租约状态机 + 采集渲染存档 + 补发重试 + 备份 + 死人开关。

report_date=D 恒对应 D-1 23:30 → D 23:30；本地存档成功即视为日报成功。
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path

from app.assistant import health, mailer, notify, report, verifier
from app.assistant.collectors import fs_collector, promise_collector, usage_collector
from app.core import backup, db, logging_setup, paths, secrets
from app.core.db import write_tx


def business_window(report_date: str, cfg: dict) -> tuple[datetime, datetime]:
    hh, mm = str(cfg.get("nightly", {}).get("window_start", "23:30")).split(":")
    day = datetime.strptime(report_date, "%Y-%m-%d")
    end = day.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
    return end - timedelta(days=1), end


def _collect(
    cfg: dict, conn, start_dt: datetime, end_dt: datetime, data_dir: Path, *, persist_verify: bool = True
) -> dict:
    promise_data = promise_collector.collect_promise(cfg)
    fs_data = fs_collector.scan(cfg, start_dt.timestamp(), end_dt.timestamp())
    usage_data = usage_collector.summarize(conn, start_dt, end_dt)
    verifications = verifier.discover_and_verify(cfg, conn, data_dir, persist=persist_verify)
    return {
        "promise_online": promise_data["online"],
        "pending_cards": promise_data["pending_cards"],
        "quota": promise_data["quota"],
        "fs": fs_data,
        "usage": usage_data,
        "verifications": verifications,
        "archivable": [],
        "commitments": [],
        "tomorrow": [],
    }


def _claim_lease(conn, report_date: str, cfg: dict, now_dt: datetime) -> bool:
    lease_minutes = int(cfg.get("nightly", {}).get("lease_minutes", 20))
    now_iso = now_dt.isoformat(timespec="seconds")
    lease_iso = (now_dt + timedelta(minutes=lease_minutes)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT OR IGNORE INTO daily_reports(report_date, status) VALUES(?, 'pending')",
        (report_date,),
    )
    with write_tx(conn):
        cur = conn.execute(
            "UPDATE daily_reports SET status='generating', lease_until=?, attempts=attempts+1, updated_at=? "
            "WHERE report_date=? AND (status IN ('pending','mail_failed','skipped') "
            "OR (status='generating' AND (lease_until IS NULL OR lease_until < ?)))",
            (lease_iso, now_iso, report_date, now_iso),
        )
        return cur.rowcount > 0


def _set_status(conn, report_date: str, status: str, now_dt: datetime, error_code: str | None = None) -> None:
    with write_tx(conn):
        conn.execute(
            "UPDATE daily_reports SET status=?, updated_at=?, last_error_code=? WHERE report_date=?",
            (status, now_dt.isoformat(timespec="seconds"), error_code, report_date),
        )


def _get_status(conn, report_date: str) -> str | None:
    row = conn.execute("SELECT status FROM daily_reports WHERE report_date=?", (report_date,)).fetchone()
    return row["status"] if row else None


def _send_with_retry(rendered: dict, cfg: dict, send_fn) -> dict:
    mail_cfg = cfg.get("mail", {})
    if not mail_cfg.get("enabled"):
        return {"sent": False, "reason": "mail_disabled", "attempts": 0}
    if not secrets.credentials_available():
        return {"sent": False, "reason": "no_credentials", "attempts": 0}
    max_retries = int(cfg.get("nightly", {}).get("max_send_retries", 3))
    attempts = 0
    last = "send_failed"
    for _ in range(max_retries):
        attempts += 1
        try:
            res = send_fn(rendered["subject"], rendered["html"], cfg)
            if res.get("sent"):
                return {"sent": True, "attempts": attempts}
            last = res.get("reason", "send_failed")
        except Exception as exc:  # noqa: BLE001 - 发信失败进补发队列
            last = type(exc).__name__
    return {"sent": False, "reason": last, "attempts": attempts}


def run_nightly(
    cfg: dict,
    data_dir: Path | None = None,
    *,
    report_date: str | None = None,
    dry_run: bool = False,
    conn=None,
    now_dt: datetime | None = None,
    send_fn=None,
    notify_fn=None,
) -> dict:
    data_dir = paths.ensure_data_dir(data_dir)
    logger = logging_setup.setup_logging(data_dir)
    own_conn = conn is None
    conn = conn or db.init_db(paths.db_path(data_dir))
    now_dt = now_dt or datetime.now()
    report_date = report_date or now_dt.strftime("%Y-%m-%d")
    start_dt, end_dt = business_window(report_date, cfg)
    notify_fn = notify_fn or notify.notify
    send_fn = send_fn or mailer.send_daily_report
    reports_dir = data_dir / "reports"
    run_id = health.start_run(conn, mode="dry_run" if dry_run else "nightly", now=now_dt)
    t0 = time.monotonic()

    try:
        if dry_run:
            data = _collect(cfg, conn, start_dt, end_dt, data_dir, persist_verify=False)
            data["report_date"] = report_date
            rendered = report.render(data, cfg)
            preview = reports_dir / f"{report_date}_preview.md"
            preview.write_text(rendered["markdown"], encoding="utf-8")
            # 干跑不得记为 success：否则 check_health 的 26 小时死人开关会被"测试跑过一次"永久静音
            health.finish_run(conn, run_id, "dry_run", duration_ms=int((time.monotonic() - t0) * 1000), now=now_dt)
            return {
                "dry_run": True, "report_date": report_date, "preview_path": str(preview),
                "subject": rendered["subject"], "markdown": rendered["markdown"], "html": rendered["html"],
            }

        if not _claim_lease(conn, report_date, cfg, now_dt):
            health.finish_run(conn, run_id, "skipped", duration_ms=int((time.monotonic() - t0) * 1000), now=now_dt)
            return {"skipped": True, "report_date": report_date, "reason": "already_done_or_leased"}

        data = _collect(cfg, conn, start_dt, end_dt, data_dir)
        data["report_date"] = report_date
        rendered = report.render(data, cfg)
        md_path = reports_dir / f"{report_date}.md"
        md_path.write_text(rendered["markdown"], encoding="utf-8")
        _set_status(conn, report_date, "generated", now_dt)

        mail_res = _send_with_retry(rendered, cfg, send_fn)
        if mail_res["sent"]:
            _set_status(conn, report_date, "mailed", now_dt)
        elif mail_res["reason"] in ("mail_disabled", "no_credentials"):
            notify_fn("小狗日报已生成", f"{report_date} 日报已本地存档（未配置邮件，桌面通知）。")
        else:
            _set_status(conn, report_date, "mail_failed", now_dt, error_code=mail_res["reason"])
            notify_fn("小狗日报发信失败", f"{report_date} 已本地存档，发信失败待补发。")

        try:
            backup.create_snapshot(paths.db_path(data_dir), tag="nightly", backups_dir=data_dir / "backups")
        except Exception as exc:  # noqa: BLE001 - 备份失败不影响已生成/已发信的日报主结论
            logger.warning("夜间备份失败（%s），日报已生成，主结论不受影响", type(exc).__name__)
        health.finish_run(conn, run_id, "success", duration_ms=int((time.monotonic() - t0) * 1000), now=now_dt)
        return {
            "dry_run": False, "report_date": report_date, "md_path": str(md_path),
            "status": _get_status(conn, report_date), "mail": mail_res, "subject": rendered["subject"],
        }
    except Exception as exc:  # noqa: BLE001 - 死人开关：异常仍落盘 _FAILED.md
        error_code = type(exc).__name__
        failed_path = reports_dir / f"{report_date}_FAILED.md"
        failed_path.write_text(
            f"# 日报生成失败 {report_date}\n\n错误码：{error_code}\n（详细信息已脱敏，见日志）\n",
            encoding="utf-8",
        )
        logger.error("nightly failed: %s", logging_setup.redact(str(exc)))
        notify_fn("小狗日报异常", f"{report_date} 生成失败（{error_code}），已落盘 _FAILED.md。")
        with write_tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO daily_reports(report_date, status) VALUES(?, 'pending')",
                (report_date,),
            )
            conn.execute(
                "UPDATE daily_reports SET last_error_code=?, updated_at=? WHERE report_date=?",
                (error_code, now_dt.isoformat(timespec="seconds"), report_date),
            )
        health.finish_run(conn, run_id, "error", error_code=error_code,
                          duration_ms=int((time.monotonic() - t0) * 1000), now=now_dt)
        return {"failed": True, "report_date": report_date, "error_code": error_code, "failed_path": str(failed_path)}
    finally:
        if own_conn:
            conn.close()