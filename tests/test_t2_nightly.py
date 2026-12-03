"""T2 夜间日报闭环测试：8 坏样本门禁 + 业务窗口/主题/转义/溢出/租约/健康。"""
from __future__ import annotations

import inspect
import smtplib
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.assistant import health, mailer, nightly, report
from app.core import config, db, logging_setup, secrets


@pytest.fixture()
def cfg():
    return config.default_config()


@pytest.fixture()
def data_dir(tmp_path):
    return tmp_path / "ud"


def _noop(*args, **kwargs):
    return None


# ---------------- 坏样本 ① 转义 + 80 字截断 ----------------

def test_escape_and_truncate_external_text(cfg):
    data = {
        "report_date": "2026-11-30",
        "pending_cards": [{
            "risk_label": "R2", "action": "<script>alert(1)</script>",
            "target_display": "x" * 500, "summary_sha256_8": "abcd1234", "status": "pending",
        }],
    }
    rendered = report.render(data, cfg)
    assert "<script>alert(1)</script>" not in rendered["html"]
    assert "&lt;script&gt;" in rendered["html"]
    assert "x" * 500 not in rendered["html"]
    assert "x" * 79 in rendered["html"]
    assert "<script>alert(1)</script>" not in rendered["markdown"]


# ---------------- 坏样本 ② 日报/日志授权码与正文 0 命中 ----------------

def test_report_and_log_no_secrets(cfg, data_dir):
    data = {
        "report_date": "2026-11-30",
        "pending_cards": [{"risk_label": "R1", "action": "archive", "target_display": "proj/a.zip",
                           "summary_sha256_8": "abcd1234", "status": "pending"}],
        "quota": {"pill_summary": "注意", "pill_severity": "amber", "has_estimated": True},
    }
    rendered = report.render(data, cfg)
    for pattern in logging_setup._TOKEN_PATTERNS:
        assert not pattern.search(rendered["markdown"])
        assert not pattern.search(rendered["html"])
    assert "授权码=" not in rendered["markdown"]

    logger = logging_setup.setup_logging(data_dir)
    logger.info("授权码=abcd123456 token=sk-abcdefgh12345678")
    log_text = (data_dir / "logs" / "puppy.log").read_text(encoding="utf-8")
    assert "abcd123456" not in log_text
    assert "sk-abcdefgh12345678" not in log_text


# ---------------- 坏样本 ③ 未配 SMTP 本地落盘不崩溃 ----------------

def test_no_smtp_local_archive_ok(cfg, data_dir):
    result = nightly.run_nightly(cfg, data_dir, notify_fn=_noop)
    assert result["status"] == "generated"
    assert Path(result["md_path"]).exists()
    assert result["mail"]["reason"] == "mail_disabled"


# ---------------- 坏样本 ④ SMTP 失败保留 .md 最多重试 3 次 ----------------

def test_smtp_failure_keeps_md_retries_3(cfg, data_dir, monkeypatch):
    cfg["mail"]["enabled"] = True
    cfg["mail"]["smtp_host"] = "smtp.test"
    monkeypatch.setattr(secrets, "credentials_available", lambda: True)

    def failing_send(subject, html, c):
        raise mailer.MailError("SMTPAuthenticationError")

    result = nightly.run_nightly(cfg, data_dir, send_fn=failing_send, notify_fn=_noop)
    assert result["status"] == "mail_failed"
    assert result["mail"]["attempts"] == 3
    assert Path(result["md_path"]).exists()


# ---------------- 坏样本 ⑤ 连跑两次幂等不重复发信 ----------------

def test_idempotent_no_duplicate_send(cfg, data_dir, monkeypatch):
    cfg["mail"]["enabled"] = True
    monkeypatch.setattr(secrets, "credentials_available", lambda: True)
    calls = []

    def ok_send(subject, html, c):
        calls.append(1)
        return {"sent": True}

    first = nightly.run_nightly(cfg, data_dir, send_fn=ok_send, notify_fn=_noop)
    second = nightly.run_nightly(cfg, data_dir, send_fn=ok_send, notify_fn=_noop)
    assert first["status"] == "mailed"
    assert second.get("skipped") is True
    assert len(calls) == 1, "幂等：第二次不得重复发信"


# ---------------- 坏样本 ⑥ generating 租约过期被接管 ----------------

def test_lease_takeover_after_expiry(cfg, data_dir):
    conn = db.init_db(data_dir / "puppy.db")
    try:
        conn.execute(
            "INSERT INTO daily_reports(report_date, status, lease_until, attempts)"
            " VALUES('2026-11-30', 'generating', '2020-01-01T00:00:00', 1)"
        )
        result = nightly.run_nightly(
            cfg, data_dir, report_date="2026-11-30", conn=conn,
            now_dt=datetime(2026, 11, 30, 23, 30), notify_fn=_noop,
        )
        assert not result.get("skipped")
        assert result["status"] == "generated"
    finally:
        conn.close()


# ---------------- 坏样本 ⑦ 异常 _FAILED.md + 超 26 小时健康告警 ----------------

def test_exception_failed_md_and_health_alert(cfg, data_dir, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(nightly, "_collect", boom)
    result = nightly.run_nightly(cfg, data_dir, notify_fn=_noop)
    assert result["failed"] is True
    assert result["failed_path"].endswith("_FAILED.md")
    assert Path(result["failed_path"]).exists()

    conn = db.init_db(data_dir / "puppy.db")
    try:
        now = datetime.now()
        old = (now - timedelta(hours=27)).isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO scheduler_runs(started_at, finished_at, status) VALUES(?, ?, 'success')",
            (old, old),
        )
        assert health.check_health(conn, cfg, now=now)["alert"] is True
        recent = (now - timedelta(hours=1)).isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO scheduler_runs(started_at, finished_at, status) VALUES(?, ?, 'success')",
            (recent, recent),
        )
        assert health.check_health(conn, cfg, now=now)["alert"] is False
    finally:
        conn.close()


# ---------------- 坏样本 ⑧ mailer 签名无第三方收件人 + 收件人锁死本人 ----------------

def test_mailer_signature_no_recipient_param():
    params = set(inspect.signature(mailer.send_daily_report).parameters)
    forbidden = {"recipient", "recipients", "to", "to_addr", "to_email", "to_address",
                 "cc", "bcc", "mail_to", "email_to", "recipient_email"}
    assert not (params & forbidden), f"mailer 签名禁止第三方收件人参数：{params & forbidden}"


def test_mailer_recipient_locked_to_account(cfg, monkeypatch):
    cfg["mail"]["enabled"] = True
    cfg["mail"]["smtp_host"] = "smtp.test"
    cfg["mail"]["smtp_ssl"] = True
    monkeypatch.setattr(secrets, "get_account", lambda: "self@example.com")
    monkeypatch.setattr(secrets, "get_auth_code", lambda: "authcode-secret")

    class FakeSMTP:
        instances = []

        def __init__(self, host, port, timeout=None):
            self.sent = None
            FakeSMTP.instances.append(self)

        def login(self, account, code):
            self.login_args = (account, code)

        def sendmail(self, from_addr, to_addrs, msg):
            self.sent = (from_addr, to_addrs, msg)

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    result = mailer.send_daily_report("subj", "<p>hi</p>", cfg)
    assert result["recipient"] == "self@example.com"
    inst = FakeSMTP.instances[-1]
    assert inst.sent[0] == "self@example.com"
    assert inst.sent[1] == ["self@example.com"], "收件人必须恒等于登录账号本人"


# ---------------- 业务窗口 / 主题 / 空板块 / 溢出 ----------------

def test_business_window_locked(cfg):
    start, end = nightly.business_window("2026-11-30", cfg)
    assert start == datetime(2026, 11, 29, 23, 30)
    assert end == datetime(2026, 11, 30, 23, 30)


def test_subject_normal_when_empty(cfg):
    rendered = report.render({"report_date": "2026-11-30"}, cfg)
    assert rendered["subject"] == "【小狗日报】11-30 · 一切正常"
    assert "【待审批】" not in rendered["markdown"], "空板块必须隐藏"


def test_section_overflow_note(cfg):
    cards = [{"risk_label": "R1", "action": f"a{i}", "target_display": "p/f",
              "summary_sha256_8": "abcd1234", "status": "pending"} for i in range(8)]
    rendered = report.render({"report_date": "2026-11-30", "pending_cards": cards}, cfg)
    assert "另有 3 项" in rendered["markdown"]
    assert "另有 3 项" in rendered["html"]


def test_dry_run_preview_no_formal_state(cfg, data_dir):
    result = nightly.run_nightly(cfg, data_dir, dry_run=True, notify_fn=_noop)
    assert result["dry_run"] is True
    assert Path(result["preview_path"]).exists()
    conn = db.connect(data_dir / "puppy.db")
    try:
        assert conn.execute("SELECT count(*) FROM daily_reports").fetchone()[0] == 0
    finally:
        conn.close()


def test_dry_run_does_not_silence_deadman_switch(cfg, data_dir):
    """干跑若记 success，会让 26 小时死人开关被"测试过一次"永久静音 ——
    真实定时任务从没跑起来也一直报"正常"。干跑必须记 dry_run，且健康判定仍告警。"""
    nightly.run_nightly(cfg, data_dir, dry_run=True, notify_fn=_noop)
    conn = db.connect(data_dir / "puppy.db")
    try:
        status = conn.execute("SELECT status FROM scheduler_runs ORDER BY id DESC LIMIT 1").fetchone()[0]
        assert status == "dry_run", f"干跑被记成了 {status}"
        health_state = health.check_health(conn, cfg)
        assert health_state["alert"] is True
        assert health_state["reason"] == "从未有成功日报"
    finally:
        conn.close()


def test_backup_failure_does_not_fake_failed_md(cfg, data_dir, monkeypatch):
    cfg["mail"]["enabled"] = True
    monkeypatch.setattr(secrets, "credentials_available", lambda: True)

    def boom_backup(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(nightly.backup, "create_snapshot", boom_backup)
    result = nightly.run_nightly(
        cfg, data_dir, send_fn=lambda s, h, c: {"sent": True}, notify_fn=_noop
    )
    assert result.get("failed") is not True
    assert result["status"] == "mailed", "邮件已发，备份失败不得谎报失败"
    assert Path(result["md_path"]).exists()
    assert not list((data_dir / "reports").glob("*_FAILED.md"))


# ---------- 计划任务脚本的部署陷阱（编码 + 工作目录） ----------

def test_ps_scripts_utf8_bom_and_no_stale_paths():
    """PS 5.1 对无 BOM 的 UTF-8 按 ANSI 解析，中文会变乱码并报语法错误。

    脚本必须带 UTF-8 BOM，且不得残留迁移前的绝对路径，否则用户真机执行必然失败。
    """
    root = Path(__file__).resolve().parents[1]
    scripts = sorted((root / "scripts").glob("*.ps1"))
    names = {p.name for p in scripts}
    # 已知脚本必须都在（防止被误删后守卫「空转全绿」）
    assert {"register_task.ps1", "unregister_task.ps1", "selfcheck.ps1", "build_exe.ps1"} <= names
    for script in scripts:
        name = script.name
        raw = script.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf"), (
            f"{name} 缺少 UTF-8 BOM：PS 5.1 会按 ANSI 解析，"
            "中文注释乱码并报「字符串缺少终止符」"
        )
        # AG-1：.gitattributes 锁 `*.ps1 text eol=lf`，工作区出现 CRLF 即为行尾漂移
        assert b"\r\n" not in raw, f"{name} 工作区含 CRLF，违反 *.ps1 eol=lf（AG-0 行尾漂移回归）"
        text = raw.decode("utf-8-sig")
        assert "polite_puppy_next" not in text, f"{name} 残留迁移前的旧绝对路径"


def test_register_task_script_fixes_python_exe_workdir():
    """开发期用 .venv\\Scripts\\python.exe 注册时，工作目录必须是仓库根，
    否则 `python -m app.main` 找不到 app 包（注册成功但任务必然失败）。"""
    root = Path(__file__).resolve().parents[1]
    text = (root / "scripts" / "register_task.ps1").read_bytes().decode("utf-8-sig")
    assert "python.exe" in text and "app\\main.py" in text
    assert text.count("Split-Path -Parent") >= 3, "需回溯两级以上才能从 .venv\\Scripts 回到仓库根"


def _table_snapshot(conn):
    """把除 scheduler_runs 外的所有用户表拍成快照，用于"命令不得意外写库"断言。"""
    names = [
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    snap = {}
    for name in names:
        rows = conn.execute(f"SELECT * FROM {name}").fetchall()
        snap[name] = sorted(tuple(r) for r in rows)
    return snap


def test_dry_run_writes_only_scheduler_runs(cfg, data_dir):
    """§10 原则：任何写状态的命令，测试都要对数据库做前后快照。

    干跑只允许在 scheduler_runs 留一行 mode=dry_run，其余表必须一字未动。
    """
    conn = db.init_db(data_dir / "puppy.db")
    try:
        before = _table_snapshot(conn)
    finally:
        conn.close()

    nightly.run_nightly(cfg, data_dir, dry_run=True, notify_fn=_noop)

    conn = db.connect(data_dir / "puppy.db")
    try:
        after = _table_snapshot(conn)
        run = conn.execute("SELECT mode, status FROM scheduler_runs ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()

    assert (run["mode"], run["status"]) == ("dry_run", "dry_run")
    assert set(before) == set(after)
    for name in before:
        if name == "scheduler_runs":
            continue
        assert before[name] == after[name], f"干跑意外改写了表 {name}"


def test_health_counts_only_nightly_success(cfg, data_dir):
    """健康判定只认 mode=nightly 的成功：dry_run 与 manual 无论跑多少次都不算数。"""
    nightly.run_nightly(cfg, data_dir, dry_run=True, notify_fn=_noop)

    conn = db.connect(data_dir / "puppy.db")
    try:
        assert health.check_health(conn, cfg)["alert"] is True

        # 手工补一条 manual 的成功记录，同样不得解除告警
        run_id = health.start_run(conn, mode="manual")
        health.finish_run(conn, run_id, "success")
        state = health.check_health(conn, cfg)
        assert state["alert"] is True and state["reason"] == "从未有成功日报"

        # 真实夜间成功后才解除
        run_id = health.start_run(conn, mode="nightly")
        health.finish_run(conn, run_id, "success")
        state = health.check_health(conn, cfg)
        assert state["alert"] is False and state["reason"] == "正常"
    finally:
        conn.close()

def test_offline_workbench_is_reported_not_hidden(cfg):
    """工作台离线时，日报必须显示「工作台未运行」，不能静默省略成「一切正常」。

    否则用户无法区分"今天没有待审批"与"根本没采到"——后者是红线级的误导。
    """
    data = {"report_date": "2026-11-30", "promise_online": False,
            "pending_cards": [], "quota": {}, "fs": {}, "usage": {},
            "verifications": [], "archivable": [], "commitments": [], "tomorrow": []}
    rendered = report.render(data, cfg)
    md = rendered["markdown"]
    assert "工作台未运行" in md
    assert "一切正常" not in md, "离线时不得声称一切正常"
    assert "待审批" in md


def test_online_empty_still_says_all_clear(cfg):
    """在线且确实无事项时，才允许说「一切正常」。"""
    data = {"report_date": "2026-11-30", "promise_online": True,
            "pending_cards": [], "quota": {}, "fs": {}, "usage": {},
            "verifications": [], "archivable": [], "commitments": [], "tomorrow": []}
    md = report.render(data, cfg)["markdown"]
    assert "一切正常" in md
    assert "工作台未运行" not in md
