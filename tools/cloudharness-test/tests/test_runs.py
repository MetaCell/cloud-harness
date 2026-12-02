"""Which applications harness-test runs the API and E2E tests of, and how."""

import os
from types import SimpleNamespace
from unittest import mock

import pytest

from cloudharness_test import api, e2e


def _app(name, subdomain="www", api_enabled=True, e2e_enabled=True, smoketest=True):
    return SimpleNamespace(harness=SimpleNamespace(
        name=name,
        domain=None,
        subdomain=subdomain,
        accounts=None,
        test=SimpleNamespace(
            api=SimpleNamespace(enabled=api_enabled, autotest=True, checks=["all"], run_params=["--show-trace"]),
            e2e=SimpleNamespace(enabled=e2e_enabled, smoketest=smoketest, ignore_console_errors=False,
                                ignore_request_errors=False),
        ),
    ))


def _values(*apps):
    return SimpleNamespace(tls=True, apps={app.harness.name: app for app in apps})


def _completed(returncode=0):
    return SimpleNamespace(returncode=returncode)


@pytest.fixture
def samples(tmp_path):
    app_dir = tmp_path / "applications" / "samples"
    (app_dir / "api").mkdir(parents=True)
    (app_dir / "api" / "openapi.yaml").write_text("servers:\n  - url: /api\n")
    (app_dir / "test" / "api").mkdir(parents=True)
    (app_dir / "test" / "e2e").mkdir(parents=True)
    return app_dir


def test_api_tests_run_from_the_application_directory(tmp_path, samples):
    # samples-second is an instance: it is in the chart, but has no directory of its own
    values = _values(_app("samples"), _app("samples-second"), _app("other"))
    with mock.patch.object(api, "app_directories", return_value={"samples": samples, "other": tmp_path}), \
            mock.patch.object(api.subprocess, "run", return_value=_completed()) as run:
        api.run_api_tests([tmp_path], values, "example.org", ["samples", "samples-second"])

    (schemathesis, st_kwargs), (pytest_command, pytest_kwargs) = [
        (call.args[0], call.kwargs) for call in run.call_args_list
    ]
    spec = os.path.join(samples, "api", "openapi.yaml")
    assert schemathesis == [
        "st", "--pre-run", "cloudharness_test.apitest_init", "run", spec,
        "--base-url", "https://www.example.org/api", "-c", "all", "--show-trace",
    ]
    assert st_kwargs["cwd"] == samples
    assert st_kwargs["env"]["APP_URL"] == "https://www.example.org/api"
    assert st_kwargs["env"]["APP_SCHEMA_FILE"] == spec
    assert pytest_command == ["pytest", "-v", "."]
    assert pytest_kwargs["cwd"] == os.path.join(samples, "test", "api")


def test_a_failed_api_test_fails_the_run(tmp_path, samples):
    with mock.patch.object(api, "app_directories", return_value={"samples": samples}), \
            mock.patch.object(api.subprocess, "run", return_value=_completed(1)), \
            pytest.raises(SystemExit) as exit_info:
        api.run_api_tests([tmp_path], _values(_app("samples")), "example.org")
    assert exit_info.value.code == 1


def test_no_api_tests_without_an_api_specification(tmp_path):
    with mock.patch.object(api, "app_directories", return_value={"samples": tmp_path}), \
            mock.patch.object(api.subprocess, "run") as run:
        api.run_api_tests([tmp_path], _values(_app("samples")), "example.org")
    run.assert_not_called()


def test_e2e_tests_run_against_the_application_tests(tmp_path, samples):
    project = tmp_path / "test-e2e"
    (project / "node_modules").mkdir(parents=True)
    values = _values(_app("samples"), _app("samples-second"), _app("disabled", e2e_enabled=False))
    with mock.patch.object(e2e, "app_directories", return_value={"samples": samples}), \
            mock.patch.object(e2e, "E2E_TESTS_PROJECT_ROOT", str(project)), \
            mock.patch.object(e2e, "which", return_value="/usr/bin/npm"), \
            mock.patch.object(e2e.subprocess, "run", return_value=_completed()) as run:
        e2e.run_e2e_tests([tmp_path], values, "example.org", headless=True)

    (call,) = run.call_args_list
    tests_dir = os.path.join(samples, "test", "e2e")
    assert call.args[0] == ["npm", "run", "test:app"]
    assert call.kwargs["cwd"] == str(project)
    assert call.kwargs["env"]["APP"] == tests_dir
    assert call.kwargs["env"]["APP_URL"] == "https://www.example.org"
    assert "PUPPETEER_DISPLAY" not in call.kwargs["env"]
    # the app's tests resolve the shared jest/puppeteer installation
    assert os.path.realpath(os.path.join(tests_dir, "node_modules")) == str(project / "node_modules")


def test_the_smoke_tests_run_without_tests_of_the_application(tmp_path):
    project = tmp_path / "test-e2e"
    (project / "node_modules").mkdir(parents=True)
    no_tests, quiet = tmp_path / "applications" / "no-tests", tmp_path / "applications" / "quiet"
    values = _values(_app("no-tests", subdomain="hub"), _app("quiet", smoketest=False))
    with mock.patch.object(e2e, "app_directories", return_value={"no-tests": no_tests, "quiet": quiet}), \
            mock.patch.object(e2e, "E2E_TESTS_PROJECT_ROOT", str(project)), \
            mock.patch.object(e2e, "which", return_value="/usr/bin/npm"), \
            mock.patch.object(e2e.subprocess, "run", return_value=_completed()) as run:
        e2e.run_e2e_tests([tmp_path], values, "example.org", headless=True)

    # only the shared project's own tests (the common smoke tests); nothing at all when they are disabled
    (call,) = run.call_args_list
    assert call.kwargs["env"]["APP"] == str(project)
    assert call.kwargs["env"]["APP_URL"] == "https://hub.example.org"
    assert not no_tests.exists(), "nothing is linked into a missing test directory"
