"""Snowflake connection + execution helpers (snowflake-connector-python).

Supports password and key-pair (recommended for service accounts) auth. PUT is
run through the connector cursor (Snowpark cannot PUT local files in many
setups). Key-pair uses the DER-bytes ``private_key`` pattern confirmed against
the Snowflake docs.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from rich.console import Console

from .config import SnowflakeConfig

console = Console()


def _load_private_key_der(path: str, passphrase: str | None) -> bytes:
    from cryptography.hazmat.primitives import serialization

    pem = Path(path).expanduser().read_bytes()
    key = serialization.load_pem_private_key(
        pem, password=passphrase.encode() if passphrase else None
    )
    return key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _connect_params(cfg: SnowflakeConfig) -> dict[str, Any]:
    params: dict[str, Any] = {
        "account": cfg.account,
        "user": cfg.user,
        "warehouse": cfg.warehouse,
        "database": cfg.database,
        "schema": cfg.schema,
    }
    if cfg.role:
        params["role"] = cfg.role

    if cfg.auth == "keypair":
        if not cfg.private_key_path:
            raise RuntimeError(
                "auth=keypair requires SNOWFLAKE_PRIVATE_KEY_PATH (PEM private key)."
            )
        params["private_key"] = _load_private_key_der(
            cfg.private_key_path, cfg.private_key_passphrase
        )
    else:  # password
        if not cfg.password:
            raise RuntimeError("auth=password requires SNOWFLAKE_PASSWORD.")
        params["password"] = cfg.password
    return params


class SnowflakeSession:
    def __init__(self, cfg: SnowflakeConfig):
        self.cfg = cfg
        self._conn = None

    def __enter__(self) -> "SnowflakeSession":
        import snowflake.connector

        self._conn = snowflake.connector.connect(**_connect_params(self.cfg))
        return self

    def __exit__(self, *exc):
        if self._conn:
            self._conn.close()

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        cur = self._conn.cursor()
        try:
            yield cur
        finally:
            cur.close()

    def execute(self, sql: str, *, echo: bool = True) -> list[tuple]:
        if echo:
            console.print(f"[dim]› {_oneline(sql)}[/dim]")
        with self._cursor() as cur:
            cur.execute(sql)
            try:
                return cur.fetchall()
            except Exception:
                return []

    def execute_script(self, statements: list[str], *, echo: bool = True) -> None:
        for stmt in statements:
            stmt = stmt.strip().rstrip(";")
            if stmt:
                self.execute(stmt, echo=echo)

    def host(self) -> str:
        """The Snowflake host for REST calls (populated after connect)."""
        h = getattr(self._conn, "host", None)
        if not h:
            raise RuntimeError("Snowflake connection has no host; is it connected?")
        return h

    def rest_token(self) -> str:
        """Session token for REST calls (Cortex Agents create/run)."""
        rest = getattr(self._conn, "rest", None)
        token = getattr(rest, "token", None) if rest is not None else None
        if not token:
            raise RuntimeError(
                "No REST session token on the Snowflake connection. The Cortex "
                "Agents REST path requires a token-authenticated session."
            )
        return token

    def put_file(self, local_path: Path, stage_dir: str, *, overwrite: bool = True) -> None:
        """PUT a local file into a stage directory.

        ``stage_dir`` is the fully-qualified stage path WITHOUT the leading ``@``
        (e.g. ``DB.SCHEMA.STAGE/gtm/skills/account-analysis``). AUTO_COMPRESS is
        off (YAML/MD must stay uncompressed); OVERWRITE makes it idempotent.
        """
        local = str(local_path.resolve()).replace("\\", "/")
        sql = (
            f"PUT 'file://{local}' @{stage_dir}/ "
            f"AUTO_COMPRESS=FALSE OVERWRITE={'TRUE' if overwrite else 'FALSE'}"
        )
        console.print(f"[dim]› PUT {local_path.name} → @{stage_dir}/[/dim]")
        with self._cursor() as cur:
            cur.execute(sql)


def _oneline(sql: str, limit: int = 120) -> str:
    s = " ".join(sql.split())
    return s if len(s) <= limit else s[:limit] + " …"
