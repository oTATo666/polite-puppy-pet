# -*- coding: utf-8 -*-
"""礼貌小狗 v2.7 · 超级模式独立扩展插槽（Super Pack Slot）
=======================================================

本模块位于本体中，体积轻量、零外部依赖，**不包含**超级协作扩展包实现代码。
它只负责在运行期探测并热加载用户放入 `01_程序/addons/super_pack/` 的独立扩展包：

  - 空位态（未放入扩展包）：安全返回 installed=False，本体照常低耗运行；
  - 接入态（放入 manifest.json + entry.py）：动态加载扩展包引擎，
    接管超级模式的双路真实模型三态协同与四库记忆能力；
  - 热拔插：支持运行时调用 reload() 随时插入或拔出，不影响本体稳定性。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

SLOT_REL_DIR = Path("addons") / "super_pack"
MANIFEST_NAME = "manifest.json"
ENTRY_NAME = "entry.py"


class SuperPackSlot:
    """超级模式独立扩展插槽管理器。"""

    def __init__(self, app_root: Path, data_root: Path):
        self.app_root = Path(app_root)
        self.data_root = Path(data_root)
        self.slot_dir = self.app_root / SLOT_REL_DIR
        self._manifest: dict[str, Any] = {}
        self._engine: Any = None
        self._error: str = ""
        self.reload()

    def ensure_empty_slot(self) -> Path:
        try:
            self.slot_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return self.slot_dir

    def reload(self) -> dict[str, Any]:
        """重新扫描 addons/super_pack/ 并尝试挂载独立扩展包。"""
        self._manifest = {}
        self._engine = None
        self._error = ""
        self.ensure_empty_slot()

        mpath = self.slot_dir / MANIFEST_NAME
        epath = self.slot_dir / ENTRY_NAME
        if not mpath.is_file() or not epath.is_file():
            return self.status()

        try:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or not manifest.get("id"):
                raise ValueError("manifest.json 缺少有效 id")
            mod_name = "puppy_super_pack_addon"
            sys.modules.pop(mod_name, None)
            spec = importlib.util.spec_from_file_location(mod_name, epath)
            if spec is None or spec.loader is None:
                raise ImportError(f"无法读取入口模块：{epath}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            factory = getattr(mod, "create_super_engine", None)
            if not callable(factory):
                raise AttributeError("entry.py 必须导出 create_super_engine(data_dir, manifest)")
            pack_data = self.data_root / "super_pack_data"
            pack_data.mkdir(parents=True, exist_ok=True)
            self._engine = factory(pack_data, manifest)
            self._manifest = manifest
        except Exception as exc:  # noqa: BLE001
            self._engine = None
            self._manifest = {}
            self._error = str(exc)[:220]
        return self.status()

    @property
    def installed(self) -> bool:
        return self._engine is not None

    def status(self) -> dict[str, Any]:
        if self._engine is not None:
            return {
                "ok": True,
                "installed": True,
                "slot_dir": str(self.slot_dir),
                "id": str(self._manifest.get("id") or ""),
                "name": str(self._manifest.get("name") or "超级协同扩展包"),
                "version": str(self._manifest.get("version") or "1.0.0"),
                "paper_ref": str(self._manifest.get("paper_ref") or ""),
                "capabilities": list(self._manifest.get("capabilities") or []),
                "error": "",
                "tip": f"已接入独立扩展包「{self._manifest.get('name', '')} v{self._manifest.get('version', '1.0.0')}」",
            }
        return {
            "ok": True,
            "installed": False,
            "slot_dir": str(self.slot_dir),
            "id": "",
            "name": "",
            "version": "",
            "paper_ref": "",
            "capabilities": [],
            "error": self._error,
            "tip": (
                f"扩展包加载失败：{self._error}"
                if self._error
                else "超级扩展插槽空位就绪：将独立扩展包解压放入 01_程序/addons/super_pack/ 后点「检测/热重载」即可接入"
            ),
        }

    def run_council(self, task: str, **kwargs) -> dict[str, Any] | None:
        if self._engine is None or not hasattr(self._engine, "run_council"):
            return None
        return self._engine.run_council(task, **kwargs)

    def memory_status(self) -> dict[str, Any]:
        if self._engine is None or not hasattr(self._engine, "memory_status"):
            return {
                "ok": False,
                "installed": False,
                "message": "超级协同扩展包未插入（空位就绪）",
            }
        return self._engine.memory_status()

    def record_shared(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._engine is None or not hasattr(self._engine, "record_shared"):
            return {"ok": False, "installed": False, "message": "超级协同扩展包未插入"}
        return self._engine.record_shared(payload)
