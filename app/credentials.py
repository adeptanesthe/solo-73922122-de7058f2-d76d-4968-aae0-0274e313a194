"""简报凭据存储。

设计要求
--------
- 简报模式签发不透明随机凭据，凭据指向**签发时的原报价快照**（原请求 JSON、
  组合标识列表、中选组合），同一付款随后改报费率 / 补资不会改动旧凭据。
- 有效期固定为签发后 10 分钟；过期、未知凭据一律拒绝。
- 服务重启后，仍在有效期内的凭据必须能补查：因此凭据落盘到 SQLite
  （默认 /data/credentials.db，可用环境变量 CPFP_CREDENTIAL_DB 覆盖），
  而不是只存进程内存。
- SQLite 以 WAL 模式打开，写操作加进程内锁；每次操作各自短连接，
  避免线程间共享连接。时间一律存 UTC ISO 8601 字符串。
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_TTL_SECONDS = 10 * 60  # 固定 10 分钟
DEFAULT_DB_PATH = "/data/credentials.db"
FALLBACK_DB_PATH = "~/.cpfp-offline-quote/credentials.db"
ENV_DB_PATH = "CPFP_CREDENTIAL_DB"


class CredentialError(Exception):
    """补查凭据层面的拒绝。"""

    def __init__(self, code: str, message_zh: str, status_code: int, details: dict | None = None):
        super().__init__(message_zh)
        self.code = code
        self.message_zh = message_zh
        self.status_code = status_code
        self.details = details or {}

    def to_detail(self) -> dict:
        return {"code": self.code, "message_zh": self.message_zh, **self.details}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def isoformat_utc(dt: datetime) -> str:
    """统一成带 Z 后缀的 UTC ISO 8601 字符串。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass
class StoredQuote:
    """一条凭据背后的原报价快照。"""

    credential: str
    request_json: str
    option_ids: list[str]
    selected_option_id: str | None
    payment_txid: str
    target_rate_sat_vb: str
    issued_at: datetime
    expires_at: datetime


class CredentialStore:
    def __init__(
        self,
        db_path: str | os.PathLike[str] | None = None,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        clock: Callable[[], datetime] = utc_now,
    ):
        if db_path is None:
            db_path = os.environ.get(ENV_DB_PATH) or self._default_writable_path()
        self.db_path = Path(db_path).expanduser()
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @staticmethod
    def _default_writable_path() -> str:
        """容器内优先 /data（compose 挂命名卷）；不可写时回退到用户目录，
        保证本地直跑（无 Docker、无 /data 权限）也能持久化凭据。"""
        primary = Path(DEFAULT_DB_PATH)
        try:
            primary.parent.mkdir(parents=True, exist_ok=True)
            probe = primary.parent / ".write_probe"
            probe.touch()
            probe.unlink()
            return str(primary)
        except OSError:
            return os.path.expanduser(FALLBACK_DB_PATH)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS brief_credentials (
                    credential TEXT PRIMARY KEY,
                    request_json TEXT NOT NULL,
                    option_ids TEXT NOT NULL,
                    selected_option_id TEXT,
                    payment_txid TEXT NOT NULL,
                    target_rate_sat_vb TEXT NOT NULL,
                    issued_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )
                """
            )

    def issue(
        self,
        request_payload: dict[str, Any],
        option_ids: list[str],
        selected_option_id: str | None,
        payment_txid: str,
        target_rate_sat_vb: str,
    ) -> StoredQuote:
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)
        expires_at = now + timedelta(seconds=self.ttl_seconds)
        # 256 位随机 token，hex 后 64 字符；凭据本身不携带任何报价内容，
        # 报价快照只能凭 token 在服务端取回。
        credential = secrets.token_hex(32)
        record = StoredQuote(
            credential=credential,
            request_json=json.dumps(request_payload, ensure_ascii=False, sort_keys=True),
            option_ids=list(option_ids),
            selected_option_id=selected_option_id,
            payment_txid=payment_txid,
            target_rate_sat_vb=target_rate_sat_vb,
            issued_at=now,
            expires_at=expires_at,
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO brief_credentials(
                    credential, request_json, option_ids, selected_option_id,
                    payment_txid, target_rate_sat_vb, issued_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.credential,
                    record.request_json,
                    json.dumps(record.option_ids),
                    record.selected_option_id,
                    record.payment_txid,
                    record.target_rate_sat_vb,
                    isoformat_utc(record.issued_at),
                    isoformat_utc(record.expires_at),
                ),
            )
            # 顺手清理过期凭据，控制表体积
            conn.execute(
                "DELETE FROM brief_credentials WHERE expires_at <= ?",
                (isoformat_utc(now),),
            )
        return record

    def retrieve(self, credential: str) -> StoredQuote:
        """取回凭据；未知 / 过期均抛 CredentialError（不区分二者以免探测枚举）。"""
        row: sqlite3.Row | None = None
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT * FROM brief_credentials WHERE credential = ?",
                (credential,),
            )
            row = cur.fetchone()

        hint = credential[:8] + "…" if len(credential) > 8 else "***"
        if row is None:
            raise CredentialError(
                "credential_unknown",
                "补查凭据无效：服务端没有该凭据对应的原报价（可能从未签发或已被清理）",
                404,
                {"credential_hint": hint},
            )

        issued_at = datetime.fromisoformat(row["issued_at"].replace("Z", "+00:00"))
        expires_at = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)
        if now >= expires_at:
            raise CredentialError(
                "credential_expired",
                "补查凭据已过期：简报凭据有效期为签发后 10 分钟，请重新调用报价获取新凭据",
                410,
                {
                    "credential_hint": hint,
                    "issued_at": row["issued_at"],
                    "expires_at": row["expires_at"],
                },
            )

        return StoredQuote(
            credential=row["credential"],
            request_json=row["request_json"],
            option_ids=json.loads(row["option_ids"]),
            selected_option_id=row["selected_option_id"],
            payment_txid=row["payment_txid"],
            target_rate_sat_vb=row["target_rate_sat_vb"],
            issued_at=issued_at,
            expires_at=expires_at,
        )


_store_singleton: CredentialStore | None = None
_store_lock = threading.Lock()


def get_credential_store() -> CredentialStore:
    """进程内单例；FastAPI 依赖可在测试中用 dependency_overrides 替换。"""
    global _store_singleton
    if _store_singleton is None:
        with _store_lock:
            if _store_singleton is None:
                _store_singleton = CredentialStore()
    return _store_singleton
