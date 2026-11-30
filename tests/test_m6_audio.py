"""M6 音频中枢内核：播放调度状态机 + 素材清单校验 + 发布包守卫。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.audio import controller as pc
from app.audio import manifest as mf


# ---------------- 播放调度 ----------------

def _track(tid="a", prio=0):
    return pc.Track(tid, f"/music/{tid}.mp3", prio)


def test_empty_path_rejected():
    with pytest.raises(ValueError):
        pc.Track("x", "")


def test_submit_when_idle_starts_immediately():
    c = pc.PlaybackController()
    ev = c.submit(_track("a"))
    assert ev.action == pc.ACTION_START
    assert c.state == pc.STATE_PLAYING and c.current.track_id == "a"


def test_lower_priority_is_queued_not_preempted():
    c = pc.PlaybackController()
    c.submit(_track("music", prio=0))
    ev = c.submit(_track("chat", prio=0))
    assert ev.action == pc.ACTION_QUEUED
    assert [t.track_id for t in c.queue] == ["chat"]


def test_higher_priority_preempts_current():
    c = pc.PlaybackController()
    c.submit(_track("music", prio=0))
    ev = c.submit(_track("alarm", prio=10))
    assert ev.action == pc.ACTION_PREEMPT
    assert c.current.track_id == "alarm"


def test_queue_is_bounded():
    c = pc.PlaybackController(queue_limit=2)
    c.submit(_track("playing"))
    c.submit(_track("q1"))
    c.submit(_track("q2"))
    ev = c.submit(_track("q3"))
    assert ev.action == pc.ACTION_REJECT
    assert len(c.queue) == 2


def test_finish_plays_highest_priority_next():
    """队列内按优先级出队：当前曲优先级最高（5），后来的 1/3 只能排队。"""
    c = pc.PlaybackController()
    c.submit(_track("playing", prio=5))
    c.submit(_track("low", prio=1))
    c.submit(_track("mid", prio=3))
    assert [t.track_id for t in c.queue] == ["mid", "low"], "入队时就应按优先级排好"
    ev = c.finish()
    assert ev.action == pc.ACTION_NEXT and ev.track.track_id == "mid"


def test_equal_priority_never_preempts():
    """同优先级必须排队，不能抢占——否则两首音乐互相打断。"""
    c = pc.PlaybackController()
    c.submit(_track("first", prio=2))
    ev = c.submit(_track("second", prio=2))
    assert ev.action == pc.ACTION_QUEUED and c.current.track_id == "first"


def test_finish_on_empty_returns_idle():
    c = pc.PlaybackController()
    c.submit(_track("only"))
    ev = c.finish()
    assert ev.action == pc.ACTION_STOP
    assert c.state == pc.STATE_IDLE and c.current is None


def test_pause_and_resume_only_in_right_state():
    c = pc.PlaybackController()
    assert c.pause().reason.endswith("忽略"), "空闲时暂停应被忽略"
    c.submit(_track())
    assert c.pause().action == pc.ACTION_PAUSE and c.state == pc.STATE_PAUSED
    assert c.resume().action == pc.ACTION_RESUME and c.state == pc.STATE_PLAYING


def test_interrupt_stops_and_clears_queue():
    c = pc.PlaybackController()
    c.submit(_track("music"))
    c.submit(_track("queued"))
    ev = c.interrupt(reason="急停")
    assert ev.action == pc.ACTION_STOP and "急停" in ev.reason
    assert c.state == pc.STATE_IDLE and c.queue == []


def test_snapshot_shape():
    c = pc.PlaybackController()
    c.submit(_track("a"))
    c.submit(_track("b"))
    s = c.snapshot()
    assert s["state"] == pc.STATE_PLAYING and s["current"] == "a" and s["queue"] == ["b"]


# ---------------- 清单校验 / 发布包守卫 ----------------

def _write_voice_manifest(root: Path, entries: list[dict]):
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(json.dumps({"voices": entries}, ensure_ascii=False), encoding="utf-8")


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_valid_voice_manifest_passes(tmp_path):
    root = tmp_path / "voices"
    root.mkdir()
    wav = root / "ref.wav"
    wav.write_bytes(b"RIFF....")
    _write_voice_manifest(root, [{"id": "xiaogou", "ref_wav": "ref.wav", "sha256": _sha(wav)}])
    assert mf.validate_voices(root) == []


def test_missing_ref_file_is_error(tmp_path):
    root = tmp_path / "voices"
    _write_voice_manifest(root, [{"id": "x", "ref_wav": "nope.wav", "sha256": "0" * 64}])
    codes = [i.code for i in mf.validate_voices(root)]
    assert "file_missing" in codes and mf.has_blocking_issue(mf.validate_voices(root))


def test_hash_mismatch_is_error(tmp_path):
    root = tmp_path / "voices"
    root.mkdir()
    (root / "ref.wav").write_bytes(b"AAA")
    _write_voice_manifest(root, [{"id": "x", "ref_wav": "ref.wav", "sha256": "0" * 64}])
    assert [i.code for i in mf.validate_voices(root)] == ["hash_mismatch"]


def test_absolute_path_rejected(tmp_path):
    root = tmp_path / "voices"
    _write_voice_manifest(root, [{"id": "x", "ref_wav": "C:/abs/ref.wav", "sha256": "0" * 64}])
    assert "absolute_path" in [i.code for i in mf.validate_voices(root)]


def test_duplicate_voice_id_rejected(tmp_path):
    root = tmp_path / "voices"
    root.mkdir()
    (root / "a.wav").write_bytes(b"A")
    entry = {"id": "dup", "ref_wav": "a.wav", "sha256": _sha(root / "a.wav")}
    _write_voice_manifest(root, [entry, dict(entry)])
    assert "duplicate_id" in [i.code for i in mf.validate_voices(root)]


def test_empty_manifest_is_error(tmp_path):
    root = tmp_path / "voices"
    _write_voice_manifest(root, [])
    assert [i.code for i in mf.validate_voices(root)] == ["empty"]


def test_broken_manifest_json(tmp_path):
    root = tmp_path / "voices"
    root.mkdir()
    (root / "manifest.json").write_text("{not json", encoding="utf-8")
    assert [i.code for i in mf.validate_voices(root)] == ["manifest_broken"]


def test_missing_manifest_is_warn_not_error(tmp_path):
    issues = mf.validate_voices(tmp_path / "nothing")
    assert issues[0].level == mf.LEVEL_WARN
    assert mf.has_blocking_issue(issues) is False


def test_valid_song_manifest(tmp_path):
    root = tmp_path / "songs"
    root.mkdir()
    (root / "ivory.mp3").write_bytes(b"ID3")
    (root / "manifest.json").write_text(
        json.dumps({"songs": [{"id": "ivory", "title": "IVORY TOWER", "file": "ivory.mp3"}]}, ensure_ascii=False),
        encoding="utf-8")
    assert mf.validate_songs(root) == []


def test_packaging_guard_flags_library():
    names = [
        "repo/app/main.py",
        "user_data/songs/ivory.mp3",
        "user_data/voices/ref.wav",
        "docs/readme.md",
        "extra/demo.mp3",
    ]
    bad = mf.packaging_violations(names)
    assert "user_data/songs/ivory.mp3" in bad
    assert "user_data/voices/ref.wav" in bad
    assert "extra/demo.mp3" in bad
    assert "repo/app/main.py" not in bad


def test_packaging_guard_passes_clean_tree():
    assert mf.packaging_violations(["repo/app/audio/controller.py", "docs/a.md"]) == []


def test_preempted_track_requeued_at_original_priority():
    """2026-11-30 拍板：抢占后原曲按原优先级回到队列，提醒播完自动续播。"""
    c = pc.PlaybackController()
    c.submit(_track("music", prio=0))
    ev = c.submit(_track("alarm", prio=10))
    assert ev.action == pc.ACTION_PREEMPT
    assert "回到队列" in ev.reason
    assert [t.track_id for t in c.queue] == ["music"]
    nxt = c.finish()
    assert nxt.action == pc.ACTION_NEXT and nxt.track.track_id == "music", "提醒播完应续播原曲"


def test_requeued_track_keeps_order_by_priority():
    """回队也要按优先级排：原曲 3 分，队列里已有 2 分项 → 原曲先播。"""
    c = pc.PlaybackController()
    c.submit(_track("music", prio=3))
    c.submit(_track("waiting", prio=2))
    c.submit(_track("alarm", prio=10))
    assert [t.track_id for t in c.queue] == ["music", "waiting"]
    assert c.finish().track.track_id == "music"


def test_requeue_evicts_lowest_when_queue_full():
    """队列满时挤掉最低优先级项给原曲腾位。"""
    c = pc.PlaybackController(queue_limit=1)
    c.submit(_track("music", prio=5))
    c.submit(_track("low", prio=4))          # 占满队列
    ev = c.submit(_track("alarm", prio=10))  # 抢占 music，music(5) > low(4)
    assert "回到队列" in ev.reason
    assert [t.track_id for t in c.queue] == ["music"]


def test_requeue_gives_up_when_original_is_lowest():
    """原曲优先级不高于队列最低项时，宁可丢它也不挤掉更重要的待播项。"""
    c = pc.PlaybackController(queue_limit=1)
    c.submit(_track("music", prio=0))
    c.submit(_track("same", prio=0))
    ev = c.submit(_track("alarm", prio=10))
    assert "未能回队" in ev.reason
    assert [t.track_id for t in c.queue] == ["same"]


def test_interrupt_never_requeues():
    """急停是"清场"，与抢占不同：不保留任何待播项。"""
    c = pc.PlaybackController()
    c.submit(_track("music", prio=0))
    c.submit(_track("alarm", prio=10))       # music 回队
    c.interrupt(reason="急停")
    assert c.queue == [] and c.current is None and c.state == pc.STATE_IDLE


