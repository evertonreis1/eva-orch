"""Persistência de execuções, checkpoints por tarefa e memória entre execuções em SQLite."""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .quota.clock import Clock, SystemClock


class StateStore:
    """Armazena runs, checkpoints de tarefas e memória persistente em SQLite."""

    def __init__(self, db_path: str | Path = ":memory:", clock: Optional[Clock] = None) -> None:
        self.db_path = str(db_path)
        self.clock: Clock = clock or SystemClock()
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    objetivo TEXT NOT NULL,
                    modo TEXT NOT NULL,
                    status TEXT NOT NULL,
                    plano_json TEXT NOT NULL,
                    resultados_json TEXT NOT NULL,
                    final TEXT,
                    providers_used_json TEXT NOT NULL,
                    resume_after TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_checkpoints (
                    run_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output TEXT,
                    provider TEXT,
                    model TEXT,
                    attempts INTEGER NOT NULL DEFAULT 1,
                    reviews INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, step_id)
                );

                CREATE TABLE IF NOT EXISTS memory_kv (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def create_run(self, objetivo: str, modo: str, plano: List[Dict[str, Any]], run_id: Optional[str] = None) -> str:
        rid = run_id or f"run-{self.clock.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        now = self.clock.now().astimezone(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO runs
                (run_id, objetivo, modo, status, plano_json, resultados_json, final, providers_used_json, created_at, updated_at)
                VALUES (?, ?, ?, 'running', ?, '{}', NULL, '{}', ?, ?)
                """,
                (rid, objetivo, modo, json.dumps(plano, ensure_ascii=False), now, now),
            )
            self._conn.commit()
        return rid

    def save_checkpoint(
        self,
        run_id: str,
        step_id: str,
        agent: str,
        status: str,
        *,
        output: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        attempts: int = 1,
        reviews: int = 0,
    ) -> None:
        now = self.clock.now().astimezone(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO task_checkpoints
                (run_id, step_id, agent, status, output, provider, model, attempts, reviews, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, step_id) DO UPDATE SET
                    status=excluded.status,
                    output=excluded.output,
                    provider=excluded.provider,
                    model=excluded.model,
                    attempts=excluded.attempts,
                    reviews=excluded.reviews,
                    updated_at=excluded.updated_at
                """,
                (run_id, step_id, agent, status, output, provider, model, attempts, reviews, now),
            )
            self._conn.commit()

    def update_run(
        self,
        run_id: str,
        *,
        status: Optional[str] = None,
        plano: Optional[List[Dict[str, Any]]] = None,
        resultados: Optional[Dict[str, str]] = None,
        final: Optional[str] = None,
        providers_used: Optional[Dict[str, str]] = None,
        resume_after: Optional[datetime] = None,
        error: Optional[str] = None,
    ) -> None:
        now = self.clock.now().astimezone(timezone.utc).isoformat()
        sets = ["updated_at = ?"]
        vals: List[Any] = [now]
        if status is not None:
            sets.append("status = ?")
            vals.append(status)
        if plano is not None:
            sets.append("plano_json = ?")
            vals.append(json.dumps(plano, ensure_ascii=False))
        if resultados is not None:
            sets.append("resultados_json = ?")
            vals.append(json.dumps(resultados, ensure_ascii=False))
        if final is not None:
            sets.append("final = ?")
            vals.append(final)
        if providers_used is not None:
            sets.append("providers_used_json = ?")
            vals.append(json.dumps(providers_used, ensure_ascii=False))
        if resume_after is not None:
            sets.append("resume_after = ?")
            vals.append(resume_after.astimezone(timezone.utc).isoformat())
        if error is not None:
            sets.append("error = ?")
            vals.append(error)
        vals.append(run_id)
        with self._lock:
            self._conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE run_id = ?", vals)
            self._conn.commit()

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                return None
            cps = self._conn.execute(
                "SELECT * FROM task_checkpoints WHERE run_id = ?", (run_id,)
            ).fetchall()
            return {
                "run_id": row["run_id"],
                "objetivo": row["objetivo"],
                "modo": row["modo"],
                "status": row["status"],
                "plano": json.loads(row["plano_json"]),
                "resultados": json.loads(row["resultados_json"]),
                "final": row["final"],
                "providers_used": json.loads(row["providers_used_json"]),
                "resume_after": row["resume_after"],
                "error": row["error"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "checkpoints": {c["step_id"]: dict(c) for c in cps},
            }

    def list_runs(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT run_id, objetivo, modo, status, resume_after, created_at, updated_at FROM runs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- memória persistente entre execuções ----------
    def remember(self, key: str, value: Any) -> None:
        now = self.clock.now().astimezone(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO memory_kv (key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), now),
            )
            self._conn.commit()

    def recall(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM memory_kv WHERE key = ?", (key,)).fetchone()
            return json.loads(row["value_json"]) if row else default
