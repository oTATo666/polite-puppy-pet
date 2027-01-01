"""Round 2 polish regression tests for PolitePuppyNext v4.3.0."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

from addons.super_pack.memory_store import TriformMemoryHub
from puppy_agent.plugins.memory import MemoryToolsPlugin

REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_inline_scripts(html_text: str) -> list[str]:
    scripts: list[str] = []
    marker = "<script>"
    end_marker = "</script>"
    idx = 0
    while True:
        start = html_text.find(marker, idx)
        if start < 0:
            break
        end = html_text.find(end_marker, start + len(marker))
        if end < 0:
            break
        scripts.append(html_text[start + len(marker):end])
        idx = end + len(end_marker)
    return scripts


def test_memory_plugin_missing_db_graceful(tmp_path: Path) -> None:
    class DummyCtx:
        data_dir = tmp_path / "empty_mem"
        config: dict[str, object] = {}

    plugin = MemoryToolsPlugin()
    plugin.ctx = DummyCtx()

    res_search = plugin._search({"q": "测试"})
    assert res_search["ok"] is True
    assert res_search["count"] == 0
    assert res_search["items"] == []

    res_stats = plugin._stats({})
    assert res_stats["ok"] is True
    assert res_stats["initialized"] is False
    assert res_stats["stats"] == {"episodes": 0, "facts": 0, "relations": 0}

    res_forget = plugin._forget({"id": 1, "type": "episode"})
    assert res_forget["ok"] is False
    assert not (tmp_path / "empty_mem" / "记忆" / "memory.db").exists()


def test_triform_memory_wal_and_reinforcement(tmp_path: Path) -> None:
    hub = TriformMemoryHub(tmp_path / "triform")
    db_path = tmp_path / "triform" / "academy_personal.db"
    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    assert str(mode).lower() == "wal"

    first = hub.add_personal_gated("academy", "偏好", "以后记住回答尽量简短直接", kind="writing_pref")
    assert first["written"] is True

    dup = hub.add_personal_gated("academy", "偏好", "以后记住回答尽量简短直接", kind="writing_pref")
    assert dup["decision"] == "merge_or_skip"
    assert dup["written"] is False
    assert dup.get("reinforced_id") is not None

    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT access_count, importance FROM personal_memories WHERE id = ?",
            (dup["reinforced_id"],),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert int(row[0]) >= 1
    assert float(row[1]) > float(first["score"])


def test_pet_html_round2_polish_and_syntax() -> None:
    text = (REPO_ROOT / "app" / "pet_shell" / "ui" / "pet.html").read_text(encoding="utf-8")
    assert "const sameFrame =" in text
    assert 'if (e.key === "Escape")' in text
    assert "syncUiState({ bubble_visible: false })" in text
    assert "@keyframes ppn-breathe" in text
    assert "#stage.paused #pet-img" in text
    assert "prefers-reduced-motion: reduce" in text

    if shutil.which("node"):
        for script in _extract_inline_scripts(text):
            proc = subprocess.run(
                ["node", "--check"],
                input=script,
                text=True,
                encoding="utf-8",
                capture_output=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr


def test_panel_html_chat_ux_polish_and_syntax() -> None:
    text = (REPO_ROOT / "app" / "pet_shell" / "ui" / "panel.html").read_text(encoding="utf-8")
    assert "let chatSending = false;" in text
    assert "chat-thinking" in text
    assert "sentHistory" in text
    assert 'e.key === "ArrowUp"' in text
    assert 'e.key === "Escape"' in text

    if shutil.which("node"):
        for script in _extract_inline_scripts(text):
            proc = subprocess.run(
                ["node", "--check"],
                input=script,
                text=True,
                encoding="utf-8",
                capture_output=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr


def test_frozen_safety_unchanged() -> None:
    frozen = json.loads((REPO_ROOT / "FROZEN_SHA256.json").read_text(encoding="utf-8"))
    for rel, expected in frozen.items():
        p = REPO_ROOT / rel
        if p.is_file():
            actual = hashlib.sha256(p.read_bytes()).hexdigest()
            assert actual == expected, f"Frozen file modified: {rel}"
