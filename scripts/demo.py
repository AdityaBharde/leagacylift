"""End-to-end runnable demo for LegacyLift AI.

Demonstrates:
1. Importing a legacy Oracle financial query, deterministic conversion, parity pass,
   human approval, and bundle export.
2. An intentionally failed conversion rejected by parity & hard-blocked from approval.
3. An AI-assisted proposal for a flagged unsupported query (`CONNECT BY`),
   parity validation, human review, approval, and reproducible bundle export.

Run with:
    .\\.venv\\Scripts\\python.exe scripts/demo.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from legacylift.api.app import create_app


def _banner(title: str) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def main() -> None:
    export_root = Path("exports") / "demo"
    app = create_app(db_url=":memory:", export_root=export_root)
    client = TestClient(app)

    # ------------------------------------------------------------------
    # Scenario 1: Supported Oracle query -> deterministic -> parity -> approve -> export
    # ------------------------------------------------------------------
    _banner("1. Import & Deterministic Conversion (Supported Oracle Query)")
    supported_sql = (
        "SELECT t.account, NVL(a.tier, 'STANDARD') AS tier, "
        "ROUND(SUM(NVL(t.amount, 0)), 2) AS total_amount "
        "FROM transactions t "
        "INNER JOIN accounts a ON t.account = a.account "
        "GROUP BY t.account, NVL(a.tier, 'STANDARD') "
        "ORDER BY t.account"
    )
    res = client.post(
        "/migrations",
        json={
            "name": "account_balances_report",
            "source_sql": supported_sql,
            "target_dialect": "bigquery",
        },
    )
    res.raise_for_status()
    mig1 = res.json()
    mig1_id = mig1["migration_id"]
    print(f"Imported migration {mig1_id} -> state={mig1['state']}")

    conv1 = client.post(f"/migrations/{mig1_id}/convert").json()
    print(f"Converted (v{conv1['target_version']}): state={conv1['state']}")
    print(f"Target SQL:\n{conv1['target_sql']}")

    val1 = client.post(f"/migrations/{mig1_id}/validate").json()
    print(f"Parity validation: state={val1['state']}, passed={val1['parity_report']['passed']}")
    print(f"Summary: {val1['parity_report']['summary']}")

    app1 = client.post(
        f"/migrations/{mig1_id}/review",
        json={"approved": True, "reviewer": "lead_data_eng", "notes": "Parity verified."},
    ).json()
    print(f"Review decision: state={app1['state']}, human_reviewed={app1['human_reviewed']}")

    exp1 = client.post(f"/migrations/{mig1_id}/export").json()
    print(f"Exported bundle to {exp1['output_dir']}: {list(exp1['files'].keys())}")

    # ------------------------------------------------------------------
    # Scenario 2: Intentionally failed conversion -> parity fails -> approval blocked -> corrected candidate approved
    # ------------------------------------------------------------------
    _banner("2. Failed Conversion Rejected by Parity & Corrected Candidate Approved")
    bad_mig = client.post(
        "/migrations",
        json={
            "name": "mismatched_balance_check",
            "source_sql": (
                "SELECT account, ROUND(SUM(NVL(amount, 0)), 2) AS total_amount "
                "FROM transactions GROUP BY account ORDER BY account"
            ),
            "target_dialect": "bigquery",
        },
    ).json()
    bad_id = bad_mig["migration_id"]

    # Inject a deliberately wrong target_sql via store to simulate a semantic bug
    stored_bad = app.state.store.get_migration(bad_id)
    assert stored_bad is not None
    stored_bad.target_sql = (
        "SELECT account, ROUND(SUM(COALESCE(amount, 0)), 2) + 1.00 AS total_amount "
        "FROM transactions GROUP BY account ORDER BY account"
    )
    stored_bad.target_version = 1
    app.state.store.save_migration(stored_bad)

    val_bad = client.post(f"/migrations/{bad_id}/validate").json()
    print(
        f"Parity validation (bad candidate): state={val_bad['state']}, "
        f"passed={val_bad['parity_report']['passed']}"
    )
    print(f"Failure summary: {val_bad['parity_report']['summary']}")

    blocked = client.post(
        f"/migrations/{bad_id}/review",
        json={"approved": True, "reviewer": "lead_data_eng", "notes": "Force approve"},
    )
    print(f"Attempted approval HTTP {blocked.status_code}: {blocked.json()['detail']}")

    # Now re-convert deterministically to produce the corrected candidate, re-validate, and approve
    conv_fixed = client.post(f"/migrations/{bad_id}/convert").json()
    print(f"Corrected candidate (v{conv_fixed['target_version']}): state={conv_fixed['state']}")
    val_fixed = client.post(f"/migrations/{bad_id}/validate").json()
    print(f"Parity validation (corrected): state={val_fixed['state']}, passed={val_fixed['parity_report']['passed']}")
    app_fixed = client.post(
        f"/migrations/{bad_id}/review",
        json={"approved": True, "reviewer": "lead_data_eng", "notes": "Corrected candidate verified."},
    ).json()
    print(f"Corrected candidate review: state={app_fixed['state']}, human_reviewed={app_fixed['human_reviewed']}")

    # ------------------------------------------------------------------
    # Scenario 3: Flagged unsupported query -> AI proposal (unverified=True) -> approval blocked without parity
    # ------------------------------------------------------------------
    _banner("3. Flagged Query -> AI Proposal (unverified=True) -> Governance Gate")
    flagged_sql = (
        "SELECT account_id, parent_account_id, account_name, LEVEL "
        "FROM accounts "
        "START WITH parent_account_id IS NULL "
        "CONNECT BY PRIOR account_id = parent_account_id"
    )
    mig3 = client.post(
        "/migrations",
        json={
            "name": "account_hierarchy_cte",
            "source_sql": flagged_sql,
            "target_dialect": "bigquery",
        },
    ).json()
    mig3_id = mig3["migration_id"]
    print(f"Imported flagged query {mig3_id} -> state={mig3['state']}")

    ai3 = client.post(
        f"/migrations/{mig3_id}/ai-propose",
        json={"guidance": "Rewrite CONNECT BY as a standard recursive CTE"},
    ).json()
    latest_prop = ai3["ai_proposals"][-1]
    print(
        f"AI Proposal {latest_prop['proposal_id']} "
        f"(model={latest_prop['model_name']}, unverified={latest_prop['unverified']}):"
    )
    print(ai3["target_sql"])

    blocked_ai = client.post(
        f"/migrations/{mig3_id}/review",
        json={
            "approved": True,
            "reviewer": "principal_architect",
            "notes": "Attempt approval before parity validation.",
        },
    )
    print(f"Attempted AI approval before parity HTTP {blocked_ai.status_code}: {blocked_ai.json()['detail']}")

    _banner("Demo Complete")


if __name__ == "__main__":
    main()
