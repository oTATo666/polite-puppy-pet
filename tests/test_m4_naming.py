"""M4 内核第一块：版本命名解析（不移动任何文件）。"""
from __future__ import annotations

import pytest

from app.archaeology import naming


@pytest.mark.parametrize(
    "name,kind,numbers",
    [
        ("polite_puppy_v29_p5.zip", "v", (29,)),
        ("礼貌小狗_Next_V4_2_独立项目总计划书_完整版.md", "v_underscore", (4, 2)),
        ("Promise_v1.5_PR-P5-13a_完整交付与验收包.zip", "pr", (5, 13)),
        ("polite_puppy_v29_p6_dev_src.zip", "v", (29,)),
        ("backup_20261130.zip", "date", (20261130,)),
    ],
)
def test_parse_recognises_versions(name, kind, numbers):
    info = naming.parse(name)
    assert info.kind == kind
    assert info.numbers == numbers
    assert info.needs_confirm is False


def test_pr_suffix_is_kept():
    info = naming.parse("PR-P5-13a.zip")
    assert info.kind == "pr" and info.suffix == "a"


def test_name_without_version_needs_confirm():
    info = naming.parse("PolitePuppy_onedir_win64")
    assert info.needs_confirm is True
    assert info.is_versioned is False
    assert "onedir" in info.categories


def test_document_flagged():
    assert naming.parse("总计划书.md").is_document is True
    assert naming.parse("polite_puppy_v29_p5.zip").is_document is False


def test_path_is_reduced_to_basename():
    info = naming.parse(r"E:/dist/polite_puppy_v29_p5/PolitePuppy.exe")
    assert info.raw == "PolitePuppy.exe"
    assert info.needs_confirm is True, "exe 名里没有版本号，应标需确认"


def test_newest_picks_highest_and_ignores_unknown():
    names = [
        "app_v28_p3.zip",
        "app_v29_p5.zip",
        "app_v29_p6_dev_src.zip",
        "PolitePuppy_onedir_win64",
    ]
    infos = [naming.parse(n) for n in names]
    best = naming.newest(infos)
    assert best is not None
    assert "v29" in best.raw
    assert naming.parse("PolitePuppy_onedir_win64").needs_confirm


def test_rank_puts_unknown_last():
    infos = [naming.parse(n) for n in ("x_noversion", "app_v1.zip", "app_v2.zip")]
    ordered = naming.rank(infos)
    assert ordered[-1].needs_confirm is True
    assert ordered[0].raw == "app_v1.zip"


def test_date_ranks_above_semver():
    assert naming.parse("snap_20261130.zip").key > naming.parse("app_v99.zip").key


def test_categories_detected():
    info = naming.parse("礼貌小狗_Next_v4.2_交付与验收包.zip")
    assert "交付与验收包" in info.categories


def test_date_suffix_is_not_absorbed_into_semver():
    info = naming.parse("polite_puppy_v29_20261130.zip")
    assert info.kind == "v"
    assert info.numbers == (29,)
    assert naming.parse("app_v1.20261130.zip").numbers == (1, 20261130)


@pytest.mark.parametrize("value", ["20261345", "20260230", "20260229"])
def test_invalid_calendar_date_needs_confirmation(value):
    info = naming.parse(f"backup_{value}.zip")
    assert info.kind == "none"
    assert info.needs_confirm is True


def test_invalid_date_suffix_after_semver_needs_confirmation():
    info = naming.parse("app_v29_20260230.zip")
    assert info.kind == "none"
    assert info.needs_confirm is True
    upper = naming.parse("app_V29_20260230.zip")
    assert upper.kind == "none"
    assert upper.needs_confirm is True


def test_valid_date_suffix_after_v_underscore_is_not_a_minor_version():
    info = naming.parse("app_V29_20261130.zip")
    assert info.kind == "v_underscore"
    assert info.numbers == (29,)


def test_non_date_eight_digit_suffix_remains_semver():
    assert naming.parse("app_v29_12345678.zip").numbers == (29, 12345678)


def test_newest_tie_break_is_deterministic():
    names = ["polite_puppy_v29.exe", "polite_puppy_v29.zip", "polite_puppy_v29_onedir"]
    infos = [naming.parse(name) for name in names]
    assert naming.newest(infos) == naming.newest(list(reversed(infos)))
    assert naming.rank(infos) == naming.rank(list(reversed(infos)))
