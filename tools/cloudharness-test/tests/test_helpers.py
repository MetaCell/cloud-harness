from pathlib import Path

from cloudharness_test.helpers import app_directories


def _write(path: Path, content: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def test_the_last_root_path_wins(tmp_path):
    base, project = tmp_path / "base", tmp_path / "project"
    _write(base / "applications" / "shared" / "api" / "openapi.yaml", "servers: []\n")
    _write(project / "applications" / "shared" / "deploy" / "values.yaml", "harness: {}\n")
    _write(base / "applications" / "baseonly" / "Dockerfile", "FROM scratch\n")

    dirs = app_directories([base, project])

    # the CI/CD pipelines take an app's tests from its highest priority directory, as harness-test does
    assert dirs == {
        "shared": project / "applications" / "shared",
        "baseonly": base / "applications" / "baseonly",
    }


def test_instances_are_not_applications(tmp_path):
    _write(tmp_path / "applications" / "myapp" / "Dockerfile", "FROM scratch\n")
    _write(tmp_path / "applications" / "myapp" / "deploy" / "instances" / "second" / "values.yaml", "harness: {}\n")

    assert app_directories([str(tmp_path)]) == {"myapp": tmp_path / "applications" / "myapp"}
