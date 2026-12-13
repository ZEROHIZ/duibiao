"""
config_store.py
核心职责：提供线程安全、原子写入与自动备份恢复的 data/config.json 读写工具，
防止多线程/多模块并发读写 config.json 时发生截断空读并覆盖丢失用户配置。
"""

import json
import os
import shutil
import threading
from typing import Any, Dict

CONFIG_LOCK = threading.RLock()


def _bak_path(path: str) -> str:
    return f"{path}.bak"


def read_config_dict(path: str, *, raise_on_corrupt: bool = False) -> Dict[str, Any]:
    """在全局锁保护下读取 config.json；若主文件损坏则尝试从 .bak 自动恢复。"""
    with CONFIG_LOCK:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception as e:
                bak = _bak_path(path)
                if os.path.exists(bak):
                    try:
                        with open(bak, "r", encoding="utf-8") as bf:
                            bak_data = json.load(bf)
                        if isinstance(bak_data, dict):
                            print(f"[ConfigStore] 主配置损坏 ({e})，已从备份 {bak} 自动恢复")
                            write_config_dict(path, bak_data)
                            return bak_data
                    except Exception:
                        pass
                if raise_on_corrupt:
                    raise RuntimeError(f"配置文件解析失败且无法从备份恢复: {e}") from e
                print(f"[ConfigStore] 读取配置失败 ({path}): {e}")
                return {}
        return {}


def write_config_dict(path: str, data: Dict[str, Any]) -> bool:
    """在全局锁保护下原子写入 config.json（先写临时文件再 os.replace，并维护 .bak 备份）。"""
    with CONFIG_LOCK:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            # 写入前若现有主文件合法，先同步一份 .bak 容灾备份
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as rf:
                        cur = json.load(rf)
                    if isinstance(cur, dict) and cur:
                        shutil.copy2(path, _bak_path(path))
                except Exception:
                    pass

            with open(tmp_path, "w", encoding="utf-8") as tf:
                json.dump(data, tf, ensure_ascii=False, indent=4)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_path, path)
            return True
        except Exception as e:
            print(f"[ConfigStore] 原子写入配置失败 ({path}): {e}")
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            return False


def update_config_dict(path: str, updates: Dict[str, Any]) -> Dict[str, Any]:
    """在全局锁保护下原子化执行 读取 -> 合并 updates -> 原子写回。"""
    with CONFIG_LOCK:
        cfg = read_config_dict(path, raise_on_corrupt=True)
        cfg.update(updates)
        if not write_config_dict(path, cfg):
            raise RuntimeError("写入配置文件失败")
        return cfg

