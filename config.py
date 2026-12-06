"""FES 项目全局工作区与场景默认配置。

直接修改本文件中的 ``WORKSPACE``、``RUNTIME``、``SCENE`` 即可统一切换所有入口程序
的默认工作区与场景；运行入口程序时若通过命令行参数显式指定了 ``--workspace``、
``--runtime``、``--scene``，则优先使用命令行指定值，未指定时才使用本文件配置值。

统一数据库路径结构：
    <WORKSPACE>/<RUNTIME>/<SCENE>/sqldb/fes/<role_db>.db
"""
from __future__ import annotations

from pathlib import Path

# 仓库根目录，用于将相对路径形式的 WORKSPACE 解析为绝对路径
REPO_ROOT = Path(__file__).resolve().parent

# 默认工作区根目录（支持 Path 或字符串；若为相对路径则相对于仓库根目录解析）
WORKSPACE: Path | str = REPO_ROOT.parent / "workspace"

# 默认运行态名称，例如 realtime / simulation
RUNTIME: str = "realtime"

# 默认场景名称，例如 qinling
SCENE: str = "qinling"


def get_workspace_root() -> Path:
    """动态读取并返回规范化后的默认工作区根目录。"""
    raw = WORKSPACE
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise ValueError("config.WORKSPACE 不能为空")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path.resolve()


def get_runtime_name() -> str:
    """动态读取并返回默认运行态名称。"""
    if not isinstance(RUNTIME, str) or not RUNTIME.strip():
        raise ValueError("config.RUNTIME 必须为非空字符串")
    return RUNTIME


def get_scene_name() -> str:
    """动态读取并返回默认场景名称。"""
    if not isinstance(SCENE, str) or not SCENE.strip():
        raise ValueError("config.SCENE 必须为非空字符串")
    return SCENE
