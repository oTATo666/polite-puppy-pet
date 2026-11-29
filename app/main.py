"""CLI 入口。T0 阶段仅支持 --nightly --dry-run / --check-config / --version。"""
from __future__ import annotations

import argparse
import sys

from app.core import config, db, logging_setup, paths

__version__ = "4.2.0.dev0"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="polite-puppy-next")
    parser.add_argument("--version", action="store_true", help="打印版本号")
    parser.add_argument("--check-config", action="store_true", help="校验 config.json")
    parser.add_argument("--nightly", action="store_true", help="夜间日报入口")
    parser.add_argument("--dry-run", action="store_true", help="干跑：只初始化，不发信不写正式状态")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = _build_parser().parse_args(argv)

    if args.version:
        print(f"PolitePuppyNext {__version__}")
        return 0

    if args.check_config:
        data_dir = paths.ensure_data_dir()
        cfg_file = paths.config_path(data_dir)
        try:
            cfg = config.load_config(cfg_file)
        except config.ConfigError as exc:
            print(f"[check-config] FAIL: {exc}")
            return 1
        print(f"[check-config] OK data_dir={data_dir}")
        print(
            f"[check-config] schema_version={cfg['schema_version']} "
            f"nightly={cfg['nightly']['time']} mail_enabled={cfg['mail']['enabled']} "
            f"scan_roots={len(cfg['scan']['roots'])} skin={cfg['skin']['active_pack']}"
        )
        return 0

    if args.nightly:
        if not args.dry_run:
            print("完整夜间日报链路将在工单 T2 交付；当前仅支持 --nightly --dry-run")
            return 2
        data_dir = paths.ensure_data_dir()
        logger = logging_setup.setup_logging(data_dir)
        cfg_file = paths.config_path(data_dir)
        cfg = config.load_config(cfg_file)
        if not cfg_file.exists():
            config.save_config(cfg_file, cfg)
        conn = db.init_db(paths.db_path(data_dir))
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
        logger.info("nightly dry-run placeholder ok (schema_version=%s)", version)
        print(
            f"[nightly dry-run] OK data_dir={data_dir} db_user_version={version} "
            "占位干跑成功：采集/渲染/发信将在 T1–T2 交付"
        )
        return 0

    _build_parser().print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())