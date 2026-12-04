import json
from unittest.mock import patch

import pytest

from harness_adapters.penguin_recorded import inspect_main_container


def info(service, ident):
    return {"Id": ident, "Config": {"Labels": {
        "com.docker.compose.service": service,
        "com.docker.compose.project": "isolated-trial",
    }}}


def test_main_hostname():
    with patch("subprocess.check_output", return_value=json.dumps([info("main", "solver")])) as call:
        assert inspect_main_container("solver")["Id"] == "solver"
        assert call.call_count == 1


def test_shared_hostname_selects_main_in_same_project():
    with patch("subprocess.check_output", side_effect=[
        json.dumps([info("harbor-docker-egress-control-sidecar", "proxy")]),
        "solver\n", json.dumps([info("main", "solver")]),
    ]) as call:
        assert inspect_main_container("proxy")["Id"] == "solver"
        args = call.call_args_list[1].args[0]
        assert "label=com.docker.compose.project=isolated-trial" in args
        assert "label=com.docker.compose.service=main" in args


def test_ambiguous_main_fails_closed():
    with patch("subprocess.check_output", side_effect=[
        json.dumps([info("harbor-docker-egress-control-sidecar", "proxy")]),
        "solver1\nsolver2\n",
    ]):
        with pytest.raises(RuntimeError, match="exactly one main"):
            inspect_main_container("proxy")
