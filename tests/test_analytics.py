"""Fix 12: each company's records export to Parquet, and the dispute report reads the right numbers."""
from analytics import export, report
from tests.conftest import post, reset


def test_export_and_report_after_the_demo_scenarios(agents, tmp_path):
    reset(agents)
    for number in ("INV-1001", "INV-1002", "INV-1003", "INV-1004", "INV-1005", "INV-1006"):
        post(f"{agents['supplier']}/ops/invoices/{number}/send")
    lake = tmp_path / "lake"
    for company in ("buyer", "supplier"):
        counts = export.export(company, agents["data_dir"] / f"{company}.db", lake)
        assert counts["audit"] > 0 and counts["disputes"] == 5

    b = report.report("buyer", lake)
    assert b["invoices"] == 6 and b["disputes"] == 5
    assert b["invoices_by_status"]["approved_for_payment"] == 3          # 1001 clean, 1002 and 1004 net of credit
    assert b["disputes_by_outcome"] == {"resolved": 3, "pending_approval": 1, "escalated": 1}
    assert b["credit_recovered_inr"] == 7500 and b["auto_approved_settlements"] == 3
    assert b["avg_rounds_to_resolve"] == 1.0
    assert b["touchless_rate"] == round(1 / 6, 3)                       # only INV-1001 had no dispute

    s = report.report("supplier", lake)
    assert s["credit_notes"] == 2 and s["credit_issued_inr"] == 7500
    assert (lake / "buyer" / "audit").is_dir()                          # partitioned by day
    assert any(p.name.startswith("day=") for p in (lake / "buyer" / "audit").iterdir())
