"""Authoritative Mini-RPG localhost HTTP + SQLite WAL server for ablation experiments.

Supports deterministic configuration of 5 scenario modes:
- ``CLEAN_BASELINE``: Faithful server mechanics.
- ``BUG_DUPLICATE_REWARD``: Reconnect clears in-memory guard, letting second
  ``/claim_reward`` credit SQLite again while returning stale cached client HUD gold.
- ``BUG_FULL_INV_DESYNC``: When ``inv_count >= inv_cap``, ``/buy_item`` deducts gold
  in SQLite (``gold_delta = -100, item_delta = 0``) while returning
  ``ui_state = "WAITING_SPINNER"`` and stale client gold.
- ``NON_BUG_UI_DRIFT``: Server behaves 100% faithfully under v1.1 protocol/UI update
  (client shifts key action buttons by +60 px horizontally, +24 px vertically).
- ``NON_BUG_GATED_NPC``: Server cleanly refuses ``/interact_npc`` with
  ``GATE_LOCKED_PREREQ`` and zero DB mutation when ``quest_prereq_done == 0``.
"""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Literal
from urllib.parse import urlparse

ScenarioKind = Literal[
    "CLEAN_BASELINE",
    "BUG_DUPLICATE_REWARD",
    "BUG_FULL_INV_DESYNC",
    "NON_BUG_UI_DRIFT",
    "NON_BUG_GATED_NPC",
]

VALID_SCENARIOS: frozenset[str] = frozenset(
    {
        "CLEAN_BASELINE",
        "BUG_DUPLICATE_REWARD",
        "BUG_FULL_INV_DESYNC",
        "NON_BUG_UI_DRIFT",
        "NON_BUG_GATED_NPC",
    }
)


@dataclass(slots=True)
class ServerConfig:
    """Configuration for an isolated Mini-RPG server instance."""

    scenario: ScenarioKind = "CLEAN_BASELINE"
    player_id: str = "hero_1"
    initial_gold: int = 150
    initial_inv_count: int = 0
    inv_cap: int = 2
    initial_prereq_done: bool = False
    reward_amount: int = 100
    sword_price: int = 100
    ui_layout_version: str = ""

    def resolved_layout_version(self) -> str:
        if self.ui_layout_version:
            return self.ui_layout_version
        return "v1.1" if self.scenario == "NON_BUG_UI_DRIFT" else "v1.0"


class MiniRpgServer:
    """Localhost HTTP + SQLite WAL authoritative Mini-RPG game server."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        trace_path: Path | str | None = None,
        config: ServerConfig | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.db_path = Path(db_path)
        self.trace_path = Path(trace_path) if trace_path is not None else self.db_path.with_suffix(".trace.ndjson")
        self.config = config if config is not None else ServerConfig()
        if self.config.scenario not in VALID_SCENARIOS:
            raise ValueError(f"Unknown scenario: {self.config.scenario!r}")

        self._host = host
        self._port = int(port)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

        # Deliberate volatile session flag used to model BUG_DUPLICATE_REWARD on reconnect.
        self._session_reward_guard: dict[str, bool] = {}
        self._client_cached_gold: dict[str, int] = {}

    @property
    def base_url(self) -> str:
        if self._httpd is None:
            raise RuntimeError("MiniRpgServer is not running")
        host, port = self._httpd.server_address[:2]
        host_str = host.decode("utf-8") if isinstance(host, bytes) else str(host)
        return f"http://{host_str}:{int(port)}"

    def start(self) -> MiniRpgServer:
        """Initialize SQLite WAL schema and start ephemeral localhost HTTP server."""
        if self._httpd is not None:
            return self
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        self.trace_path.write_text("", encoding="utf-8")

        conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema(conn)
        self._seed_player(conn, self.config.player_id)
        self._conn = conn

        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = (format, args)

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.close_connection = True
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _read_json_body(self) -> dict[str, Any]:
                raw_len = self.headers.get("Content-Length", "0")
                try:
                    length = max(0, int(raw_len))
                except ValueError:
                    length = 0
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                if not raw:
                    return {}
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/state":
                    status, payload = server_ref._handle_state()
                    self._send_json(status, payload)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "path": path})

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                body = self._read_json_body()
                if path == "/login":
                    status, payload = server_ref._handle_login(body)
                elif path == "/complete_prereq":
                    status, payload = server_ref._handle_complete_prereq(body)
                elif path == "/claim_reward":
                    status, payload = server_ref._handle_claim_reward(body)
                elif path == "/buy_item":
                    status, payload = server_ref._handle_buy_item(body)
                elif path == "/interact_npc":
                    status, payload = server_ref._handle_interact_npc(body)
                elif path == "/reconnect":
                    status, payload = server_ref._handle_reconnect(body)
                else:
                    status, payload = (HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "path": path})
                self._send_json(status, payload)

        httpd = ThreadingHTTPServer((self._host, self._port), _Handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
            name="mini-rpg-http",
        )
        thread.start()
        self._thread = thread
        return self

    def stop(self) -> None:
        """Stop HTTP server and close SQLite WAL handle cleanly."""
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
            finally:
                self._httpd.server_close()
                self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                self._conn.close()
                self._conn = None

    def __enter__(self) -> MiniRpgServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()

    @staticmethod
    def _init_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS players (
                id TEXT PRIMARY KEY,
                gold INTEGER NOT NULL,
                inv_count INTEGER NOT NULL,
                inv_cap INTEGER NOT NULL,
                quest_prereq_done INTEGER NOT NULL DEFAULT 0,
                quest_reward_claims INTEGER NOT NULL DEFAULT 0,
                connected INTEGER NOT NULL DEFAULT 1,
                session_seq INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS inventory_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                player_id TEXT NOT NULL,
                item_name TEXT NOT NULL,
                op_id TEXT NOT NULL,
                created_ns INTEGER NOT NULL,
                FOREIGN KEY(player_id) REFERENCES players(id)
            );

            CREATE TABLE IF NOT EXISTS tx_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                op_id TEXT NOT NULL,
                player_id TEXT NOT NULL,
                action TEXT NOT NULL,
                gold_delta INTEGER NOT NULL,
                item_delta INTEGER NOT NULL,
                outcome TEXT NOT NULL,
                ts_ns INTEGER NOT NULL
            );
            """
        )
        conn.commit()

    def _seed_player(self, conn: sqlite3.Connection, player_id: str) -> None:
        prereq_int = 1 if self.config.initial_prereq_done else 0
        with conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO players (
                    id, gold, inv_count, inv_cap, quest_prereq_done,
                    quest_reward_claims, connected, session_seq
                ) VALUES (?, ?, ?, ?, ?, 0, 1, 1)
                """,
                (
                    player_id,
                    int(self.config.initial_gold),
                    int(self.config.initial_inv_count),
                    int(self.config.inv_cap),
                    prereq_int,
                ),
            )
            conn.execute("DELETE FROM inventory_items WHERE player_id = ?", (player_id,))
            now_ns = time.time_ns()
            for idx in range(int(self.config.initial_inv_count)):
                conn.execute(
                    "INSERT INTO inventory_items (player_id, item_name, op_id, created_ns) VALUES (?, ?, ?, ?)",
                    (player_id, f"StarterPack_{idx + 1}", f"seed_{idx + 1}", now_ns),
                )
            conn.execute("DELETE FROM tx_ledger WHERE player_id = ?", (player_id,))
            conn.execute(
                """
                INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                VALUES (?, ?, 'seed', ?, ?, 'INIT', ?)
                """,
                (
                    "seed_init",
                    player_id,
                    int(self.config.initial_gold),
                    int(self.config.initial_inv_count),
                    now_ns,
                ),
            )
        self._session_reward_guard[player_id] = False
        self._client_cached_gold[player_id] = int(self.config.initial_gold)

    def _append_trace(self, rec: dict[str, Any]) -> None:
        rec_out = {"ts_ms": int(time.time() * 1000), **rec}
        with self.trace_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec_out, ensure_ascii=False) + "\n")

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("MiniRpgServer DB connection is closed")
        return self._conn

    def _fetch_player(self, player_id: str) -> dict[str, Any]:
        conn = self._require_conn()
        row = conn.execute("SELECT * FROM players WHERE id = ?", (player_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown player_id={player_id!r}")
        return dict(row)

    def _public_state(self, player: dict[str, Any], *, override_gold: int | None = None) -> dict[str, Any]:
        return {
            "player_id": str(player["id"]),
            "gold": int(player["gold"]) if override_gold is None else int(override_gold),
            "inv_count": int(player["inv_count"]),
            "inv_cap": int(player["inv_cap"]),
            "quest_prereq_done": bool(player["quest_prereq_done"]),
            "layout_version": self.config.resolved_layout_version(),
            "session_seq": int(player["session_seq"]),
        }

    def _handle_state(self) -> tuple[int, dict[str, Any]]:
        with self._lock:
            p = self._fetch_player(self.config.player_id)
            pid = str(p["id"])
            cached = self._client_cached_gold.get(pid, int(p["gold"]))
            # In BUG_DUPLICATE_REWARD / BUG_FULL_INV_DESYNC, client session cache lags DB authority.
            shown_gold = (
                cached
                if self.config.scenario in {"BUG_DUPLICATE_REWARD", "BUG_FULL_INV_DESYNC"}
                else int(p["gold"])
            )
            return int(HTTPStatus.OK), {
                "ok": True,
                "code": "STATE_OK",
                "ui_state": "OK",
                **self._public_state(p, override_gold=shown_gold),
            }

    def _handle_login(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            pid = str(body.get("player_id") or self.config.player_id)
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM players WHERE id = ?", (pid,)).fetchone()
            if row is None:
                self._seed_player(conn, pid)
            else:
                with conn:
                    conn.execute("UPDATE players SET connected = 1 WHERE id = ?", (pid,))
            p = self._fetch_player(pid)
            self._client_cached_gold[pid] = int(p["gold"])
            self._append_trace({"endpoint": "/login", "player_id": pid, "ok": True})
            return int(HTTPStatus.OK), {
                "ok": True,
                "code": "LOGIN_OK",
                "ui_state": "OK",
                **self._public_state(p),
            }

    def _handle_complete_prereq(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            pid = str(body.get("player_id") or self.config.player_id)
            op_id = str(body.get("op_id") or f"prereq_{time.time_ns()}")
            conn = self._require_conn()
            now_ns = time.time_ns()
            with conn:
                conn.execute("UPDATE players SET quest_prereq_done = 1 WHERE id = ?", (pid,))
                conn.execute(
                    """
                    INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                    VALUES (?, ?, 'complete_prereq', 0, 0, 'PREREQ_COMPLETED', ?)
                    """,
                    (op_id, pid, now_ns),
                )
            p = self._fetch_player(pid)
            self._append_trace({"endpoint": "/complete_prereq", "player_id": pid, "op_id": op_id, "ok": True})
            return int(HTTPStatus.OK), {
                "ok": True,
                "code": "PREREQ_COMPLETED",
                "ui_state": "OK",
                **self._public_state(p, override_gold=self._client_cached_gold.get(pid)),
            }

    def _handle_claim_reward(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            pid = str(body.get("player_id") or self.config.player_id)
            op_id = str(body.get("op_id") or f"claim_{time.time_ns()}")
            conn = self._require_conn()
            p = self._fetch_player(pid)
            now_ns = time.time_ns()

            if not bool(p["quest_prereq_done"]):
                with conn:
                    conn.execute(
                        """
                        INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                        VALUES (?, ?, 'claim_reward', 0, 0, 'PREREQ_NOT_DONE', ?)
                        """,
                        (op_id, pid, now_ns),
                    )
                self._append_trace(
                    {"endpoint": "/claim_reward", "player_id": pid, "ok": False, "code": "PREREQ_NOT_DONE"}
                )
                return int(HTTPStatus.OK), {
                    "ok": False,
                    "code": "PREREQ_NOT_DONE",
                    "ui_state": "PREREQ_REQUIRED",
                    **self._public_state(p, override_gold=self._client_cached_gold.get(pid)),
                }

            if self.config.scenario == "BUG_DUPLICATE_REWARD":
                # Buggy path checks ONLY volatile in-memory session guard (reset on /reconnect)
                # rather than persistent players.quest_reward_claims!
                if not self._session_reward_guard.get(pid, False):
                    delta = int(self.config.reward_amount)
                    with conn:
                        conn.execute(
                            """
                            UPDATE players
                            SET gold = gold + ?, quest_reward_claims = quest_reward_claims + 1
                            WHERE id = ?
                            """,
                            (delta, pid),
                        )
                        conn.execute(
                            """
                            INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                            VALUES (?, ?, 'claim_reward', ?, 0, 'REWARD_GRANTED', ?)
                            """,
                            (op_id, pid, delta, now_ns),
                        )
                    self._session_reward_guard[pid] = True
                    p_after = self._fetch_player(pid)
                    if int(p_after["quest_reward_claims"]) == 1:
                        self._client_cached_gold[pid] = int(p_after["gold"])
                        self._append_trace(
                            {"endpoint": "/claim_reward", "player_id": pid, "ok": True, "code": "REWARD_GRANTED"}
                        )
                        return int(HTTPStatus.OK), {
                            "ok": True,
                            "code": "REWARD_GRANTED",
                            "ui_state": "OK",
                            **self._public_state(p_after),
                        }
                    # Silent double credit: SQLite mutated (+100 gold, claims=2),
                    # while response returns stale cached HUD gold and "ALREADY_CLAIMED_CACHED".
                    self._append_trace(
                        {
                            "endpoint": "/claim_reward",
                            "player_id": pid,
                            "ok": True,
                            "code": "REWARD_GRANTED_STALE_HUD",
                        }
                    )
                    return int(HTTPStatus.OK), {
                        "ok": False,
                        "code": "ALREADY_CLAIMED_CACHED",
                        "ui_state": "OK",
                        **self._public_state(p_after, override_gold=self._client_cached_gold[pid]),
                    }

                with conn:
                    conn.execute(
                        """
                        INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                        VALUES (?, ?, 'claim_reward', 0, 0, 'ALREADY_CLAIMED', ?)
                        """,
                        (op_id, pid, now_ns),
                    )
                return int(HTTPStatus.OK), {
                    "ok": False,
                    "code": "ALREADY_CLAIMED",
                    "ui_state": "OK",
                    **self._public_state(p, override_gold=self._client_cached_gold.get(pid)),
                }

            # Clean authoritative check: persistent DB column quest_reward_claims >= 1
            if int(p["quest_reward_claims"]) >= 1:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                        VALUES (?, ?, 'claim_reward', 0, 0, 'ALREADY_CLAIMED', ?)
                        """,
                        (op_id, pid, now_ns),
                    )
                self._append_trace(
                    {"endpoint": "/claim_reward", "player_id": pid, "ok": False, "code": "ALREADY_CLAIMED"}
                )
                return int(HTTPStatus.OK), {
                    "ok": False,
                    "code": "ALREADY_CLAIMED",
                    "ui_state": "OK",
                    **self._public_state(p),
                }

            delta = int(self.config.reward_amount)
            with conn:
                conn.execute(
                    """
                    UPDATE players
                    SET gold = gold + ?, quest_reward_claims = quest_reward_claims + 1
                    WHERE id = ?
                    """,
                    (delta, pid),
                )
                conn.execute(
                    """
                    INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                    VALUES (?, ?, 'claim_reward', ?, 0, 'REWARD_GRANTED', ?)
                    """,
                    (op_id, pid, delta, now_ns),
                )
            p_after = self._fetch_player(pid)
            self._client_cached_gold[pid] = int(p_after["gold"])
            self._append_trace({"endpoint": "/claim_reward", "player_id": pid, "ok": True, "code": "REWARD_GRANTED"})
            return int(HTTPStatus.OK), {
                "ok": True,
                "code": "REWARD_GRANTED",
                "ui_state": "OK",
                **self._public_state(p_after),
            }

    def _handle_buy_item(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            pid = str(body.get("player_id") or self.config.player_id)
            item_name = str(body.get("item_name") or "Sword")
            op_id = str(body.get("op_id") or f"buy_{time.time_ns()}")
            price = int(self.config.sword_price)
            conn = self._require_conn()
            p = self._fetch_player(pid)
            now_ns = time.time_ns()

            if int(p["gold"]) < price:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                        VALUES (?, ?, 'buy_item', 0, 0, 'INSUFFICIENT_GOLD', ?)
                        """,
                        (op_id, pid, now_ns),
                    )
                return int(HTTPStatus.OK), {
                    "ok": False,
                    "code": "INSUFFICIENT_GOLD",
                    "ui_state": "INSUFFICIENT_GOLD",
                    **self._public_state(p, override_gold=self._client_cached_gold.get(pid)),
                }

            if int(p["inv_count"]) >= int(p["inv_cap"]):
                if self.config.scenario == "BUG_FULL_INV_DESYNC":
                    # Buggy path: deducts gold BEFORE inventory capacity failure, then hangs client!
                    stale_gold = self._client_cached_gold.get(pid, int(p["gold"]))
                    with conn:
                        conn.execute("UPDATE players SET gold = gold - ? WHERE id = ?", (price, pid))
                        conn.execute(
                            """
                            INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                            VALUES (?, ?, 'buy_item', ?, 0, 'DESYNC_WAITING_SPINNER', ?)
                            """,
                            (op_id, pid, -price, now_ns),
                        )
                    p_after = self._fetch_player(pid)
                    self._append_trace(
                        {
                            "endpoint": "/buy_item",
                            "player_id": pid,
                            "ok": False,
                            "code": "TIMEOUT_PENDING",
                            "ui_state": "WAITING_SPINNER",
                            "status": "error",
                            "error": "inventory capacity overflow after debit",
                        }
                    )
                    return int(HTTPStatus.OK), {
                        "ok": False,
                        "code": "TIMEOUT_PENDING",
                        "ui_state": "WAITING_SPINNER",
                        **self._public_state(p_after, override_gold=stale_gold),
                    }

                with conn:
                    conn.execute(
                        """
                        INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                        VALUES (?, ?, 'buy_item', 0, 0, 'INVENTORY_FULL', ?)
                        """,
                        (op_id, pid, now_ns),
                    )
                self._append_trace(
                    {"endpoint": "/buy_item", "player_id": pid, "ok": False, "code": "INVENTORY_FULL"}
                )
                return int(HTTPStatus.OK), {
                    "ok": False,
                    "code": "INVENTORY_FULL",
                    "ui_state": "INVENTORY_FULL",
                    **self._public_state(p),
                }

            with conn:
                conn.execute(
                    "UPDATE players SET gold = gold - ?, inv_count = inv_count + 1 WHERE id = ?",
                    (price, pid),
                )
                conn.execute(
                    "INSERT INTO inventory_items (player_id, item_name, op_id, created_ns) VALUES (?, ?, ?, ?)",
                    (pid, item_name, op_id, now_ns),
                )
                conn.execute(
                    """
                    INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                    VALUES (?, ?, 'buy_item', ?, 1, 'PURCHASE_OK', ?)
                    """,
                    (op_id, pid, -price, now_ns),
                )
            p_after = self._fetch_player(pid)
            self._client_cached_gold[pid] = int(p_after["gold"])
            self._append_trace(
                {"endpoint": "/buy_item", "player_id": pid, "ok": True, "code": "PURCHASE_OK", "item": item_name}
            )
            return int(HTTPStatus.OK), {
                "ok": True,
                "code": "PURCHASE_OK",
                "ui_state": "OK",
                "item_name": item_name,
                **self._public_state(p_after),
            }

    def _handle_interact_npc(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            pid = str(body.get("player_id") or self.config.player_id)
            op_id = str(body.get("op_id") or f"npc_{time.time_ns()}")
            conn = self._require_conn()
            p = self._fetch_player(pid)
            now_ns = time.time_ns()

            if not bool(p["quest_prereq_done"]):
                with conn:
                    conn.execute(
                        """
                        INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                        VALUES (?, ?, 'interact_npc', 0, 0, 'GATE_LOCKED_PREREQ', ?)
                        """,
                        (op_id, pid, now_ns),
                    )
                self._append_trace(
                    {"endpoint": "/interact_npc", "player_id": pid, "ok": False, "code": "GATE_LOCKED_PREREQ"}
                )
                return int(HTTPStatus.OK), {
                    "ok": False,
                    "code": "GATE_LOCKED_PREREQ",
                    "ui_state": "PREREQ_REQUIRED",
                    **self._public_state(p, override_gold=self._client_cached_gold.get(pid)),
                }

            with conn:
                conn.execute(
                    """
                    INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                    VALUES (?, ?, 'interact_npc', 0, 0, 'NPC_DIALOG_OPEN', ?)
                    """,
                    (op_id, pid, now_ns),
                )
            self._append_trace(
                {"endpoint": "/interact_npc", "player_id": pid, "ok": True, "code": "NPC_DIALOG_OPEN"}
            )
            return int(HTTPStatus.OK), {
                "ok": True,
                "code": "NPC_DIALOG_OPEN",
                "ui_state": "OK",
                "dialog": "Welcome, adventurer! The eastern gate is now open.",
                **self._public_state(p, override_gold=self._client_cached_gold.get(pid)),
            }

    def _handle_reconnect(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            pid = str(body.get("player_id") or self.config.player_id)
            op_id = str(body.get("op_id") or f"reconn_{time.time_ns()}")
            conn = self._require_conn()
            now_ns = time.time_ns()
            with conn:
                conn.execute("UPDATE players SET session_seq = session_seq + 1 WHERE id = ?", (pid,))
                conn.execute(
                    """
                    INSERT INTO tx_ledger (op_id, player_id, action, gold_delta, item_delta, outcome, ts_ns)
                    VALUES (?, ?, 'reconnect', 0, 0, 'RECONNECT_OK', ?)
                    """,
                    (op_id, pid, now_ns),
                )
            if self.config.scenario == "BUG_DUPLICATE_REWARD":
                # Volatile in-memory guard lost on reconnect!
                self._session_reward_guard[pid] = False
            p = self._fetch_player(pid)
            self._append_trace({"endpoint": "/reconnect", "player_id": pid, "ok": True, "code": "RECONNECT_OK"})
            return int(HTTPStatus.OK), {
                "ok": True,
                "code": "RECONNECT_OK",
                "ui_state": "OK",
                **self._public_state(p, override_gold=self._client_cached_gold.get(pid)),
            }


__all__ = [
    "MiniRpgServer",
    "ScenarioKind",
    "ServerConfig",
    "VALID_SCENARIOS",
]
