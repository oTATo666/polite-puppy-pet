"""确定性日报模板渲染（严禁把诺言数据送入任何 LLM 提示词）。

Markdown 本地存档 + 手机一屏极简 HTML。§4.4：空板块隐藏、每板块最多 5 条（超出写「另有 N 项」）、
外部文本转义 + 80 字截断、路径仅留最后两级、注明「邮件内不可批准」。
"""
from __future__ import annotations

import html
from typing import Any, Callable

from app.assistant.collectors import base

APPROVAL_NOTE = "邮件内不可批准，请回到工作台或手机页处理。"
DISCLAIMER = "哈希吻合只证明文件与报告一致，不证明门禁设计有效，也不证明代码正确。"


def _truncate(text: str, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _esc(text: str) -> str:
    return html.escape(str(text), quote=True)


def render(data: dict, cfg: dict) -> dict:
    report_cfg = cfg.get("report", {})
    max_items = int(report_cfg.get("max_items_per_section", 5))
    max_chars = int(report_cfg.get("max_field_chars", 80))
    tail = int(report_cfg.get("path_tail_levels", 2))

    def field(value: Any) -> str:
        return _truncate(value, max_chars)

    def path_field(value: Any) -> str:
        return _truncate(base.path_tail(value, tail), max_chars)

    pending = data.get("pending_cards") or []
    quota = data.get("quota") or {}
    verifications = data.get("verifications") or []
    archivable = data.get("archivable") or []
    commitments = data.get("commitments") or []
    fs = data.get("fs") or {}
    usage = data.get("usage") or {}
    tomorrow = data.get("tomorrow") or []

    sections: list[tuple[str, list[str]]] = []

    glance: list[str] = []
    if pending:
        glance.append(f"待审批 {len(pending)} 项")
    if quota:
        est = "（含估算）" if quota.get("has_estimated") else ""
        glance.append(f"额度：{field(quota.get('pill_summary', '未知'))}{est}")
    if commitments:
        glance.append(f"到期承诺 {len(commitments)} 项")
    if verifications:
        bad = sum(1 for v in verifications if v.get("verdict") == "mismatch")
        note = f"（{bad} 个不吻合）" if bad else ""
        glance.append(f"新包 {len(verifications)} 个已验{note}")
    if not glance:
        # 只有"确认在线且确实没有事项"才敢说一切正常；工作台离线时必须显式告警
        glance.append("一切正常" if data.get("promise_online") is not False
                      else "工作台未运行：待审批与额度未采集，其余板块正常")
    sections.append(("一眼看完", glance))

    if pending:
        items = [
            f"{field(c.get('risk_label', '未知'))} · {field(c.get('action', '未知'))} · "
            f"{path_field(c.get('target_display', ''))} · 摘要 {field(c.get('summary_sha256_8', ''))} · "
            f"{field(c.get('status', '未知'))}"
            for c in pending
        ]
        sections.append(("待审批", items))
    elif data.get("promise_online") is False:
        # §4.5 失败显示：采不到 ≠ 没有。静默省略会让"工作台没开"伪装成"今天很干净"。
        sections.append(("待审批", ["工作台未运行（127.0.0.1:7100 无响应），本轮未采集待审批与额度"]))

    if quota:
        est = "（有估算项）" if quota.get("has_estimated") else ""
        sections.append(("AI 额度", [f"今日：{field(quota.get('pill_summary', '未知'))}{est}"]))

    if verifications:
        items = []
        for v in verifications:
            label = v.get("verdict_label", v.get("verdict", "未知"))
            summ = v.get("summary", {})
            bits = []
            if summ.get("l2"):
                bits.append(f"哈希 {summ['l2']}")
            if summ.get("l3"):
                bits.append(f"门禁 {summ['l3']}")
            if summ.get("l4"):
                bits.append(f"源码 {summ['l4']}")
            if summ.get("l5"):
                bits.append(f"提交 {summ['l5']}")
            diffs = v.get("differences") or []
            if diffs:
                bits.append(f"差异 {len(diffs)} 项")
            detail = " · ".join(bits)
            line = f"{path_field(v.get('package', ''))} · {field(label)}"
            if detail:
                line += f" · {detail}"
            items.append(line)
        sections.append(("验包", items))

    if archivable:
        sections.append(("可归档旧版本", [path_field(a) for a in archivable]))

    if commitments:
        sections.append(("承诺", [field(c.get("summary", c) if isinstance(c, dict) else c) for c in commitments]))

    trace: list[str] = []
    if fs:
        trunc = "（扫描已截断）" if fs.get("truncated") else ""
        trace.append(
            f"新增 {fs.get('files_added', 0)} / 修改 {fs.get('files_modified', 0)} · "
            f"新增压缩包 {len(fs.get('new_archives', []))} 个{trunc}"
        )
    if usage.get("has_data"):
        trace.append(
            f"小狗对话 {usage.get('total_calls', 0)} 次：本地 {usage.get('local_count', 0)} / "
            f"云端 {usage.get('cloud_count', 0)} / 回落 {usage.get('fallback_count', 0)}"
        )
    if trace:
        sections.append(("今日痕迹", trace))

    if tomorrow:
        sections.append(("明天别忘", [field(t) for t in tomorrow]))

    subject = _subject(data, pending, quota, commitments, field)
    markdown = _markdown(subject, sections, max_items)
    html_body = _html(subject, sections, max_items, verifications)
    return {"subject": subject, "markdown": markdown, "html": html_body}


def _subject(data, pending, quota, commitments, field: Callable) -> str:
    date_md = str(data.get("report_date", ""))[5:]
    parts: list[str] = []
    if pending:
        parts.append(f"待审批 {len(pending)}")
    if commitments:
        parts.append(f"到期承诺 {len(commitments)}")
    if quota and quota.get("pill_severity") in ("amber", "red"):
        parts.append(f"额度 {field(quota.get('pill_summary', '注意'))}")
    if parts:
        return f"【小狗日报】{date_md} · " + " · ".join(parts)
    if data.get("promise_online") is False:
        # 主题行是手机上唯一能看到的一行，不能在这里谎报"一切正常"
        return f"【小狗日报】{date_md} · 工作台未运行"
    return f"【小狗日报】{date_md} · 一切正常"


def _markdown(subject: str, sections: list[tuple[str, list[str]]], max_items: int) -> str:
    lines = [f"# {_esc(subject)}", ""]
    for title, items in sections:
        if not items:
            continue
        lines.append(f"【{title}】")
        bullet = "· " if title == "一眼看完" else None
        for i, item in enumerate(items[:max_items], 1):
            prefix = bullet if bullet else f"{i}. "
            lines.append(f"{prefix}{_esc(item)}")
        if len(items) > max_items:
            lines.append(f"另有 {len(items) - max_items} 项")
        lines.append("")
    lines.append(f"> {APPROVAL_NOTE}")
    return "\n".join(lines)


def _html(subject: str, sections: list[tuple[str, list[str]]], max_items: int, verifications: list) -> str:
    parts = ['<html><body style="font-family:sans-serif;font-size:14px;max-width:480px">']
    parts.append(f"<h2>{_esc(subject)}</h2>")
    for title, items in sections:
        if not items:
            continue
        parts.append(f"<h3>{_esc(title)}</h3><ul>")
        for item in items[:max_items]:
            parts.append(f"<li>{_esc(item)}</li>")
        if len(items) > max_items:
            parts.append(f"<li>另有 {len(items) - max_items} 项</li>")
        parts.append("</ul>")
        if title == "验包" and verifications:
            parts.append(f"<p><small>{_esc(DISCLAIMER)}</small></p>")
    parts.append(f"<p><em>{_esc(APPROVAL_NOTE)}</em></p>")
    parts.append("</body></html>")
    return "\n".join(parts)