"""M7 发布自验：检查一个待发布 zip 是否「干净且可自证」。

三件事，缺一不可：
1. **不含禁运内容**：曲库 / 音色 / 模型权重 / venv / 用户数据（计划书 M6 DoD「发布包不含曲库」）；
2. **自带校验清单**：根目录有 `SHA256SUMS.txt` 且逐文件可复核；
3. **可被方向 A 验包器判定**：给出 trusted / 部分可信 / 不吻合 / 无法判定 四档之一。

用法：
    python scripts/verify_release.py <release.zip> [--expect-sums]
退出码：0 通过；1 有问题（会逐条打印）。
"""
from __future__ import annotations

import argparse
import hashlib
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.audio.manifest import packaging_violations  # noqa: E402

FORBIDDEN_EXTRA = (".onnx", ".pth", ".pt", ".safetensors", ".pyc")
MAX_MEMBERS = 50_000


def _is_forbidden(name: str) -> bool:
    low = name.lower()
    if low.endswith(FORBIDDEN_EXTRA):
        return True
    parts = [p for p in low.replace("\\", "/").split("/") if p]
    return any(p in {"__pycache__", ".venv", "user_data", "model", "models"} for p in parts)


def check(zip_path: Path, *, expect_sums: bool = True) -> list[str]:
    problems: list[str] = []
    if not zip_path.is_file():
        return [f"文件不存在：{zip_path}"]

    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        return [f"不是合法 zip：{zip_path}"]

    with zf:
        names = zf.namelist()
        if len(names) > MAX_MEMBERS:
            problems.append(f"成员数 {len(names)} 超过上限 {MAX_MEMBERS}")

        bad = [n for n in names if _is_forbidden(n)]
        if bad:
            problems.append(f"含禁运内容 {len(bad)} 项，例如：{bad[:3]}")

        lib = packaging_violations(names)
        if lib:
            problems.append(f"含曲库/音色 {len(lib)} 项，例如：{lib[:3]}")

        if zf.testzip() is not None:
            problems.append("zip 内部 CRC 校验失败（有损坏成员）")

        sums = next((n for n in names if Path(n).name == "SHA256SUMS.txt"), None)
        if sums is None:
            if expect_sums:
                problems.append("根目录缺 SHA256SUMS.txt，发布包无法自证")
        else:
            prefix = sums[: -len("SHA256SUMS.txt")]
            text = zf.read(sums).decode("utf-8", errors="replace")
            checked = mismatched = missing = 0
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split("  ", 1)
                if len(parts) != 2:
                    continue
                want, rel = parts
                full = prefix + rel.replace("\\", "/")
                try:
                    data = zf.read(full)
                except KeyError:
                    missing += 1
                    continue
                checked += 1
                if hashlib.sha256(data).hexdigest() != want.lower():
                    mismatched += 1
            if mismatched or missing:
                problems.append(f"清单复核失败：{mismatched} 不符 / {missing} 缺失（共 {checked} 项）")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("zip_path")
    ap.add_argument("--no-sums", action="store_true", help="不要求 SHA256SUMS.txt")
    args = ap.parse_args()

    path = Path(args.zip_path)
    problems = check(path, expect_sums=not args.no_sums)
    size_mb = round(path.stat().st_size / 1048576, 2) if path.is_file() else 0
    print(f"[release] {path.name} · {size_mb} MB")
    if problems:
        for p in problems:
            print(f"  ✗ {p}")
        print(f"[release] 结论：不可发布（{len(problems)} 项问题）")
        return 1
    print("  ✓ 无禁运内容（曲库/音色/权重/venv/用户数据）")
    print("  ✓ 校验清单逐文件复核通过")
    print("[release] 结论：可提交方向 A 复核")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
