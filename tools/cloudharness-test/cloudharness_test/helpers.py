"""Where harness-test finds the applications it tests."""

from pathlib import Path

from ch_cli_tools import CHProject


def app_directories(root_paths) -> dict[str, Path]:
    """The source directory of every application the root paths define, by name.

    An application found in several root paths resolves to the directory in the last one (the highest
    priority): the directory the CI/CD pipelines take its API specification and tests from.
    Application instances are not listed: they have no tests of their own.
    """
    project = CHProject.init([Path(path) for path in root_paths])
    return {name: app.path for name, app in project.scanned_apps.items()}
