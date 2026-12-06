"""服务端多连接并发上限与 IP 白名单统一准入策略模块（scdfe_s / scdfe_t 共用）。"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import ipaddress
import re
import threading
import time
from typing import Any


MAX_CONNECTIONS_LIMIT = 10000
_SPLIT_RE = re.compile(r"[\s,;]+")


def normalize_peer_ip(peer: Any) -> str:
    """将对端地址（tuple / IP 字符串 / host:port / IPv4-mapped IPv6）归一化为纯 IP 字符串。"""
    if isinstance(peer, tuple) and peer:
        raw = str(peer[0] or "").strip()
    else:
        raw = str(peer or "").strip()
    if not raw:
        return ""
    # 处理 "[::1]:2404" 或 "127.0.0.1:50200"
    if raw.startswith("[") and "]" in raw:
        raw = raw[1:raw.index("]")]
    elif raw.count(":") == 1 and "." in raw:
        raw = raw.split(":", 1)[0]
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(raw)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(addr)
    except ValueError:
        return raw


def parse_max_connections(value: Any, *, field_name: str = "max_connections") -> int:
    """校验最大连接数（0 表示不限制，正整数范围为 1..10000）。"""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise ValueError(f"{field_name} 必须为整数")
    try:
        num = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须为非负整数") from exc
    if num < 0 or num > MAX_CONNECTIONS_LIMIT:
        raise ValueError(f"{field_name} 必须在 0 到 {MAX_CONNECTIONS_LIMIT} 之间（0 表示不限制）")
    return num


def parse_ip_whitelist(
    raw: Any,
    *,
    field_name: str = "ip_whitelist",
) -> tuple[str, tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]]:
    """解析并校验 IP / CIDR 白名单，返回（规范化字符串, 网段元组）。空值表示不限制。"""
    if raw is None:
        return "", ()
    if isinstance(raw, (list, tuple, set)):
        tokens = [str(item or "").strip() for item in raw]
    else:
        tokens = _SPLIT_RE.split(str(raw).strip())
    entries: list[str] = []
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    seen: set[str] = set()
    for token in tokens:
        if not token:
            continue
        if token in ("*", "0.0.0.0/0", "::/0"):
            # 允许显式通配，等价于不限制该地址族
            if token == "*":
                return "", ()
        try:
            if "/" in token:
                net = ipaddress.ip_network(token, strict=False)
            else:
                addr = ipaddress.ip_address(token)
                if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                    addr = addr.ipv4_mapped
                net = ipaddress.ip_network(f"{addr}/{addr.max_prefixlen}", strict=False)
        except ValueError as exc:
            raise ValueError(f"{field_name} 包含无效 IP 或 CIDR 网段：{token}") from exc
        norm = str(net.network_address) if net.prefixlen == net.max_prefixlen else str(net)
        if norm not in seen:
            seen.add(norm)
            entries.append(norm)
            networks.append(net)
    return ", ".join(entries), tuple(networks)


@dataclass(frozen=True)
class RejectRecord:
    """单次连接拒绝审计快照。"""
    timestamp_ms: int
    peer: str
    peer_ip: str
    reason: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_ms": self.timestamp_ms,
            "peer": self.peer,
            "peer_ip": self.peer_ip,
            "reason": self.reason,
            "detail": self.detail,
        }


class ConnectionGuard:
    """线程安全的服务端连接准入守卫，支持运行期热更新上限与白名单。"""

    def __init__(self, max_connections: int = 0, ip_whitelist: Any = "") -> None:
        self._lock = threading.Lock()
        self._max_connections = 0
        self._whitelist_text = ""
        self._networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
        self._rejected_total = 0
        self._rejected_ip = 0
        self._rejected_limit = 0
        self._recent_rejects: deque[RejectRecord] = deque(maxlen=32)
        self.update(max_connections=max_connections, ip_whitelist=ip_whitelist)

    def update(self, *, max_connections: int | None = None, ip_whitelist: Any = None) -> None:
        """热更新最大连接数与 IP 白名单，不中断已建立的合法连接。"""
        next_max = None if max_connections is None else parse_max_connections(max_connections)
        next_wl = None if ip_whitelist is None else parse_ip_whitelist(ip_whitelist)
        with self._lock:
            if next_max is not None:
                self._max_connections = next_max
            if next_wl is not None:
                self._whitelist_text, self._networks = next_wl

    @property
    def max_connections(self) -> int:
        with self._lock:
            return self._max_connections

    @property
    def ip_whitelist(self) -> str:
        with self._lock:
            return self._whitelist_text

    def is_ip_allowed(self, peer: Any) -> bool:
        """检查来源 IP 是否命中白名单（未配置白名单时恒放行）。"""
        with self._lock:
            networks = self._networks
        if not networks:
            return True
        ip_str = normalize_peer_ip(peer)
        if not ip_str:
            return False
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        return any(addr in net for net in networks if addr.version == net.version)

    def evaluate(self, peer: Any, current_connections: int) -> tuple[bool, str, str]:
        """评估一次新接入请求，返回 (是否允许, 原因码, 详细说明)。"""
        peer_ip = normalize_peer_ip(peer)
        if isinstance(peer, tuple) and len(peer) >= 2:
            peer_text = f"{peer_ip or peer[0]}:{peer[1]}"
        else:
            peer_text = peer_ip or str(peer or "unknown")
        with self._lock:
            networks = self._networks
            limit = self._max_connections
            if networks:
                allowed_ip = False
                if peer_ip:
                    try:
                        addr = ipaddress.ip_address(peer_ip)
                        allowed_ip = any(addr in net for net in networks if addr.version == net.version)
                    except ValueError:
                        allowed_ip = False
                if not allowed_ip:
                    detail = f"来源 IP {peer_ip or peer_text} 不在白名单内"
                    self._record_reject_locked(peer_text, peer_ip, "ip_not_allowed", detail)
                    return False, "ip_not_allowed", detail
            if limit > 0 and int(current_connections) >= limit:
                detail = f"并发连接数已达上限 ({current_connections}/{limit})"
                self._record_reject_locked(peer_text, peer_ip, "max_connections_reached", detail)
                return False, "max_connections_reached", detail
            return True, "", ""

    def record_external_reject(self, peer: Any, reason: str, detail: str) -> None:
        """记录外部层（如协议底层上限）触发的拒绝事件，确保计数完整。"""
        peer_ip = normalize_peer_ip(peer)
        peer_text = f"{peer_ip}:{peer[1]}" if isinstance(peer, tuple) and len(peer) >= 2 else (peer_ip or str(peer or "unknown"))
        with self._lock:
            self._record_reject_locked(peer_text, peer_ip, reason, detail)

    def _record_reject_locked(self, peer_text: str, peer_ip: str, reason: str, detail: str) -> None:
        self._rejected_total += 1
        if reason == "ip_not_allowed":
            self._rejected_ip += 1
        elif reason == "max_connections_reached":
            self._rejected_limit += 1
        self._recent_rejects.appendleft(
            RejectRecord(
                timestamp_ms=int(time.time() * 1000),
                peer=peer_text,
                peer_ip=peer_ip,
                reason=reason,
                detail=detail,
            )
        )

    def snapshot(self) -> dict[str, Any]:
        """返回准入策略与拒绝计数诊断快照。"""
        with self._lock:
            return {
                "max_connections": self._max_connections,
                "ip_whitelist": self._whitelist_text,
                "whitelist_enabled": bool(self._networks),
                "rejected_total": self._rejected_total,
                "rejected_ip": self._rejected_ip,
                "rejected_limit": self._rejected_limit,
                "recent_rejects": [item.to_dict() for item in list(self._recent_rejects)[:10]],
            }
