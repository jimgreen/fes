"""scdfe_c 单通道主备双 IP 切换状态与人工切换指令持久化模块。"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import sqlite3
import time
from typing import Any


DUAL_IP_TABLES = {
    "iec104": "fes_channel_iec104_define",
    "modbus-tcp": "fes_channel_modbus_tcp_define",
    "bacnet": "fes_channel_bacnet_define",
}

FAILOVER_SCHEMA = """
CREATE TABLE IF NOT EXISTS _scada_channel_failover (
    rtu_id INTEGER PRIMARY KEY,
    active_role TEXT NOT NULL DEFAULT 'primary',
    active_host TEXT NOT NULL DEFAULT '',
    active_port INTEGER NOT NULL DEFAULT 0,
    target_role TEXT NOT NULL DEFAULT '',
    requested_seq INTEGER NOT NULL DEFAULT 0,
    applied_seq INTEGER NOT NULL DEFAULT 0,
    switch_reason TEXT NOT NULL DEFAULT '',
    switch_time INTEGER NOT NULL DEFAULT 0,
    switch_count INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);
"""


def _now_ms() -> int:
    return int(time.time() * 1000)


def ensure_failover_table(connection: sqlite3.Connection) -> None:
    """幂等创建内部主备双 IP 切换状态表（不参与主业务表指纹校验，保留外层事务）。"""
    connection.execute(FAILOVER_SCHEMA)


def validate_backup_endpoint(
    backup_host: Any,
    backup_port: Any = 0,
    failover_threshold: Any = 2,
) -> tuple[str, int, int]:
    """校验备用 IP / 备用端口 / 连续失败切换阈值。"""
    host = "" if backup_host is None else str(backup_host).strip()
    if host:
        # 允许合法 IPv4/IPv6 或标准主机名，禁止含空白或非法控制字符
        if any(ch.isspace() for ch in host):
            raise ValueError("backup_host 不能包含空白字符")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not all(ch.isalnum() or ch in ".-_" for ch in host):
                raise ValueError(f"backup_host 格式无效：{host}")
    if backup_port is None or backup_port == "":
        port = 0
    elif isinstance(backup_port, bool):
        raise ValueError("backup_port 必须为整数")
    else:
        try:
            port = int(str(backup_port).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError("backup_port 必须为整数") from exc
        if port < 0 or port > 65535:
            raise ValueError("backup_port 必须在 0 到 65535 之间（0 表示沿用主端口）")

    if failover_threshold is None or failover_threshold == "":
        threshold = 2
    elif isinstance(failover_threshold, bool):
        raise ValueError("failover_threshold 必须为整数")
    else:
        try:
            threshold = int(str(failover_threshold).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError("failover_threshold 必须为整数") from exc
        if threshold < 1 or threshold > 100:
            raise ValueError("failover_threshold 必须在 1 到 100 之间")
    return host, port, threshold


@dataclass(frozen=True)
class DualEndpointConfig:
    """单个 RTU 通道的主备双 IP 配置快照。"""
    rtu_id: int
    channel_id: int
    channel_type: str
    primary_host: str
    primary_port: int
    backup_host: str = ""
    backup_port: int = 0
    failover_threshold: int = 2

    @property
    def enabled(self) -> bool:
        return bool(self.backup_host)

    @property
    def effective_backup_port(self) -> int:
        return self.backup_port if self.backup_port > 0 else self.primary_port

    def endpoint_for(self, role: str) -> tuple[str, int]:
        if role == "backup" and self.enabled:
            return self.backup_host, self.effective_backup_port
        return self.primary_host, self.primary_port

    def label_for(self, role: str) -> str:
        host, port = self.endpoint_for(role)
        if not host:
            return ""
        return f"{host}:{port}" if port > 0 else host


def read_dual_endpoint_config(
    connection: sqlite3.Connection,
    rtu_id: int,
) -> DualEndpointConfig | None:
    """从通道参数表读取指定 RTU 的主备双 IP 配置（兼容无新列的旧表）。"""
    row = connection.execute(
        "SELECT rtu_id, channel_id, channel_type FROM fes_rtu_define WHERE rtu_id=?",
        (int(rtu_id),),
    ).fetchone()
    if row is None:
        return None
    channel_id = int(row["channel_id"])
    channel_type = str(row["channel_type"] or "").strip().lower()
    table = DUAL_IP_TABLES.get(channel_type)
    if not table:
        return DualEndpointConfig(
            rtu_id=int(rtu_id),
            channel_id=channel_id,
            channel_type=channel_type,
            primary_host="",
            primary_port=0,
        )
    cols = {r[1] for r in connection.execute(f"PRAGMA table_info({table})").fetchall()}
    if not cols:
        return None
    param = connection.execute(
        f"SELECT * FROM {table} WHERE channel_id=?",
        (channel_id,),
    ).fetchone()
    if param is None:
        return DualEndpointConfig(
            rtu_id=int(rtu_id),
            channel_id=channel_id,
            channel_type=channel_type,
            primary_host="",
            primary_port=0,
        )
    primary_host = str(param["remote_host"] or "").strip() if "remote_host" in cols else ""
    primary_port = int(param["remote_port"] or 0) if "remote_port" in cols else 0
    backup_host = str(param["backup_host"] or "").strip() if "backup_host" in cols else ""
    backup_port = int(param["backup_port"] or 0) if "backup_port" in cols else 0
    threshold = int(param["failover_threshold"] or 2) if "failover_threshold" in cols else 2
    return DualEndpointConfig(
        rtu_id=int(rtu_id),
        channel_id=channel_id,
        channel_type=channel_type,
        primary_host=primary_host,
        primary_port=primary_port,
        backup_host=backup_host,
        backup_port=backup_port,
        failover_threshold=max(1, threshold),
    )


def read_failover_states(
    connection: sqlite3.Connection,
    rtu_ids: list[int] | None = None,
) -> dict[int, dict[str, Any]]:
    """批量只读查询 _scada_channel_failover 表，不存在时返回空字典。"""
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_scada_channel_failover'"
    ).fetchone()
    if exists is None:
        return {}
    if rtu_ids is not None:
        ids = [int(r) for r in rtu_ids]
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        rows = connection.execute(
            f"SELECT * FROM _scada_channel_failover WHERE rtu_id IN ({marks})",
            ids,
        ).fetchall()
    else:
        rows = connection.execute("SELECT * FROM _scada_channel_failover").fetchall()
    return {int(row["rtu_id"]): dict(row) for row in rows}


def read_dual_endpoint_configs(
    connection: sqlite3.Connection,
    rtu_rows: list[dict[str, Any]],
) -> dict[int, DualEndpointConfig]:
    """批量查询一批 RTU 的主备双 IP 配置，用于 Web 状态列表零 N+1 查询。"""
    by_type: dict[str, list[tuple[int, int]]] = {}
    for row in rtu_rows:
        ctype = str(row.get("channel_type") or "").strip().lower()
        if ctype in DUAL_IP_TABLES and row.get("rtu_id") is not None and row.get("channel_id") is not None:
            by_type.setdefault(ctype, []).append((int(row["rtu_id"]), int(row["channel_id"])))
    result: dict[int, DualEndpointConfig] = {}
    for ctype, pairs in by_type.items():
        table = DUAL_IP_TABLES[ctype]
        cols = {r[1] for r in connection.execute(f"PRAGMA table_info({table})").fetchall()}
        if not cols:
            continue
        cids = sorted({cid for _, cid in pairs})
        marks = ",".join("?" for _ in cids)
        params = {
            int(r["channel_id"]): dict(r)
            for r in connection.execute(f"SELECT * FROM {table} WHERE channel_id IN ({marks})", cids).fetchall()
        }
        for rid, cid in pairs:
            p = params.get(cid, {})
            result[rid] = DualEndpointConfig(
                rtu_id=rid,
                channel_id=cid,
                channel_type=ctype,
                primary_host=str(p.get("remote_host") or "").strip(),
                primary_port=int(p.get("remote_port") or 0),
                backup_host=str(p.get("backup_host") or "").strip() if "backup_host" in cols else "",
                backup_port=int(p.get("backup_port") or 0) if "backup_port" in cols else 0,
                failover_threshold=max(1, int(p.get("failover_threshold") or 2)) if "failover_threshold" in cols else 2,
            )
    return result


def request_manual_switch(
    connection: sqlite3.Connection,
    rtu_id: int,
    target_role: str,
    *,
    reason: str = "人工切换",
) -> dict[str, Any]:
    """登记一次人工主/备 IP 切换指令，由运行中的 ChannelWorker 实时消费执行。"""
    role = str(target_role or "").strip().lower()
    if role not in ("primary", "backup"):
        raise ValueError("target 必须为 primary 或 backup")
    cfg = read_dual_endpoint_config(connection, rtu_id)
    if cfg is None:
        raise KeyError(f"RTU {rtu_id} 不存在")
    if not cfg.enabled:
        raise ValueError(f"RTU {rtu_id} 尚未配置备用 IP（backup_host），无法切换")
    ensure_failover_table(connection)
    now = _now_ms()
    prev = connection.execute(
        "SELECT * FROM _scada_channel_failover WHERE rtu_id=?",
        (int(rtu_id),),
    ).fetchone()
    next_seq = (int(prev["requested_seq"]) + 1) if prev is not None else 1
    active_role = str(prev["active_role"]) if prev is not None else "primary"
    active_host, active_port = cfg.endpoint_for(active_role)
    if prev is None:
        connection.execute(
            "INSERT INTO _scada_channel_failover "
            "(rtu_id, active_role, active_host, active_port, target_role, requested_seq, applied_seq, switch_reason, switch_time, switch_count, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, 0, 0, ?)",
            (int(rtu_id), active_role, active_host, active_port, role, next_seq, reason, now),
        )
    else:
        connection.execute(
            "UPDATE _scada_channel_failover "
            "SET target_role=?, requested_seq=?, switch_reason=?, updated_at=? WHERE rtu_id=?",
            (role, next_seq, reason, now, int(rtu_id)),
        )
    row = connection.execute(
        "SELECT * FROM _scada_channel_failover WHERE rtu_id=?",
        (int(rtu_id),),
    ).fetchone()
    return dict(row)


def record_active_endpoint(
    connection: sqlite3.Connection,
    rtu_id: int,
    *,
    active_role: str,
    active_host: str,
    active_port: int,
    applied_seq: int | None = None,
    switch_reason: str | None = None,
    increment_switch: bool = False,
) -> None:
    """由 ChannelWorker 持久化当前活动 IP 角色、已消费切换序号及切换历史。"""
    ensure_failover_table(connection)
    now = _now_ms()
    prev = connection.execute(
        "SELECT * FROM _scada_channel_failover WHERE rtu_id=?",
        (int(rtu_id),),
    ).fetchone()
    if prev is None:
        connection.execute(
            "INSERT INTO _scada_channel_failover "
            "(rtu_id, active_role, active_host, active_port, target_role, requested_seq, applied_seq, switch_reason, switch_time, switch_count, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(rtu_id),
                active_role,
                active_host,
                int(active_port or 0),
                active_role,
                int(applied_seq or 0),
                int(applied_seq or 0),
                switch_reason or "",
                now if increment_switch else 0,
                1 if increment_switch else 0,
                now,
            ),
        )
        return
    next_applied = int(prev["applied_seq"]) if applied_seq is None else max(int(prev["applied_seq"]), int(applied_seq))
    next_count = int(prev["switch_count"]) + (1 if increment_switch else 0)
    next_switch_time = now if increment_switch else int(prev["switch_time"])
    next_reason = switch_reason if switch_reason is not None else str(prev["switch_reason"] or "")
    connection.execute(
        "UPDATE _scada_channel_failover "
        "SET active_role=?, active_host=?, active_port=?, applied_seq=?, switch_reason=?, switch_time=?, switch_count=?, updated_at=? "
        "WHERE rtu_id=?",
        (
            active_role,
            active_host,
            int(active_port or 0),
            next_applied,
            next_reason,
            next_switch_time,
            next_count,
            now,
            int(rtu_id),
        ),
    )


def build_failover_summary(
    cfg: DualEndpointConfig | None,
    state_row: dict[str, Any] | None,
) -> dict[str, Any]:
    """构造面向 Web 状态表与诊断面板的主备双 IP 统一摘要。"""
    if cfg is None:
        return {
            "supported": False,
            "enabled": False,
            "active_role": "primary",
            "primary_endpoint": "",
            "backup_endpoint": "",
            "active_endpoint": "",
            "failover_threshold": 2,
            "pending_switch": False,
            "switch_reason": "",
            "switch_time": 0,
            "switch_count": 0,
        }
    active_role = str((state_row or {}).get("active_role") or "primary")
    if active_role == "backup" and not cfg.enabled:
        active_role = "primary"
    pending = bool(
        state_row
        and int(state_row.get("requested_seq") or 0) > int(state_row.get("applied_seq") or 0)
    )
    active_endpoint = cfg.label_for(active_role)
    if state_row and state_row.get("active_host"):
        ah = str(state_row["active_host"])
        ap = int(state_row.get("active_port") or 0)
        active_endpoint = f"{ah}:{ap}" if ap > 0 else ah
    return {
        "supported": cfg.channel_type in DUAL_IP_TABLES,
        "enabled": cfg.enabled,
        "active_role": active_role,
        "primary_endpoint": cfg.label_for("primary"),
        "backup_endpoint": cfg.label_for("backup") if cfg.enabled else "",
        "active_endpoint": active_endpoint,
        "failover_threshold": cfg.failover_threshold,
        "pending_switch": pending,
        "target_role": str((state_row or {}).get("target_role") or ""),
        "switch_reason": str((state_row or {}).get("switch_reason") or ""),
        "switch_time": int((state_row or {}).get("switch_time") or 0),
        "switch_count": int((state_row or {}).get("switch_count") or 0),
    }
