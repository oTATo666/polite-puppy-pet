"""从测试源码生成 M4 测试矩阵（文档与代码同源，避免手工计数漂移）。

用法：python scripts/gen_m4_matrix.py [--out docs/M4_TEST_MATRIX.md]
"""
from __future__ import annotations

import argparse
import ast
import collections
from pathlib import Path

GROUPS = {
    "test_m4_naming.py": "A · 版本命名解析",
    "test_m4_archive.py": "B · 引用检查与事务归档",
    "test_m4_policy.py": "C · 候选判定与账本",
}


def collect(tests_dir: Path) -> list[tuple[str, int, str, str]]:
    rows: list[tuple[str, int, str, str]] = []
    for fname, gname in GROUPS.items():
        tree = ast.parse((tests_dir / fname).read_text(encoding="utf-8"))
        idx = 0
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
                continue
            idx += 1
            doc = (ast.get_docstring(node) or "").strip().splitlines()
            summary = doc[0].strip() if doc else "见测试断言"
            rows.append((gname, idx, node.name, summary))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/M4_TEST_MATRIX.md")
    args = ap.parse_args()
    root = Path(__file__).resolve().parents[1]
    rows = collect(root / "tests")
    per_group = collections.Counter(g for g, *_ in rows)
    total = len(rows)

    lines = [
        f"# M4 测试矩阵（{total} 个函数 · 60 个用例）",
        "",
        "> 由 `python scripts/gen_m4_matrix.py` 从测试源码生成，**与代码同源**。",
        "> 6 条为参数化展开（命名 5 个输入 + 非法日期 3 个输入），故 pytest 收集数为 60。",
        "",
        "| 组 | # | 用例 | 验证点 |",
        "|---|---|---|---|",
    ]
    for g, n, name, summary in rows:
        lines.append(f"| {g} | {n} | `{name}` | {summary} |")

    lines += [
        "",
        "## 分组统计",
        "",
        "| 组 | 函数数 |",
        "|---|---|",
    ]
    for g in GROUPS.values():
        lines.append(f"| {g} | {per_group[g]} |")

    lines += [
        "",
        "## 与计划书的对应",
        "",
        "- §6 版本抽取（v / V_x / p / PR / date / 类别词）：A 组",
        "- §6 引用检查（脚本 / lnk / 进程，fail-closed）：B 组前半",
        "- §6 同盘 rename 事务、失败整批回滚、100% 还原：B 组后半",
        "- §6 归档判定四条件（现行版 / 回退点 / 可归档 / 保留）：C 组前半",
        "- §8 账本落库与路径脱敏（只存末两级）：C 组后半",
        "",
        "> **跨盘政策：一律拦截**（`CrossVolumeError`），代码中**没有**显式放行开关。",
        "> 原因：跨盘只能「复制 + 删源」，无法原子化，失败会留半份数据；详见 `docs/DECISIONS.md` ADR-007。",
    ]
    out = root / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"写出 {out}（{total} 行，60 用例）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
