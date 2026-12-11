import json
import subprocess

import pytest

from ch_cli_tools import utils
from ch_cli_tools.utils import get_cluster_ip

HOST_ADDRESS = "192.168.1.5"
CLUSTER_IP = "10.101.20.103"

DOCKER_DESKTOP_INGRESS = {
    "spec": {"type": "LoadBalancer", "clusterIP": CLUSTER_IP},
    "status": {"loadBalancer": {"ingress": [{"hostname": "localhost"}]}},
}
TUNNELED_INGRESS = {
    "spec": {"type": "LoadBalancer", "clusterIP": CLUSTER_IP},
    "status": {"loadBalancer": {"ingress": [{"ip": "10.96.0.50"}]}},
}
PENDING_INGRESS = {
    "spec": {"type": "LoadBalancer", "clusterIP": CLUSTER_IP},
    "status": {"loadBalancer": {}},
}


@pytest.fixture
def cluster(monkeypatch):
    """A docker-desktop-like cluster: no minikube, cluster-info without ips."""
    state = {"ingress_svc": None}

    def check_output(cmd, timeout=None):
        if cmd[0] == "minikube":
            raise FileNotFoundError("minikube")
        if cmd[:2] == ["kubectl", "-n"] and "ingress-nginx-controller" in cmd:
            if state["ingress_svc"] is None:
                raise subprocess.CalledProcessError(1, cmd)
            return json.dumps(state["ingress_svc"]).encode()
        if cmd[1:] == ["config", "current-context"]:
            return b"docker-desktop\n"
        if cmd[1:] == ["cluster-info"]:
            return b"Kubernetes control plane is running at https://kubernetes.docker.internal:6443\n"
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(utils.subprocess, "check_output", check_output)
    monkeypatch.setattr(utils, "get_host_address", lambda: HOST_ADDRESS)
    return state


def test_in_cluster_address_is_the_ingress_cluster_ip_when_the_load_balancer_has_only_a_hostname(cluster):
    cluster["ingress_svc"] = DOCKER_DESKTOP_INGRESS

    assert get_cluster_ip(local=True, in_cluster=True) == CLUSTER_IP


def test_host_address_is_kept_for_the_developer_machine_when_the_load_balancer_has_only_a_hostname(cluster):
    cluster["ingress_svc"] = DOCKER_DESKTOP_INGRESS

    assert get_cluster_ip(local=True) == HOST_ADDRESS


@pytest.mark.parametrize("in_cluster", [False, True])
def test_load_balancer_ip_wins(cluster, in_cluster):
    cluster["ingress_svc"] = TUNNELED_INGRESS

    assert get_cluster_ip(local=True, in_cluster=in_cluster) == "10.96.0.50"


def test_pending_load_balancer_does_not_use_the_cluster_ip(cluster):
    cluster["ingress_svc"] = PENDING_INGRESS

    assert get_cluster_ip(local=True, in_cluster=True) == HOST_ADDRESS


def test_no_ingress_controller_falls_back_to_the_host_address(cluster):
    assert get_cluster_ip(local=True, in_cluster=True) == HOST_ADDRESS
