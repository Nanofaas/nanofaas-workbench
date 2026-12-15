"""The pod branch of the roles, against a stub helm and a non-local target."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "chart"


@pytest.fixture
def stub_helm(tmp_path):
    """Put a helm on PATH that records the values and the chart it was given."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "helm"
    script.write_text(
        f"""#!/bin/sh
case "$1" in
  version) echo 'version.BuildInfo{{Version:"v3.16.4"}}';;
  list) echo '[]';;
  upgrade)
    for a in "$@"; do
      case "$a" in
        -f=*) cp "${{a#-f=}}" {tmp_path}/values.yaml;;
        /*) [ -f "$a/Chart.yaml" ] && echo "$a" > {tmp_path}/chart.log;;
      esac
    done
    echo '1//' > {tmp_path}/job.state
    echo '{{"info":{{"status":"deployed"}}}}';;
  *) echo '{{}}';;
esac
"""
    )
    script.chmod(0o755)
    # kubectl get job: active/succeeded/failed from job.state; nothing = no Job.
    kubectl = bindir / "kubectl"
    kubectl.write_text(f"""#!/bin/sh
case "$*" in
  *"get pods"*)
    if [ -f {tmp_path}/pending_once ]; then
      rm {tmp_path}/pending_once; echo Pending
    else
      cat {tmp_path}/pod.state 2>/dev/null || echo Running
    fi;;
  *) cat {tmp_path}/job.state 2>/dev/null;;
esac
exit 0
""")
    kubectl.chmod(0o755)
    return {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}, tmp_path


@pytest.fixture
def remote(tmp_path):
    inv = tmp_path / "inv.ini"
    inv.write_text(
        f"box ansible_connection=local ansible_python_interpreter={sys.executable}\n"
    )
    return str(inv)


def lc_vars(name: str, **config) -> dict:
    fixtures = ROOT / "tests/fixtures/fluent-bit"
    return {
        "collect_dir": "/tmp/unused",
        "instances": [
            {
                "name": name,
                "component": "log-collector",
                "form": "pod",
                "config": {
                    "port": 2020,
                    "storage_dir": f"/tmp/{name}-storage",
                    "config_files": {
                        "fluent-bit.conf": str(fixtures / "fluent-bit.conf"),
                        "parsers.conf": str(fixtures / "parsers.conf"),
                    },
                    "loki": {"host": "127.0.0.1", "port": 3100},
                    **config,
                },
            }
        ],
    }


def test_log_collector_pod_without_limits_on_a_remote_target(
    run_playbook, stub_helm, remote
):
    env, tmp = stub_helm
    vs = lc_vars("lcpod")
    try:
        done = run_playbook("deploy", vs, inventory=remote, **env)
        assert done.returncode == 0, done.stdout + done.stderr
        # helm got a chart that exists on the target, not the controller's path
        assert (tmp / "chart.log").read_text().strip() == str(
            tmp / "state/nanofaas-workbench/lcpod/chart"
        )
        values = yaml.safe_load((tmp / "values.yaml").read_text())
        assert values["log_collector"]["resources"] == {}
        assert "Omit" not in json.dumps(values)
        rendered = subprocess.run(
            ["helm", "template", "wb", str(CHART), "-f", str(tmp / "values.yaml")],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        assert rendered.returncode == 0, rendered.stderr
    finally:
        gone = run_playbook("undeploy", vs, inventory=remote, **env)
    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert not (tmp / "state/nanofaas-workbench/lcpod").exists()


def test_log_collector_pod_limits_become_resources(run_playbook, stub_helm, remote):
    env, tmp = stub_helm
    vs = lc_vars("lcres", cpus=0.5, memory_mib=128)
    try:
        done = run_playbook("deploy", vs, inventory=remote, **env)
        assert done.returncode == 0, done.stdout + done.stderr
        values = yaml.safe_load((tmp / "values.yaml").read_text())
        assert values["log_collector"]["resources"] == {"cpu": "0.5", "memory": "128Mi"}
    finally:
        run_playbook("undeploy", vs, inventory=remote, **env)


def test_collect_on_a_pod_is_refused(run_playbook):
    done = run_playbook("collect", lc_vars("lcc"))
    assert done.returncode != 0
    assert "collect is not implemented for form: pod" in done.stdout + done.stderr


@pytest.mark.parametrize("component", ["node-exporter", "cadvisor"])
def test_pod_form_needs_a_node_name(run_playbook, component):
    vs = {
        "instances": [
            {"name": "x", "component": component, "form": "pod", "config": {}}
        ]
    }
    done = run_playbook("deploy", vs)
    assert done.returncode != 0
    assert "needs config.node_name" in done.stdout + done.stderr


def lg_vars(name: str, out: Path) -> dict:
    return {
        "instances": [
            {"name": name, "component": "loadgen", "form": "pod",
             "config": {"script": "one-shot.js", "output_dir": str(out),
                        "node_name": "worker"}}
        ]
    }  # fmt: skip


def test_loadgen_pod_starts_only_when_missing(run_playbook, stub_helm, remote):
    env, tmp = stub_helm
    out = tmp / "out"
    out.mkdir(mode=0o750)
    out.chmod(0o750)
    vs = lg_vars("lgpod", out)
    try:
        done = run_playbook("deploy", vs, inventory=remote, **env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert (tmp / "values.yaml").exists()
        # The caller's existing output dir keeps its mode.
        assert out.stat().st_mode & 0o777 == 0o750
        # Still running: a repeat deploy is a no-op (helm is not called again).
        (tmp / "values.yaml").unlink()
        done = run_playbook("deploy", vs, inventory=remote, **env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert not (tmp / "values.yaml").exists()
        # Finished (succeeded or failed): a repeat deploy fails, nothing reruns.
        for state in ("0/1/", "0//1"):
            (tmp / "job.state").write_text(state)
            done = run_playbook("deploy", vs, inventory=remote, **env)
            assert done.returncode != 0
            assert "loadgen lgpod already ran; undeploy it first" in done.stdout
            assert not (tmp / "values.yaml").exists()
    finally:
        gone = run_playbook("undeploy", vs, inventory=remote, **env)
    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert not (tmp / "state/nanofaas-workbench/lgpod").exists()


@pytest.mark.parametrize(
    ("component", "config"),
    [
        ("node-exporter", {"node_name": "n"}),
        ("cadvisor", {"node_name": "n"}),
        ("supervisor", {"port": 8099, "prometheus_url": "http://127.0.0.1:9090"}),
    ],
)
def test_pod_undeploy_leaves_no_scratch_dir(
    run_playbook, stub_helm, remote, component, config
):
    env, tmp = stub_helm
    name = f"scratch-{component}"
    vs = {"instances": [{"name": name, "component": component, "form": "pod",
                         "config": config}]}  # fmt: skip
    done = run_playbook("deploy", vs, inventory=remote, **env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (tmp / f"state/nanofaas-workbench/{name}").exists()
    gone = run_playbook("undeploy", vs, inventory=remote, **env)
    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert not (tmp / f"state/nanofaas-workbench/{name}").exists()


@pytest.mark.parametrize("component", ["prometheus", "supervisor"])
@pytest.mark.parametrize("bind", [None, "127.0.0.1"])
def test_pod_service_listener(run_playbook, stub_helm, component, bind):
    env, tmp = stub_helm
    config = {
        "port": 9090,
        "data_dir": str(tmp / "data"),
        "prometheus_url": "http://wb-pr:9090",
    }
    if bind is not None:
        config["bind"] = bind
    vs = {
        "instances": [
            {
                "name": "listener",
                "component": component,
                "form": "pod",
                "config": config,
            }
        ]
    }
    try:
        done = run_playbook("deploy", vs, **env)
        if bind:
            assert done.returncode != 0
            assert "loopback" in done.stdout
        else:
            assert done.returncode == 0, done.stdout + done.stderr
            vals = yaml.safe_load((tmp / "values.yaml").read_text())[component]
            assert vals["bind"] == "0.0.0.0"
            assert any("0.0.0.0" in arg for arg in vals["args"])
            assert "--web.enable-admin-api" not in vals["args"]
    finally:
        run_playbook("undeploy", vs, **env)


def test_loadgen_pod_requires_node_name(run_playbook, tmp_path):
    vs = lg_vars("missing-node", tmp_path / "out")
    del vs["instances"][0]["config"]["node_name"]
    done = run_playbook("deploy", vs)
    assert done.returncode != 0
    assert "needs config.node_name" in done.stdout
    assert not (tmp_path / "out").exists()


def test_active_loadgen_waits_for_running_pod(run_playbook, stub_helm):
    env, tmp = stub_helm
    (tmp / "job.state").write_text("1//")
    (tmp / "pending_once").touch()
    vs = lg_vars("pending", tmp / "node-only-output")
    done = run_playbook("deploy", vs, **env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (tmp / "pending_once").exists()
    assert not (tmp / "node-only-output").exists()
    assert not (tmp / "values.yaml").exists()


def test_active_loadgen_with_failed_pod_is_rejected(run_playbook, stub_helm):
    env, tmp = stub_helm
    (tmp / "job.state").write_text("1//")
    (tmp / "pod.state").write_text("Failed")
    done = run_playbook("deploy", lg_vars("failed", tmp / "out"), **env)
    assert done.returncode != 0
    assert "k6 Job failed" in done.stdout


@pytest.mark.parametrize("cpufreq", [True, False])
def test_node_exporter_pod_respects_cpufreq(run_playbook, stub_helm, remote, cpufreq):
    env, tmp = stub_helm
    vs = {
        "instances": [
            {
                "name": "ne-freq",
                "component": "node-exporter",
                "form": "pod",
                "config": {"node_name": "worker", "cpufreq": cpufreq},
            }
        ]
    }
    try:
        done = run_playbook("deploy", vs, inventory=remote, **env)
        assert done.returncode == 0, done.stdout + done.stderr
        args = yaml.safe_load((tmp / "values.yaml").read_text())["node_exporter"][
            "args"
        ]
        assert ("--no-collector.cpufreq" in args) is (not cpufreq)
    finally:
        run_playbook("undeploy", vs, inventory=remote, **env)


def test_journal_on_a_pod_is_refused_before_helm(run_playbook, stub_helm, remote):
    env, tmp = stub_helm
    done = run_playbook("deploy", lc_vars("lcj", journal=True), inventory=remote, **env)
    assert done.returncode != 0
    assert "config.journal is supported only in container form" in done.stdout
    assert not (tmp / "values.yaml").exists()


def test_a_loadgen_pod_that_never_starts_says_why(run_playbook, stub_helm):
    env, tmp = stub_helm
    (tmp / "job.state").write_text("1//")
    (tmp / "pod.state").write_text("Pending")
    vs = lg_vars("stuck", tmp / "out")
    vs["loadgen_pod_start_retries"] = 1
    done = run_playbook("deploy", vs, **env)
    assert done.returncode != 0
    assert "did not start" in done.stdout
    assert "output_dir" in done.stdout and "node_name" in done.stdout


def test_cadvisor_pod_gets_the_docker_root(run_playbook, stub_helm, remote):
    env, tmp = stub_helm
    config = {"node_name": "n", "docker_root": "/srv/docker"}
    vs = {"instances": [{"name": "cadpod", "component": "cadvisor", "form": "pod",
                         "config": config}]}  # fmt: skip
    try:
        done = run_playbook("deploy", vs, inventory=remote, **env)
        assert done.returncode == 0, done.stdout + done.stderr
        values = yaml.safe_load((tmp / "values.yaml").read_text())
        assert values["cadvisor"]["docker_root"] == "/srv/docker"
    finally:
        run_playbook("undeploy", vs, inventory=remote, **env)
