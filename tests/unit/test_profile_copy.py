# Copyright (c) Microsoft. All rights reserved.

"""Unit tests for the launch-time profile copy and the proxy command line.

``launch`` stores the raw profile YAML in the ``user.dtu.profile-yaml``
instance config key and ``update`` reads it back from there, never from a
file inside the environment.

Run with: uv run pytest tests/unit/test_profile_copy.py -v
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from amplifier_bundle_digital_twin_universe import engine, incus
from amplifier_bundle_digital_twin_universe.profile import (
    Base,
    Profile,
    PypiOverrides,
    PypiOverridePackage,
)
from .test_admission import launch_infra  # noqa: F401

_PROFILE_KEY = "user.dtu.profile-yaml"

_STORED_YAML = """\
name: stored-profile
description: Profile stored at launch
base:
  image: ubuntu:24.04
update:
  cmds:
    - echo "stored-update ${MARKER}"
"""


def test_launch_stores_raw_profile_in_instance_config(launch_infra, monkeypatch):  # noqa: F811
    profile, observed, _ = launch_infra
    raw = Path(profile).read_text() + "update:\n  cmds:\n    - echo ${MARKER}\n"
    Path(profile).write_text(raw)
    pushed = []
    monkeypatch.setattr(incus, "file_push", lambda name, srcs, dest, **k: pushed.append(dest))

    engine.launch(profile, {"MARKER": "launch-value"}, name="stored-copy")

    config = observed[0]["config"]
    assert config[_PROFILE_KEY] == raw
    assert "launch-value" not in config[_PROFILE_KEY]
    assert not any("profile.yaml" in dest for dest in pushed)


@pytest.fixture
def running_env(monkeypatch):
    config = {"user.dtu.profile": "stored-profile", _PROFILE_KEY: _STORED_YAML}
    monkeypatch.setattr(incus, "check_incus", lambda: None)
    monkeypatch.setattr(incus, "container_exists", lambda name: True)
    monkeypatch.setattr(incus, "get_instance_state", lambda name: "Running")
    monkeypatch.setattr(incus, "get_config", lambda name, key: config.get(key, ""))
    pull = MagicMock(side_effect=AssertionError("must not read from the environment"))
    monkeypatch.setattr(incus, "file_pull", pull)
    monkeypatch.setattr(engine, "_wait_for_gateway", lambda name: "10.1.0.1")
    ran = []
    monkeypatch.setattr(engine, "_run_provisioning", lambda name, cmds: ran.extend(cmds))
    return config, ran, pull


def test_update_reads_stored_profile_copy(running_env, monkeypatch):
    _, ran, pull = running_env
    fallback = MagicMock(side_effect=AssertionError("must not resolve the profile by name"))
    monkeypatch.setattr(engine, "load_profile", fallback)

    result = engine.update("candidate", {"MARKER": "update-value"}, skip_readiness=True)

    assert ran == ['echo "stored-update update-value"']
    assert result["profile"] == "stored-profile"
    assert result["cmds_run"] == 1
    assert not pull.called
    assert not fallback.called


def test_update_without_stored_copy_resolves_profile_by_name(running_env, monkeypatch, tmp_path):
    config, ran, pull = running_env
    del config[_PROFILE_KEY]
    host_file = tmp_path / "stored-profile.yaml"
    host_file.write_text(_STORED_YAML.replace("stored-update", "host-update"))
    resolved = []

    def load_by_name(name, variables, *, validate=True):
        resolved.append(name)
        return engine.load_profile_from_content(
            host_file.read_text(), variables, path=host_file, validate=validate
        )

    monkeypatch.setattr(engine, "load_profile", load_by_name)

    engine.update("candidate", {"MARKER": "x"}, skip_readiness=True)

    assert resolved == ["stored-profile"]
    assert ran == ['echo "host-update x"']
    assert not pull.called


def _proxy_profile() -> Profile:
    return Profile(
        path=Path("/tmp/profile.yaml"),
        name="unit-test",
        description="fixture",
        base=Base(image="ubuntu:24.04"),
        pypi_overrides=PypiOverrides(
            packages=[PypiOverridePackage(name="example-pkg", wheel_path="/tmp/x.whl")]
        ),
    )


def test_mitmdump_verifies_upstream_certificates(monkeypatch):
    commands = []
    monkeypatch.setattr(engine, "_exec_checked", lambda name, cmd: commands.append(cmd))
    monkeypatch.setattr(incus, "file_push", lambda *a, **k: None)
    monkeypatch.setattr(incus, "exec_command", lambda *a, **k: (0, "", ""))
    monkeypatch.setattr(engine.time, "sleep", lambda s: None)

    engine._setup_proxy("candidate", _proxy_profile(), {})

    start = next(c for c in commands if c.startswith("nohup mitmdump"))
    assert "ssl_insecure" not in start
    assert "--allow-hosts 'files\\.pythonhosted\\.org|pypi\\.org'" in start
