# -*- coding: utf-8 -*-
"""礼帽小狗 · 规划器接口（AG-2 / Agent 2.0）
=============================================

规划器回答一个问题：**这句话要不要动手、动哪个工具、参数是什么**。

接口（所有规划器共用）：
    plan(text: str) -> dict   # {"tool": str, "args": dict, "reason": str}

实现：
  · RulePlanner —— 规则路由（从 main.py::_agent_plan **原样搬来**）。
    确定性、可离线、可单测；默认模式（agentPlanner 默认 rule），
    对原有用例 100% 保持（对照测试锁死）。
  · ModelPlanner —— 模型规划（AG-3，model_planner.py），规则工具同一个接口。

main.py::_agent_plan 变成兼容壳（调 RulePlanner），旧调用点行为不变。
"""

from __future__ import annotations

import re


# 允许由规则自动规划的工具（全部只读）——从 main.py 搬来，保持一致
RULE_ALLOWED_TOOLS = ("fs_read", "fs_list", "mem_search", "mem_stats")

_FILE_EXT = (r"(?:txt|md|json|jsonl|log|py|html?|css|js|csv|tsv|ini|cfg"
             r"|bat|cmd|ps1|ya?ml|sql)")

# "你还记得…吗" 里要剥掉的套话，剩下的才算搜索词
_MEM_STRIP = re.compile(
    r"你还记得|你记不记得|还记得|帮我回忆|回忆一下|回想一下|搜一下记忆|"
    r"查一下记忆|记忆里有没有|记忆库里有没有|记得|吗|呢|吧|啊|呀")



# R6-A：电脑控制规则（否定闸 + 语音区分 + 白名单应用词表）
_PC_NEG = re.compile(r"怎么|如何|怎样|为什么|为啥|什么意思|教我|原理|快捷键|在哪|哪里|如果|假如")
_PC_SELF_VOICE = re.compile(r"你的声音|你说话|你的语音|语音|朗读|克隆|音色")
_PC_APP_MAP = {
    "记事本": "notepad.exe", "notepad": "notepad.exe",
    "计算器": "calc.exe", "calc": "calc.exe",
    "画图": "mspaint.exe", "mspaint": "mspaint.exe",
    "资源管理器": "explorer.exe", "explorer": "explorer.exe",
    "浏览器": "msedge.exe", "edge": "msedge.exe",
}
_PC_URL_RE = re.compile(
    r"(?:打开|访问|去|看看|瞅瞅)\s*(?:网页|网址|链接|网站)?\s*[「『\"']?"
    r"(https?://[^\s「」『』\"'，。！？]+)", re.I)


def _plan_pc_url_first(t: str) -> dict | None:
    """必须放在 RulePlanner 最前面（仅当文本含 http(s):// 时），防止规则 1 误判 .py/.html。"""
    if not t or _PC_NEG.search(t) or not re.search(r"https?://", t, re.I):
        return None
    m = _PC_URL_RE.search(t)
    if m:
        return {"tool": "pc_open_url", "args": {"url": m.group(1)}, "reason": "要开网页"}
    return None


def _plan_pc(t: str) -> dict | None:
    """电脑控制规则（追加在现有 4 条规则之后；不为 pc_open_path 写规则）。"""
    if not t or _PC_NEG.search(t):
        return None

    # 锁屏（先于音量：避免复合句被静默当成静音）
    if re.search(r"锁屏|锁定(?:电脑|屏幕)|锁一下(?:电脑|屏)", t) and not re.search(r"壁纸|设置|时间|解锁", t):
        return {"tool": "pc_lock_screen", "args": {}, "reason": "要锁屏"}

    # 截图
    if re.search(r"截(?:个|一?张|一下|下)?(?:屏|图)|屏幕截图|截屏", t):
        return {"tool": "pc_screenshot", "args": {}, "reason": "要截屏"}

    # 剪贴板（读）
    if re.search(r"剪贴板|剪切板", t) and re.search(r"读|看|查|瞅|里面|里是|是什么|有什么|内容", t):
        return {"tool": "pc_clipboard_read", "args": {}, "reason": "要读剪贴板"}

    # 音量（说的是小狗自己的声音时不动电脑音量）
    if not _PC_SELF_VOICE.search(t):
        if re.search(r"静音|电脑.{0,3}(?:关掉|关了|关).{0,2}声音", t):
            return {"tool": "pc_volume", "args": {"action": "mute"}, "reason": "要静音"}
        if re.search(r"(?:音量|声音)(?:调|开)?(?:小|低)(?:一点|些|点)?|调(?:小|低)(?:一点)?(?:音量|声音)|小声(?:一?点)", t):
            return {"tool": "pc_volume", "args": {"action": "down"}, "reason": "要调小音量"}
        if re.search(r"(?:音量|声音)(?:调|开)?(?:大|高)(?:一点|些|点)?|调(?:大|高)(?:一点)?(?:音量|声音)|大声(?:一?点)", t):
            return {"tool": "pc_volume", "args": {"action": "up"}, "reason": "要调大音量"}

    # 系统状态
    if re.search(r"看|查|瞅|检查", t) and re.search(
            r"内存|CPU|cpu|磁盘空间|硬盘空间|显卡|电脑状态|系统状态|电脑配置|占用", t):
        return {"tool": "pc_sys_info", "args": {}, "reason": "要看电脑状态"}

    # 打开应用（只认白名单常见词；最终白名单仍由 main.py allow_apps 决定）
    m = re.search(
        r"(?:打开|启动|开一?下)\s*(记事本|计算器|画图|资源管理器|浏览器|notepad|calc|mspaint|explorer|edge)(?![\w.])",
        t, re.I)
    if m:
        return {"tool": "pc_open_app", "args": {"app": _PC_APP_MAP[m.group(1).lower()]},
                "reason": "要开应用"}
    return None


class RulePlanner:
    """规则路由（确定性）。默认规划器；不联网、不调模型、行为逐条可对照。"""

    name = "rule"

    def plan(self, text: str) -> dict:
        return self._plan(str(text or ""))

    def _plan(self, text: str) -> dict:
        """原样搬自 main.py::_agent_plan（AG-2）。对照测试逐条锁死。"""
        t = text.strip()
        if not t:
            return {"tool": "", "args": {}, "reason": "空文本"}
        if len(t) > 200:
            return {"tool": "", "args": {}, "reason": "太长，按闲聊处理"}

        # 0) R6-A：明确 http(s):// 网页链接优先于读文件规则（防 .py/.html 误判）
        pc_url = _plan_pc_url_first(t)
        if pc_url is not None:
            return pc_url

        # 1) 读文件：必须出现带扩展名的文件名，才认为是要读文件
        #    路径里允许出现单/双引号（Windows 用户名里真的可能有，比如 o'brien）
        m = re.search(
            r"(?:读一下|读读|读|打开|看看|看一下|瞅瞅|翻翻)\s*[「『\"']?"
            r"([^\s「」『』，。]+?\.(?:" + _FILE_EXT + r"))", t, re.I)
        if m:
            return {"tool": "fs_read", "args": {"path": m.group(1).strip("\"'「」『』")},
                    "reason": "要读文件"}

        # 1b) 没有常规扩展名、但一看就是密钥/配置的文件：.ssh/config、id_rsa、.env。
        #     这些位置会被安全层一票否决；路由必须能走到那一步，给出明确的"不给读"，
        #     而不是当成闲聊——用户说了"读一下"，沉默是最糟的反馈。
        m_s = re.search(
            r"(?:读一下|读读|读|打开|看看|看一下|瞅瞅|翻翻)\s*[「『\"']?"
            r"([^\s「」『』，。]*[\\/](?:config|id_rsa|id_ed25519|known_hosts"
            r"|credentials|\.env|hosts))", t, re.I)
        if m_s:
            return {"tool": "fs_read", "args": {"path": m_s.group(1).strip("\"'「」『』")},
                    "reason": "要读密钥/配置文件"}

        # 2) 列目录：认"列一下 / 有哪些文件 / 目录里有什么"
        if re.search(r"列一下|列个|列出|有哪些文件|有什么文件|目录里有什么|"
                     r"文件夹里有什么|看看目录|列目录|目录下有什么", t):
            mp = re.search(r"([A-Za-z]:[\\/][^\s，。、]*|[^\s，。、]*\\[^\s，。、]+)", t)
            return {"tool": "fs_list", "args": {"path": mp.group(1) if mp else "."},
                    "reason": "要看目录"}

        # 3) 记忆统计
        if re.search(r"记忆库里?有多|记忆库有多|多少条记忆|记住多少|记了多少|"
                     r"记忆库状态|记忆统计|存了多少条", t):
            return {"tool": "mem_stats", "args": {}, "reason": "问记忆库规模"}

        # 4) 记忆搜索（放最后：前面几条都可能带"记得"字样）
        if re.search(r"你还记得|你记不记得|还记得|帮我回忆|回忆一下|回想一下|"
                     r"搜一下记忆|查一下记忆|记忆里有没有|记忆库里有没有", t):
            kw = _MEM_STRIP.sub(" ", t)
            kw = re.sub(r"[\s？?。！!，,、；;：:「」『』\"']+", " ", kw).strip()
            return {"tool": "mem_search", "args": {"q": kw[:30] or t[:20]},
                    "reason": "要翻记忆库"}

        # 5) R6-A：电脑控制规则（追加在现有 4 条规则之后，不抢占读文件/列目录/记忆）
        pc_hit = _plan_pc(t)
        if pc_hit is not None:
            return pc_hit

        return {"tool": "", "args": {}, "reason": "不需要动手"}


def rule_planner() -> RulePlanner:
    return RulePlanner()
