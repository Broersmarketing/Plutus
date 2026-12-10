"""tools/build_dashboard.py: the page embeds tool figures unchanged and loads nothing from the network."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.fixtures import seed_demo  # noqa: E402

PY = sys.executable


def build(tmp_path, as_of="2026-09-30"):
    db_file = tmp_path / "demo.db"
    seed_demo.build(str(db_file))
    out = tmp_path / "dash.html"
    env = {**os.environ, "PLUTUS_RUN_LOG": str(tmp_path / "log.jsonl")}
    res = subprocess.run([PY, str(ROOT / "tools" / "build_dashboard.py"), "--db", str(db_file),
                          "--as-of", as_of, "--out", str(out)], capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stdout + res.stderr
    html = out.read_text(encoding="utf-8")
    data = json.loads(re.search(r"const DATA = (\{.*?\});\nconst \$", html, re.S).group(1).replace("<\\/", "</"))
    return json.loads(res.stdout), html, data


def test_net_worth_matches_hand_calculation(tmp_path):
    # Hand calculation from seed_demo.py on 2026-09-30:
    #   cash 14106.64 + 22700.00 + 930.64 = 37737.28; WLD 136 x 112 = 15232; NLCO 60 x 55 = 3300;
    #   ACME 10 x 280 USD / 1.12 = 2500; BTC 0.1 x 74000 = 7400; home 420000  -> assets 486169.28
    #   mortgage 257500 + card 61.30 -> liabilities 257561.30; net worth 228607.98
    summary, _, data = build(tmp_path)
    assert summary["net_worth"] == "228607.98"
    assert data["summary"]["assets"] == "486169.28"
    assert data["summary"]["liabilities"] == "257561.30"


def test_change_since_previous_month_end(tmp_path):
    # Previous point is 2026-08-31. September cash moves, by hand:
    #   checking: -1100 -13.99 -29 -171.45 +3200 -300 -500 -150 (card bill) = +935.56 -> Aug 13171.08
    #   savings +300 -> Aug 22400.00; broker +500 -(4 x 112 + 1) = +51 -> Aug 879.64; cash 36450.72
    # WLD 132 x 109 = 14388; NLCO 60 x 54 = 3240; ACME 10 x 270 / 1.14 = 2368.42; BTC 0.1 x 71000 = 7100;
    # home 420000 -> assets 483547.14; mortgage 259000 (latest statement <= date) + card 150 = 259150
    # net worth 224397.14; change = 228607.98 - 224397.14 = 4210.84
    _, _, data = build(tmp_path)
    ch = data["change"]
    assert ch["since"] == "2026-08-31"
    assert ch["change"] == "4210.84"


def test_no_network_and_no_full_account_reference(tmp_path):
    _, html, _ = build(tmp_path)
    assert "http://" not in html.replace("http://www.w3.org/2000/svg", "")
    assert "https://" not in html
    assert "NL00DEMO0000000001" not in html          # the full IBAN never reaches the page
    assert "default-src 'none'" in html               # the page forbids itself any request


def test_empty_ledger_builds_a_page(tmp_path):
    db_file = tmp_path / "empty.db"
    env = {**os.environ, "PLUTUS_RUN_LOG": str(tmp_path / "log.jsonl")}
    subprocess.run([PY, str(ROOT / "tools" / "db_init.py"), "--db", str(db_file)], check=True, capture_output=True, env=env)
    out = tmp_path / "dash.html"
    res = subprocess.run([PY, str(ROOT / "tools" / "build_dashboard.py"), "--db", str(db_file),
                          "--as-of", "2026-09-30", "--out", str(out)], capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads(res.stdout)["net_worth"] == "0.00"
    assert out.exists()


def test_insight_section_carries_the_tools_own_figures(tmp_path):
    _, html, data = build(tmp_path)
    ins = data["insight"]
    last30 = ins["changes"][0]
    # 30 days before 2026-09-30 is 2026-08-31: the same change as test_change_since_previous_month_end
    assert (last30["from"], last30["change"]) == ("2026-08-31", "4210.84")
    from decimal import Decimal
    for c in ins["changes"]:
        assert sum(Decimal(v) for v in c["parts"].values()) == Decimal(c["change"])
    assert ins["income"]["totals"]["dividends"] == "45.00"           # the one NLCO dividend in seed_demo.py
    assert ins["budget"]["ok"] and ins["goals"]["ok"] and ins["dates"]["ok"]
    assert 'id="insight"' in html and "renderInsight()" in html


def test_link_to_the_latest_year_review_only_when_one_exists(tmp_path):
    _, html, data = build(tmp_path)
    assert data["meta"]["year_review"] is None                     # nothing next to the page yet
    for y in ("2024", "2025"):
        (tmp_path / f"year_review_{y}.html").write_text("x", encoding="utf-8")
    (tmp_path / "year_review_notes.html").write_text("x", encoding="utf-8")   # not a year: ignored
    _, html, data = build(tmp_path)
    assert data["meta"]["year_review"] == {"file": "year_review_2025.html", "label": "2025"}
    assert "DATA.meta.year_review" in html


def test_shared_regions_are_marked_in_the_template():
    # build_dashboard.py --year-review copies these regions into the year-review page
    text = (ROOT / "tools" / "lib" / "dashboard_template.html").read_text(encoding="utf-8")
    assert text.count("/*@shared*/") == text.count("/*@end*/") == 4
    assert "const DATA = /*__DASHBOARD_DATA__*/null;\nconst $ = " in text   # other tests parse this seam
