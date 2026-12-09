"""CLI 入口：--version / --check-config / --check-task / --nightly [--dry-run]。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.core import config, db, logging_setup, paths, resources, secrets

__version__ = "4.2.0.dev0"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="polite-puppy-next")
    parser.add_argument("--data-dir", metavar="PATH", help="显式指定外置数据目录（最高优先级）")
    parser.add_argument("--version", action="store_true", help="打印版本号")
    parser.add_argument("--check-config", action="store_true", help="校验 config.json")
    parser.add_argument("--check-task", action="store_true", help="自检凭据可读性与自监控健康")
    parser.add_argument("--nightly", action="store_true", help="夜间日报入口")
    parser.add_argument("--dry-run", action="store_true", help="干跑：生成预览，不发信不写正式状态")
    parser.add_argument("--report-date", help="指定报告日期 YYYY-MM-DD（补跑）")
    parser.add_argument("--verify", metavar="ZIP_OR_DIR", help="验收交付包（.zip 或含 .zip 的目录），只读流式")
    parser.add_argument("--profile", default="promise_style", help="验包模板名（默认 promise_style）")
    parser.add_argument("--smoke-legacy", action="store_true", help="启动 v2.9 LocalServer 做只读 200 OK 烟测后立刻优雅退出")
    return parser


def _load(data_dir):
    cfg_file = paths.config_path(data_dir)
    cfg = config.load_config(cfg_file)
    if not cfg_file.exists():
        config.save_config(cfg_file, cfg)
    return cfg


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = _build_parser().parse_args(argv)

    if args.version:
        print(f"PolitePuppyNext {__version__}")
        return 0

    if args.check_config:
        res = paths.resolve_data_dir_with_source(args.data_dir)
        data_dir = paths.ensure_data_dir(res.path)
        logger = logging_setup.setup_logging(data_dir)
        try:
            cfg = _load(data_dir)
        except config.ConfigError as exc:
            logger.error("[check-config] FAIL: %s", exc)
            print(f"[check-config] FAIL: {exc}")
            return 1
        # 只读校验皮肤定位（零 GUI 导入），验证外置/内置兜底皮肤与首帧有效性
        from app.pet_shell.state import SkinSession

        skin_cfg = cfg.get("skin", {})
        bundled_dir = resources.bundled_skins_dir()
        skin = SkinSession.load(data_dir / "skins", bundled_root=bundled_dir)
        skin.restore(skin_cfg.get("active_pack"), skin_cfg.get("overrides"))
        frame = skin.resolve()
        frame_ok = bool(frame is not None and frame.is_file())
        skin_source = skin.active_skin_source()

        line1 = f"[check-config] OK data_dir={data_dir} source={res.label}"
        line2 = (
            f"[check-config] schema_version={cfg['schema_version']} "
            f"nightly={cfg['nightly']['time']} mail_enabled={cfg['mail']['enabled']} "
            f"scan_roots={len(cfg['scan']['roots'])} skin={cfg['skin']['active_pack']}"
        )
        line3 = (
            f"[check-config] skin_source={skin_source} active_pack={skin.active_pack} "
            f"active_form={skin.active_form} frame_ok={frame_ok} "
            f"frame={frame if frame else ''} bundled_root={bundled_dir}"
        )
        logger.info("%s | %s | %s", line1, line2, line3)
        print(line1)
        print(line2)
        print(line3)
        return 0

    if args.check_task:
        from app.assistant import health

        res = paths.resolve_data_dir_with_source(args.data_dir)
        data_dir = paths.ensure_data_dir(res.path)
        cfg = _load(data_dir)
        logging_setup.setup_logging(data_dir)
        conn = db.init_db(paths.db_path(data_dir))
        try:
            cred_ok = secrets.credentials_available()
            status = health.check_health(conn, cfg)
        finally:
            conn.close()
        print(f"[check-task] mail_enabled={cfg['mail']['enabled']} credentials_readable={cred_ok}")
        print(f"[check-task] health_alert={status['alert']} reason={status['reason']}")
        print("[check-task] 任务计划由用户手动运行 scripts/register_task.ps1 注册（程序不自动改系统计划）")
        return 0

    if args.nightly:
        from app.assistant import nightly

        res = paths.resolve_data_dir_with_source(args.data_dir)
        data_dir = paths.ensure_data_dir(res.path)
        cfg = _load(data_dir)
        result = nightly.run_nightly(
            cfg, data_dir, report_date=args.report_date, dry_run=args.dry_run
        )
        if result.get("dry_run"):
            print(f"[nightly dry-run] OK date={result['report_date']} preview={result['preview_path']}")
            print(f"[nightly dry-run] subject={result['subject']}")
            return 0
        if result.get("skipped"):
            print(f"[nightly] SKIP date={result['report_date']} reason={result['reason']}（幂等）")
            return 0
        if result.get("failed"):
            print(f"[nightly] FAILED date={result['report_date']} error_code={result['error_code']}")
            return 1
        print(
            f"[nightly] OK date={result['report_date']} status={result['status']} "
            f"md={result['md_path']} mail_sent={result['mail']['sent']}"
        )
        return 0

    if args.verify:
        from app.assistant import verifier

        res = paths.resolve_data_dir_with_source(args.data_dir)
        data_dir = paths.ensure_data_dir(res.path)
        cfg = _load(data_dir)
        logging_setup.setup_logging(data_dir)
        target = Path(args.verify)
        if target.is_dir():
            packages = sorted(target.glob("*.zip"))
        elif target.is_file():
            packages = [target]
        else:
            print(f"[verify] FAIL: 路径不存在 {target}")
            return 1
        if not packages:
            print("[verify] 无 .zip 交付包可验")
            return 0
        conn = db.init_db(paths.db_path(data_dir))
        worst = 0
        try:
            for pkg in packages:
                res = verifier.verify_package(
                    pkg, cfg, profile_name=args.profile, data_dir=data_dir, conn=conn
                )
                print(f"[verify] {res['package']} · {res['verdict_label']}（{res['verdict']}） level={res['level_reached']}")
                if res["summary"]:
                    print("[verify]   " + " · ".join(f"{k.upper()} {v}" for k, v in res["summary"].items()))
                for d in res["differences"][:5]:
                    print(f"[verify]   差异 L{d['level']} {d['kind']} {d['file']}")
                for reason in res["downgrade_reasons"][:3]:
                    print(f"[verify]   降级：{reason}")
                print(f"[verify]   注：{res['disclaimer']}")
                print(f"[verify]   账本：{res.get('ledger_path')}")
                worst = max(worst, {"trusted": 0, "partial": 0, "mismatch": 1, "undetermined": 2}[res["verdict"]])
        finally:
            conn.close()
        return worst

    if args.smoke_legacy:
        import http.client
        import json
        from urllib.parse import urlsplit
        from app.pet_shell.legacy_host import LegacyV29Host

        res = paths.resolve_data_dir_with_source(args.data_dir)
        data_dir = paths.ensure_data_dir(res.path)
        logger = logging_setup.setup_logging(data_dir)
        host = LegacyV29Host(data_dir)
        try:
            base_url = host.start(auto_start_clone=False)
            token = host.api_token
            port = urlsplit(base_url).port or 0
            checks = [
                ("/", False),
                ("/ui_fx.css", False),
                ("/ui_fx.js", False),
                ("/api/brain", True),
                ("/api/models", True),
                ("/api/voices", True),
                ("/api/settings", True),
            ]
            statuses: dict[str, int] = {}
            bodies: dict[str, str] = {}
            for route, need_tok in checks:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                try:
                    hdrs = {"X-Puppy-Token": token} if need_tok else {}
                    conn.request("GET", route, headers=hdrs)
                    resp = conn.getresponse()
                    raw = resp.read().decode("utf-8", errors="replace")
                    statuses[route] = int(resp.status)
                    bodies[route] = raw[:400]
                finally:
                    conn.close()
            brain_obj = json.loads(bodies.get("/api/brain") or "{}")
            voices_obj = json.loads(bodies.get("/api/voices") or "{}")
            all_200 = all(code == 200 for code in statuses.values())
            summary = {
                "frozen": bool(getattr(sys, "frozen", False)),
                "data_dir": str(data_dir),
                "source": res.label,
                "statuses": statuses,
                "brain_ok": bool(brain_obj.get("ok")),
                "brain_keywords": int(brain_obj.get("keywords") or 0),
                "voices_active": voices_obj.get("active") or "",
                "voices_count": len(voices_obj.get("voices") or []),
                "all_200": all_200,
            }
            line = "[smoke-legacy] " + json.dumps(summary, ensure_ascii=False)
            logger.info("%s", line)
            print(line)
            return 0 if (all_200 and summary["brain_ok"]) else 1
        finally:
            host.stop()

    # 无任何 CLI 参数时默认启动双窗 GUI（惰性加载，绝不影响无头 CLI 路径）
    from app.pet_shell.runtime import launch_gui

    return launch_gui(data_dir=args.data_dir)


if __name__ == "__main__":
    raise SystemExit(main())