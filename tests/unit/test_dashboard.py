"""dashboards/openwebui.json: a Grafana template that must keep working with the exporter.

Every openwebui_* metric it queries must exist in the exporter's output (golden files),
every query must be scoped to the selected job and instance (and model/user where those
labels exist), and nothing may point at a particular Grafana, Prometheus or instance.
"""

import json
import re

import pytest
from helpers import ROOT, TESTS

DASHBOARD = ROOT / "dashboards" / "openwebui.json"
SCOPE = ('job="$job"', 'instance="$instance"')
SELECTOR = re.compile(r"(?<![$\w])(openwebui_\w+)\{([^}]*)\}")


def load():
    return json.loads(DASHBOARD.read_text())


def exprs():
    return [t["expr"] for p in load()["panels"] for t in p.get("targets", [])]


def exported() -> dict[str, set[str]]:
    """metric name -> label names, from the golden outputs (default and --message-stats)."""
    labels: dict[str, set[str]] = {}
    lines = [
        line for f in ("seeded.prom", "message_stats.prom") for line in (TESTS / "golden" / f).read_text().splitlines()
    ]
    for line in lines:
        if m := re.match(r"(openwebui_\w+)(?:\{(.*)\})? ", line):
            labels.setdefault(m[1], set()).update(re.findall(r'(\w+)="', m[2] or ""))
    return labels


def test_valid_dashboard():
    d = load()
    assert d["uid"] == "open-webui-prometheus-exporter"
    ids = [p["id"] for p in d["panels"]]
    assert len(ids) == len(set(ids))
    variables = {v["name"]: v for v in d["templating"]["list"]}
    assert list(variables) == ["datasource", "job", "instance", "model", "user"]
    for name in ("model", "user"):
        assert variables[name]["multi"] and variables[name]["includeAll"]
        assert all(s in variables[name]["definition"] for s in SCOPE)


def test_metrics_exist():
    used = {m for e in exprs() for m, _ in SELECTOR.findall(e)}
    assert used, "dashboard queries no openwebui_* metric"
    assert used <= set(exported()), f"not exported: {sorted(used - set(exported()))}"


@pytest.mark.parametrize("expr", exprs())
def test_queries_are_scoped(expr):
    labels = exported()
    for metric, selector in SELECTOR.findall(expr):
        assert all(s in selector for s in SCOPE), f"{metric}{{{selector}}}"
        for name in ("model", "user"):
            if name in labels.get(metric, set()) and metric != "openwebui_model_info":
                assert f'{name}=~"${name}"' in selector, f"{metric} not filtered by ${name}"
    assert not re.search(r"(?<![$\w])openwebui_\w+(?![\w{])", expr), f"unscoped metric in {expr}"


def test_user_panels_explain_missing_user_labels():
    """With --user-label none the user panels say why they are empty."""
    for panel in load()["panels"]:
        if any("openwebui_user_" in t["expr"] for t in panel.get("targets", [])):
            assert "--user-label none" in panel["fieldConfig"]["defaults"]["noValue"], panel["title"]


MESSAGE_STATS = re.compile(r"openwebui_(model_detail_tokens|response_)")


def test_message_stats_panels_explain_missing_data():
    """Without --message-stats these panels say which option they need."""
    panels = [p for p in load()["panels"] if any(MESSAGE_STATS.search(t["expr"]) for t in p.get("targets", []))]
    assert len(panels) >= 5
    for panel in panels:
        assert "--message-stats" in panel["fieldConfig"]["defaults"]["noValue"], panel["title"]


def test_no_fixed_datasource_or_environment():
    text = DASHBOARD.read_text()
    uids = set(re.findall(r'"uid": "([^"]+)"', text)) - {"open-webui-prometheus-exporter"}
    assert uids == {"${datasource}"}
    assert not re.search(r"https?://|\.ts\.net|\.local\b|\b\d{1,3}(\.\d{1,3}){3}\b", text)
