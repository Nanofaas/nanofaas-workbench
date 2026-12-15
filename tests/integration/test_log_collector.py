import json
import shutil
import socket
import subprocess
import time
import urllib.request
from collections import Counter
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

FIXTURES = Path(__file__).parents[1] / "fixtures" / "fluent-bit"


def docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=False
    )


@pytest.fixture
def deployed(run_playbook, free_port, tmp_path):
    """Loki plus the log collector, deployed; torn down afterwards."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        fb_port = s.getsockname()[1]
    root = tmp_path / "docker"
    (root / "containers").mkdir(parents=True)
    vs = {
        "collect_dir": str(tmp_path / "out"),
        "instances": [
            {"name": "lk", "component": "loki",
             "config": {"port": free_port, "data_dir": str(tmp_path / "loki")}},
            {"name": "lc", "component": "log-collector", "cpuset": "0",
             "config": {
                 "port": fb_port,
                 "docker_root": str(root),
                 "storage_dir": str(tmp_path / "fb"),
                 "cpus": 0.5,
                 "memory_mib": 128,
                 "config_files": {
                     "fluent-bit.conf": str(FIXTURES / "fluent-bit.conf"),
                     "parsers.conf": str(FIXTURES / "parsers.conf"),
                 },
                 "loki": {"host": "127.0.0.1", "port": free_port,
                          "uri": "/loki/api/v1/push", "tls": "Off"},
                 "env": {"FB_HTTP_PORT": str(fb_port)},
             }},
        ],
    }  # fmt: skip
    try:
        done = run_playbook("deploy", vs)
        assert done.returncode == 0, done.stdout + done.stderr
        yield vs, fb_port, free_port, root
    finally:
        run_playbook("undeploy", vs)


def test_collector_is_hardened_and_running(deployed, host_get):
    _, fb_port, loki_port, _ = deployed
    info = json.loads(docker("inspect", "wb-lc").stdout)[0]
    assert info["State"]["Running"] is True
    host = info["HostConfig"]
    assert host["NetworkMode"] == "host"
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"]
    assert "no-new-privileges" in host["SecurityOpt"]
    assert host["NanoCpus"] == 500_000_000
    assert host["Memory"] == 128 * 1024 * 1024
    assert host["LogConfig"] == {
        "Type": "local",
        "Config": {"max-size": "10m", "max-file": "2"},
    }
    env = info["Config"]["Env"]
    assert {"LOKI_HOST=127.0.0.1", "LOKI_TLS=Off", "LOKI_URI=/loki/api/v1/push"} <= set(
        env
    )
    assert f"LOKI_PORT={loki_port}" in env
    # fluent-bit really started and serves its metrics
    metrics = ""
    for _ in range(30):
        metrics = host_get(f"http://127.0.0.1:{fb_port}/api/v2/metrics/prometheus")
        if "fluentbit_input_records_total" in metrics:
            break
        time.sleep(1)
    assert "fluentbit_input_records_total" in metrics


def test_log_line_reaches_loki(deployed):
    _, _, loki_port, root = deployed
    used = shutil.disk_usage(root)
    if used.used / used.total >= 0.9:
        pytest.skip("host disk over 90%: Loki refuses writes")
    (root / "containers" / "app.log").write_text("hello-from-wb\n")
    now = time.time_ns()
    url = (
        f"http://127.0.0.1:{loki_port}/loki/api/v1/query_range"
        f"?query=%7Bjob%3D%22wbtest%22%7D&start={now - 600 * 10**9}"
        f"&end={now + 60 * 10**9}"
    )
    for _ in range(30):
        try:
            if (
                "hello-from-wb"
                in urllib.request.urlopen(url, timeout=5).read().decode()
            ):
                return
        except OSError:
            pass
        time.sleep(1)
    pytest.fail("line never reached Loki")


def test_collect_stores_metrics(deployed, run_playbook, tmp_path):
    vs = deployed[0]
    if docker("info", "--format", "{{.OperatingSystem}}").stdout.strip() == (
        "Docker Desktop"
    ):
        pytest.skip("Docker Desktop: host network not reachable, collect needs Linux")
    done = run_playbook("collect", vs)
    assert done.returncode == 0, done.stdout + done.stderr
    metrics = (tmp_path / "out" / "localhost" / "lc" / "metrics.txt").read_text()
    assert "fluentbit_input_records_total" in metrics


def test_journal_replays_receipts_after_producer_removal(
    deployed, run_playbook, tmp_path
):
    """A collector outage and container deletion must not erase unread receipts."""
    import uuid
    from urllib.parse import urlencode

    # The journald log driver writes the daemon host's journal: Docker Desktop's
    # is its VM's and rootless Docker's the user's, neither the one mounted here.
    engine = docker("info", "--format", "{{.OperatingSystem}} {{.SecurityOptions}}")
    if "Docker Desktop" in engine.stdout or "rootless" in engine.stdout:
        pytest.skip("journald driver writes another host's journal")
    if not Path("/var/log/journal").is_dir() or not Path("/etc/machine-id").is_file():
        pytest.skip("persistent systemd journal required")
    vs, _, loki_port, _ = deployed
    collector = vs["instances"][1]
    assert docker("stop", "wb-lc").returncode == 0
    token = "wb-receipt-" + uuid.uuid4().hex
    receipts = "\n".join(
        json.dumps(
            {"event": "runtime.execution.released", "executionId": f"{token}-{i}"}
        )
        for i in range(50)
    )
    produced = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--log-driver=journald",
            "--name",
            token,
            "-i",
            "busybox:1.36",
            "cat",
        ],
        input=receipts + "\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert produced.returncode == 0, produced.stderr
    assert docker("inspect", token).returncode != 0
    config = (FIXTURES / "fluent-bit.conf").read_text()
    start, end = config.index("[INPUT]"), config.index("[OUTPUT]")
    config = (
        config[:start]
        + """[INPUT]
    Name              systemd
    Tag               test.journal
    Path              /var/log/journal
    DB                /var/lib/fluent-bit/journal.db
    Read_From_Tail    Off
    Systemd_Filter    CONTAINER_NAME="""
        + token
        + "\n\n"
        + config[end:]
    )
    path = tmp_path / "journal.conf"
    path.write_text(config)
    collector["config"]["journal"] = True
    collector["config"]["config_files"]["fluent-bit.conf"] = str(path)
    done = run_playbook("deploy", vs)
    assert done.returncode == 0, done.stdout + done.stderr
    params = urlencode(
        {
            "query": '{job="wbtest"} |= "' + token + '"',
            "start": time.time_ns() - 300 * 10**9,
            "limit": 1000,
        }
    )
    url = f"http://127.0.0.1:{loki_port}/loki/api/v1/query_range?{params}"
    expected = {f"{token}-{i}" for i in range(50)}

    def received() -> Counter:
        body = json.loads(urllib.request.urlopen(url, timeout=5).read())
        return Counter(
            json.loads(json.loads(line)["MESSAGE"])["executionId"]
            for stream in body["data"]["result"]
            for _, line in stream["values"]
        )

    for _ in range(30):
        try:
            if set(received()) == expected:
                break
        # Loki starting up, or a line that is not a receipt yet.
        except (OSError, ValueError, KeyError, TypeError):
            pass
        time.sleep(1)
    else:
        pytest.fail("journal receipts were lost after producer removal")
    # The stored journal cursor survives a restart: nothing is sent twice.
    assert docker("restart", "wb-lc").returncode == 0
    info = json.loads(docker("inspect", "wb-lc").stdout)[0]
    assert any(
        mount["Destination"] == "/var/log/journal" and not mount["RW"]
        for mount in info["Mounts"]
    )
    time.sleep(15)  # longer than fluent-bit takes to re-read and flush
    assert received() == Counter(expected)


def _journal_vars(tmp_path, journal_dir, machine_id) -> dict:
    return {
        "log_collector_journal_dir": str(journal_dir),
        "log_collector_machine_id": str(machine_id),
        "instances": [
            {"name": "lcj", "component": "log-collector",
             "config": {
                 "port": 2020,
                 "docker_root": str(tmp_path / "docker"),
                 "storage_dir": str(tmp_path / "fb"),
                 "journal": True,
                 "config_files": {
                     "fluent-bit.conf": str(FIXTURES / "fluent-bit.conf"),
                     "parsers.conf": str(FIXTURES / "parsers.conf"),
                 },
                 "loki": {"host": "127.0.0.1", "port": 1},
             }},
        ],
    }  # fmt: skip


@pytest.mark.parametrize(
    ("missing", "message"),
    [
        ("journal", "needs a persistent journal directory at"),
        ("machine-id", "needs a machine ID file at"),
        # What an earlier unchecked mount left behind.
        ("machine-id-dir", "needs a machine ID file at"),
    ],
)
def test_journal_sources_must_exist(run_playbook, tmp_path, missing, message):
    """Refuse a journal mount Docker would create as an empty directory.

    Reproduced: binding a missing /etc/machine-id made Docker create a
    directory there, which breaks systemd on the host.
    """
    journal, machine_id = tmp_path / "journal", tmp_path / "machine-id"
    if missing != "journal":
        journal.mkdir()
    if missing == "machine-id-dir":
        machine_id.mkdir()
    elif missing != "machine-id":
        machine_id.write_text("0" * 32 + "\n")
    done = run_playbook("deploy", _journal_vars(tmp_path, journal, machine_id))
    try:
        assert done.returncode != 0
        assert message in done.stdout
        assert not journal.is_dir() or missing != "journal"
        assert not machine_id.exists() or missing != "machine-id"
        assert machine_id.is_dir() == (missing == "machine-id-dir")
        assert docker("inspect", "wb-lcj").returncode != 0
    finally:
        run_playbook("undeploy", _journal_vars(tmp_path, journal, machine_id))


def test_a_linked_machine_id_is_accepted(run_playbook, tmp_path):
    journal, target = tmp_path / "journal", tmp_path / "real-machine-id"
    journal.mkdir()
    target.write_text("0" * 32 + "\n")
    (tmp_path / "machine-id").symlink_to(target)
    vs = _journal_vars(tmp_path, journal, tmp_path / "machine-id")
    try:
        done = run_playbook("deploy", vs)
        assert "machine ID file" not in done.stdout
        assert docker("inspect", "wb-lcj").returncode == 0, done.stdout
    finally:
        run_playbook("undeploy", vs)
