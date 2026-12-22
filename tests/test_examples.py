from pathlib import Path

import pytest
import yaml

from anomaly_detection.check import samples_needed
from anomaly_detection.config import load_config
from anomaly_detection.models import create_model
from anomaly_detection.runner import Runner

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.mark.parametrize(
    "path",
    [
        "config.example.yaml",
        "compose/config-prometheus.yaml",
        "quickstart/config.yaml",
    ],
)
def test_example_configs_load_and_build_models(path, monkeypatch):
    monkeypatch.setenv("METRICS_TOKEN", "x")
    monkeypatch.setenv("METRICS_URL", "http://prometheus:9090")
    cfg = load_config(EXAMPLES / path)
    for d in cfg.detectors:
        create_model(d.model.kind, dict(d.model.params), cfg.interval_of(d))
    for st in Runner(cfg, client=None).states:
        # a shorter backfill leaves the detector silent after every restart
        assert samples_needed(st) <= st.backfill / st.interval + 1, st.cfg.name


@pytest.mark.parametrize(
    "path", ["compose/compose.yaml", "compose/prometheus.yml", "quickstart/compose.yaml"]
)
def test_example_yaml_parses(path):
    assert yaml.safe_load((EXAMPLES / path).read_text())


def scrape_jobs(config):
    return {
        job["job_name"]: job["static_configs"][0]["targets"] for job in config["scrape_configs"]
    }


def test_default_demo_scrapes_input_and_scores_with_one_prometheus():
    compose = yaml.safe_load((EXAMPLES / "compose/compose.yaml").read_text())
    services = {k: v for k, v in compose["services"].items() if not v.get("profiles")}
    assert set(services) == {
        "generator",
        "seed-prometheus",
        "prometheus-init",
        "prometheus",
        "detector",
    }
    assert "config-prometheus.yaml" in services["detector"]["volumes"][0]
    config = load_config(EXAMPLES / "compose/config-prometheus.yaml")
    assert str(config.datasource.url).rstrip("/") == "http://prometheus:9090"
    command = services["seed-prometheus"]["command"]
    gap = int(command[command.index("--seed-end-offset") + 1])
    assert 0 < gap < min(config.stale_after_of(d) for d in config.detectors)
    assert services["prometheus"]["depends_on"]["prometheus-init"]["condition"] == (
        "service_completed_successfully"
    )
    prom = yaml.safe_load((EXAMPLES / "compose/prometheus.yml").read_text())
    assert scrape_jobs(prom) == {"demo": ["generator:9100"], "anomaly-detection": ["detector:8080"]}


@pytest.mark.parametrize(
    ("manifest", "target", "retention"),
    [
        ("sidecar.yaml", "127.0.0.1:8080", "1d"),
        ("shadow/shadow.yaml", "anomaly-detection:8080", "30d"),
    ],
)
def test_kubernetes_score_store_scrapes_detector(manifest, target, retention, tmp_path):
    path = EXAMPLES / "kubernetes" / manifest
    docs = list(yaml.safe_load_all(path.read_text()))
    configs = {d["metadata"]["name"]: d["data"] for d in docs if d["kind"] == "ConfigMap"}
    detector = tmp_path / "detector.yaml"
    detector.write_text(
        configs["anomaly-detection-config"]["config.yaml"]
        .replace("<prometheus-service>", "prometheus")
        .replace("<metrics-namespace>", "monitoring")
    )
    assert load_config(detector).detectors
    pods = [d["spec"]["template"]["spec"] for d in docs if d["kind"] == "Deployment"]
    [(pod, prom)] = [
        (pod, c)
        for pod in pods
        for c in pod["containers"]
        if c["image"].startswith("prom/prometheus:")
    ]
    volumes = {v["name"]: v for v in pod["volumes"]}
    mounts = {m["mountPath"]: volumes[m["name"]] for m in prom["volumeMounts"]}
    assert "--config.file=/etc/prometheus/prometheus.yml" in prom["args"]
    assert "--storage.tsdb.path=/prometheus" in prom["args"]
    data = configs[mounts["/etc/prometheus"]["configMap"]["name"]]
    scrape = yaml.safe_load(data["prometheus.yml"])
    assert scrape_jobs(scrape) == {"anomaly-detection": [target]}
    assert scrape["storage"]["tsdb"]["retention"]["time"] == retention
    if retention == "30d":
        [claim] = [d for d in docs if d["kind"] == "PersistentVolumeClaim"]
        assert claim["metadata"]["name"] == "prometheus-data"
        assert mounts["/prometheus"]["persistentVolumeClaim"]["claimName"] == "prometheus-data"
        service = next(
            d
            for d in docs
            if d["kind"] == "Service" and d["metadata"]["name"] == "prometheus-scores"
        )
        assert service["spec"]["ports"][0]["port"] == 9090
    else:
        assert "emptyDir" in mounts["/prometheus"]
