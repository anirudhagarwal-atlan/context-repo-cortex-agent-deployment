#!/usr/bin/env python3
"""Sanity-check the Snowflake keypair connection configured in .env.
Read-only: connects and prints CURRENT_ACCOUNT/USER/ROLE/WAREHOUSE/REGION.

Run:  .venv/bin/python scripts/test_snowflake_conn.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from atlan_cortex_deploy.config import Config
from atlan_cortex_deploy.snowflake_session import SnowflakeSession

cfg = Config.load(str(ROOT / "config/deployment.yaml"))
sf = cfg.snowflake
print(f"connecting: account={sf.account} user={sf.user} role={sf.role} "
      f"wh={sf.warehouse} auth={sf.auth}")
try:
    with SnowflakeSession(sf) as s:
        rows = s.execute(
            "select current_account(), current_user(), current_role(), "
            "current_warehouse(), current_region(), current_version()",
            echo=False,
        )
        print("OK ->", rows)
except Exception as e:
    print("CONNECT_FAIL:", type(e).__name__, str(e)[:500])
    sys.exit(1)
