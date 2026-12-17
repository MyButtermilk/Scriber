from unittest.mock import Mock

import pytest

from scripts import run_python_tests as launcher


@pytest.fixture
def invoke(monkeypatch):
    for key in (*launcher.SERIAL_PROBES, "PYTEST_XDIST_WORKER", "PYTEST_ADDOPTS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(launcher, "find_spec", lambda name: name == "xdist" or None)
    run = Mock(return_value=pytest.ExitCode.TESTS_FAILED)
    monkeypatch.setattr(launcher.pytest, "main", run)
    return run


def test_full_suite_keeps_worker_count_reporting_and_exit_code(invoke):
    assert launcher.main(["-q", "--junitxml=report.xml"]) == pytest.ExitCode.TESTS_FAILED
    invoke.assert_called_once_with(["-q", "--junitxml=report.xml", "-n", "4", "--dist", "loadfile"])


def test_worker_cannot_launch_nested_suite(invoke, monkeypatch):
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    with pytest.raises(SystemExit):
        launcher.main([])
    invoke.assert_not_called()


@pytest.mark.parametrize("flag", launcher.SERIAL_PROBES)
def test_hardware_probes_use_one_process(invoke, monkeypatch, flag):
    monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-n 4")
    launcher.main([])
    invoke.assert_called_once_with(["-ra", "-n", "0"])


def test_focus_and_environments_without_xdist_keep_plain_pytest(invoke, monkeypatch):
    launcher.main(["tests/test_config.py"])
    invoke.assert_called_once_with(["-ra", "tests/test_config.py"])
    monkeypatch.setattr(launcher, "find_spec", lambda name: None)
    launcher.main([])
    invoke.assert_called_with(["-ra"])
