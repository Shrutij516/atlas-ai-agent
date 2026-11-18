"""Run the REAL FastAPI app (backend/main.py) against an isolated SQLite DB.

No application code is changed: db.py is exec'd with a scratch __file__ (see
common.install_isolated_db) and ChatGroq is swapped for the retrying/accounting
subclass before main is imported. Used by eval_hitl.py.

  EVAL_DB_NAME=hitl EVAL_PORT=18765 backend/.venv/bin/python evals/serve_isolated.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
import common  # noqa: E402

graph, tools, db_path = common.import_backend(os.environ.get("EVAL_DB_NAME", "hitl"))
print(f"isolated DB: {db_path}", flush=True)

import uvicorn  # noqa: E402
import main  # noqa: E402  (backend/main.py; imports the already-patched graph/tools)

# The API requires a signed-in user. eval_hitl.py passes a throwaway account
# for this isolated DB through the environment.
if os.environ.get("EVAL_USERNAME"):
    import auth  # noqa: E402

    auth.create_user(os.environ["EVAL_USERNAME"], os.environ["EVAL_PASSWORD"])

uvicorn.run(main.app, host="127.0.0.1", port=int(os.environ.get("EVAL_PORT", "18765")), log_level="warning")
