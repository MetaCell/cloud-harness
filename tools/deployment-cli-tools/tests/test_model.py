"""Ports of the legacy ch_cli_tools structural tests onto the ch_cli_tools model.

Only tests about project/app structure (discovery, naming, Dockerfile parsing) are
ported here - not generator output. See test_skaffold_internals.py (this folder) for the
skaffold generator tests, and tests/test_utils.py/tests/test_helm.py for the
originals.
"""

import json
import logging
import subprocess

import pytest
from conftest import (
    CLOUDHARNESS_ROOT,
    RESOURCES,
    STUB_LOCAL_IP,
    WRONG_DEPENDENCIES,
    chain,
    minimal_project,
)
from test_util import write_tree, write_tree_from_yaml

from ch_cli_tools import CHDeployConfig, CHProject
from ch_cli_tools.api import (
    create_helm_chart,
    create_vscode_debug_configuration,
    deploy,
    hosts_info,
)
from ch_cli_tools.model import (
    CHDockerfile,
    DependencyUnknownError,
    ValuesValidationError,
)
from ch_cli_tools.skaffold import CHSkaffold
from ch_cli_tools.utils import content_hash, own_dockerfile_path, yaml


@pytest.fixture(scope="module")
def resources_project():
    return CHProject(RESOURCES, config=CHDeployConfig())


def test_base_images_missing_dockerfile(resources_project):
    # accounts has no Dockerfile at all in this fixture tree.
    assert resources_project["accounts"].dockerfile.base_images == {}


def test_base_images_no_arg_based_from(resources_project):
    # dependantapp/Dockerfile: `ARG MYAPP` has no `=value`, so it's never recorded,
    # and `FROM $MYAPP` can't resolve it.
    assert resources_project["dependantapp"].dockerfile.base_images == {}


def test_base_images_with_arg_based_from(resources_project):
    # newapp1/Dockerfile: two ARG-defaulted bases actually used in a FROM
    # (${mybase} and $mybase2 forms), one ARG left unused by any FROM.
    base_images = resources_project["newapp1"].dockerfile.base_images
    assert base_images == {"mybase": "foo:bar", "mybase2": "spam:egg"}
    assert "mybase3" not in base_images


def test_base_images_arg_value_with_multiple_equals_signs(tmp_path):
    write_tree(tmp_path, {"Dockerfile": "ARG BASE=foo=bar\nFROM $BASE\n"})
    assert CHDockerfile(tmp_path / "Dockerfile", None).base_images == {
        "BASE": "foo=bar"
    }


def test_base_images_bare_arg_with_no_name_is_ignored(tmp_path):
    write_tree(tmp_path, {"Dockerfile": "ARG\nFROM scratch\n"})
    assert CHDockerfile(tmp_path / "Dockerfile", None).base_images == {}


def test_app_and_task_dockerfiles_are_found(resources_project):
    app = resources_project["myapp"]

    assert app.dockerfile.exists()
    assert app.dockerfile.path.name == "Dockerfile"

    task = app.tasks["myapp-mytask"]
    assert task.dockerfile.exists()
    assert task.dockerfile.path == app.path / "tasks" / "mytask" / "Dockerfile"


def test_app_and_task_image_names(tmp_path):
    project = minimal_project(tmp_path)
    app = project["myapp"]

    assert app.image_name == "testproj/myapp"
    assert app.tasks["myapp-mytask"].image_name == "testproj/myapp-mytask"


def test_qualify_prefixes_registry(tmp_path):
    project = minimal_project(tmp_path, registry="reg")
    app = project["myapp"]
    skaffold = CHSkaffold(tmp_path / "skaffold.yaml", project)

    assert skaffold.qualify(app.image_name) == "reg/testproj/myapp"


def test_no_include_means_every_scanned_app_is_entrypoint():
    project = chain(CLOUDHARNESS_ROOT, RESOURCES, config=CHDeployConfig())

    # ... plus the instances every scanned app declares (myapp's, unconditionally).
    assert set(project.entrypoint_apps().keys()) == set(
        project.scanned_apps.keys()
    ) | set(project.all_instances().keys())
    assert "jupyterhub" in project.entrypoint_apps()


def test_include_exclude_and_transitive_dependencies():
    project = chain(
        CLOUDHARNESS_ROOT,
        RESOURCES,
        config=CHDeployConfig(includes=["samples", "myapp"], excludes=["events"]),
    )

    entrypoints = set(project.entrypoint_apps().keys())
    # myapp-inst1 is declared unconditionally and included along with myapp; samples'
    # own instance is declared only for env=test, so it does not show up here.
    assert entrypoints == {"samples", "myapp", "myapp-inst1"}

    involved = {a if isinstance(a, str) else a.name for a in project.involved_apps}

    # Not included, not a dependency of anything included.
    assert "jupyterhub" not in involved

    # First-level dependencies: samples --soft--> accounts, myapp --soft--> legacy.
    assert "accounts" in involved
    assert "legacy" in involved

    # Second-level: samples --soft--> workflows --hard--> argo. This only resolves
    # because cross-root app merging is in place - workflows only has a real
    # dependencies.hard in cloud-harness's copy, not the fixture's, so this
    # assertion exercises that merge, not just soft/hard closure on its own.
    assert "argo" in involved

    # Explicit exclude removes it even though samples soft-depends on it.
    assert "events" not in involved


def test_involved_apps_are_sorted_by_name():
    # Every generated file follows this order: a set's would change from run to run
    project = chain(
        CLOUDHARNESS_ROOT,
        RESOURCES,
        config=CHDeployConfig(includes=["samples", "myapp"], excludes=["events"]),
    )

    names = [a if isinstance(a, str) else a.name for a in project.involved_apps]
    assert names == sorted(names)


def test_same_named_app_in_both_roots_is_layered_not_replaced():
    project = chain(CLOUDHARNESS_ROOT, RESOURCES, config=CHDeployConfig())
    workflows = project["workflows"]

    # The project's own copy is still the identity/override path...
    assert workflows.path == RESOURCES / "applications" / "workflows"
    # ...but cloud-harness's copy is known too, as the default to merge with.
    assert workflows.base.path == CLOUDHARNESS_ROOT / "applications" / "workflows"

    # Both sides' tasks are present: the fixture's own plus cloud-harness's three.
    assert set(workflows.tasks.keys()) == {
        "workflows-new-task",
        "workflows-notify-queue",
        "workflows-extract-download",
        "workflows-send-result-event",
    }

    # cloud-harness's real `dependencies.hard: [argo]` survives the override, since
    # the fixture's values.yaml (which doesn't exist) has nothing to say about it.
    assert [d.name for d in workflows.hard_dependencies] == ["argo"]


def test_same_app_values_precedence_across_roots_and_env():
    project = chain(
        CLOUDHARNESS_ROOT,
        RESOURCES,
        config=CHDeployConfig(includes=["events"], env="prod"),
    )
    limits = project["events"].all_values()["kafka"]["resources"]["limits"]

    # RESOURCES's own values.yaml sets `memory: overridden`; its values-prod.yaml
    # doesn't touch memory at all - so this can only be "overridden" if the
    # project's base values.yaml is consulted even when an env-specific file
    # exists, not just the (cloud-harness real) values-prod.yaml alone.
    assert limits["memory"] == "overridden"

    # RESOURCES's own values-prod.yaml sets `cpu: overridden-prod`, which must win
    # over both cloud-harness's values-prod.yaml (cpu: 500m) and RESOURCES's own
    # base values.yaml (cpu: 600m) - the project's env layer is the most specific
    # source there is.
    assert limits["cpu"] == "overridden-prod"


# Not a port - covers the third facet of the same fix: when the project's own copy
# of an app has no Dockerfile of its own, its cloud-harness default is used instead
# of the app silently ending up with no Dockerfile at all.
def test_app_dockerfile_falls_back_to_cloudharness_default(tmp_path):
    ch = write_tree_from_yaml(
        tmp_path / "ch",
        """
        applications:
          myapp:
            Dockerfile: |
              FROM scratch
    """,
    )
    proj = write_tree_from_yaml(
        tmp_path / "proj",
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          myapp:
            deploy:
              values.yaml: |
                a: 1
    """,
    )

    project = chain(ch, proj, config=CHDeployConfig())
    app = project["myapp"]

    assert app.dockerfile.exists()
    assert app.dockerfile.path == ch / "applications" / "myapp" / "Dockerfile"


# Not a port - no legacy test actually constructs this layout in isolation
# (tests/test_utils.py::test_find_dockerfile_paths only covers the top-level
# + tasks/ cases); legacy's own directory walk only ever got exercised here
# incidentally, by real apps (workflows, common, notifications, volumemanager)
# happening to use this layout in the real checkout. Multi-component apps
# (an API spec, a frontend, and the actual backend service) put the
# Dockerfile one level down, under a conventional subdirectory name, to keep
# it separate from sibling non-Docker concerns at the app's top level.
def test_app_dockerfile_found_under_a_conventional_subdirectory(tmp_path):
    app_dir = tmp_path / "applications" / "myapp"
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          myapp:
            server:
              Dockerfile: |
                FROM scratch
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig())
    app = project["myapp"]

    assert app.dockerfile.exists()
    assert app.dockerfile.path == app_dir / "server" / "Dockerfile"
    # The build context must be the Dockerfile's own directory, not the app
    # root: COPY instructions in every such Dockerfile (workflows, common,
    # notifications, volumemanager) are written relative to that subdirectory.
    assert app.build_context == app_dir / "server"


def test_app_dockerfile_prefers_top_level_over_a_conventional_subdirectory(tmp_path):
    app_dir = tmp_path / "applications" / "myapp"
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          myapp:
            Dockerfile: |
              FROM scratch
            server:
              Dockerfile: |
                FROM scratch
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig())
    app = project["myapp"]

    assert app.dockerfile.path == app_dir / "Dockerfile"


def test_app_dockerfile_picks_shortest_path_among_equal_depth_candidates(tmp_path):
    # No real app nests more than one of these at once, and nothing writes an
    # explicit priority between them - this only pins down the deterministic
    # tiebreak (alphabetical), not a meaningful real-world precedence.
    app_dir = tmp_path / "applications" / "myapp"
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          myapp:
            backend:
              Dockerfile: |
                FROM scratch
            src:
              Dockerfile: |
                FROM scratch
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig())
    app = project["myapp"]

    assert app.dockerfile.path == app_dir / "backend" / "Dockerfile"


def test_app_dockerfile_ignores_tasks_subtree(tmp_path):
    # tasks/ is a structural concept of its own (CHAppTask) - a task's
    # Dockerfile must never be picked up as the owning app's own.
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          myapp:
            tasks:
              mytask:
                Dockerfile: |
                  FROM scratch
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig())
    app = project["myapp"]

    assert not app.dockerfile.exists()


# Ports test_helm.py::test_collect_helm_values_harness_image_name_override.
def test_harness_image_name_overrides_dockerfile_derived_name():
    project = chain(
        CLOUDHARNESS_ROOT,
        RESOURCES,
        config=CHDeployConfig(includes=["myapp"], env="imagename"),
    )
    app = project["myapp"]

    assert app.image_name == "testprojectname/custom-myapp"
    assert app.tasks["myapp-mytask"].image_name == "testprojectname/custom-myapp-mytask"


def test_unresolved_hard_dependency_raises():
    project = CHProject(
        WRONG_DEPENDENCIES, config=CHDeployConfig(includes=["wrong-hard"])
    )
    with pytest.raises(DependencyUnknownError):
        project.all_values()


def test_unresolved_soft_dependency_does_not_raise():
    # A soft dependency is optional by design: unresolved is never fatal, matching
    # the old validate_dependencies (warns, doesn't raise).
    project = CHProject(
        WRONG_DEPENDENCIES, config=CHDeployConfig(includes=["wrong-soft"])
    )
    project.all_values()  # does not raise


def test_unresolved_build_dependency_stays_a_plain_string():
    # build_dependencies() itself stays permissive (like soft/hard_dependencies):
    # the TUI's lint/dependency-graph views consume it directly and want to report
    # a broken reference rather than crash on it.
    project = CHProject(
        WRONG_DEPENDENCIES, config=CHDeployConfig(includes=["wrong-build"])
    )
    assert project["wrong-build"].build_dependencies() == ["idonotexist"]


def test_unresolved_build_dependency_raises_at_skaffold_generation():
    # CHProject.all_dependencies() (soft/hard only) never walks build_dependencies -
    # that's a separate resolution against a different namespace (apps, base
    # images, tasks), matching the old get_included_applications/get_included_builds
    # split. But skaffold generation still validates and raises for an unresolved
    # *explicit* build dependency, matching the old validate_dependencies' check -
    # unlike an unresolved *guessed* (Dockerfile-derived) one, which stays permissive.
    project = CHProject(
        WRONG_DEPENDENCIES, config=CHDeployConfig(includes=["wrong-build"])
    )
    with pytest.raises(DependencyUnknownError):
        project.skaffold.generate(write_on_disk=False)


# Three-level chains (base < mid < top, mirroring cloud-harness < mnp < ifn) -
# the case the old cloudharness_path-only model couldn't represent at all.


def _write_app(root, name, *, values=None, dockerfile="FROM scratch\n", tasks=()):
    app_spec = {}
    if dockerfile is not None:
        app_spec["Dockerfile"] = dockerfile
    if values is not None:
        app_spec["deploy"] = {"values.yaml": values}
    if tasks:
        app_spec["tasks"] = {
            task_name: {"Dockerfile": task_dockerfile}
            for task_name, task_dockerfile in tasks
        }
    write_tree(root, {"applications": {name: app_spec}})
    return root / "applications" / name


def three_layer_project(tmp_path, **config_kwargs):
    base, mid, top = tmp_path / "base", tmp_path / "mid", tmp_path / "top"
    for root, name in ((base, "baseproj"), (mid, "midproj"), (top, "topproj")):
        write_tree(
            root,
            {"deployment-configuration": {"values-template.yaml": f"name: {name}\n"}},
        )

    write_tree(
        base,
        {
            "deployment-configuration": {
                "value-template.yaml": "harness:\n  from_base: true\n"
            }
        },
    )
    write_tree(
        top,
        {
            "deployment-configuration": {
                "value-template.yaml": "harness:\n  from_top: true\n"
            }
        },
    )

    # onlybase: exists only at the bottom - a pure pass-through app from top's
    # perspective.
    _write_app(base, "onlybase", values="harness:\n  layer: base\n")
    # onlymid: exists only at the middle layer.
    _write_app(mid, "onlymid", values="harness:\n  layer: mid\n")
    # overridden: declared at all three layers, Dockerfile only at the base -
    # covers dockerfile fallback and all_values()/app_defaults precedence
    # through the full chain at once. Its task is also only declared at the
    # base, to check _scan_tasks() recursion through two overriding layers.
    _write_app(
        base,
        "overridden",
        values="harness:\n  layer: base\n",
        tasks=[("onlytask", "FROM scratch\n")],
    )
    _write_app(mid, "overridden", values="harness:\n  layer: mid\n", dockerfile=None)
    _write_app(top, "overridden", values="harness:\n  layer: top\n", dockerfile=None)

    for root, images in (
        (base, ["onlybase-img", "shared-img"]),
        (mid, ["onlymid-img"]),
        (top, ["shared-img"]),
    ):
        write_tree(
            root,
            {
                "infrastructure": {
                    "base-images": {
                        image_name: {"Dockerfile": "FROM scratch\n"}
                        for image_name in images
                    }
                }
            },
        )

    return chain(base, mid, top, config=CHDeployConfig(**config_kwargs))


def test_three_level_app_only_in_base_resolves_from_top(tmp_path):
    project = three_layer_project(tmp_path)
    app = project["onlybase"]

    # Pass-through: the layer that actually scanned it is the base, but the
    # project it's being built for is the top - these must differ.
    assert app.containing_project is project.base.base
    assert app.project is project

    assert app.all_values()["harness"]["layer"] == "base"
    # app_defaults recurse the *whole* chain regardless of which layer a
    # pass-through app was scanned at: both the base's and the top's own
    # value-template.yaml contribute. Using .containing_project here instead
    # of .project would only ever walk downward from the base, never
    # reaching the top's value-template.yaml at all - the actual regression
    # the .project/.containing_project split fixes.
    assert app.all_values()["harness"]["from_top"] is True
    assert app.all_values()["harness"]["from_base"] is True
    assert app.image_name == "topproj/onlybase"


def test_three_level_app_only_in_mid_resolves_from_top(tmp_path):
    project = three_layer_project(tmp_path)
    app = project["onlymid"]

    assert app.containing_project is project.base
    assert app.project is project
    assert app.all_values()["harness"]["layer"] == "mid"
    assert app.image_name == "topproj/onlymid"


def test_three_level_app_overridden_at_every_layer_merges_through_full_chain(
    tmp_path,
):
    project = three_layer_project(tmp_path)
    app = project["overridden"]

    # Top's own values win on the shared "layer" key...
    assert app.all_values()["harness"]["layer"] == "top"
    # ...but the Dockerfile only exists at the base, and must still resolve
    # two hops up through mid's and top's own Dockerfile-less overrides.
    assert app.dockerfile.exists()
    assert app.dockerfile.path == project.base.base["overridden"].path / "Dockerfile"
    assert app.image_name == "topproj/overridden"


def test_three_level_base_images_compose_across_all_levels(tmp_path):
    project = three_layer_project(tmp_path)

    assert set(project.base_images) == {"onlybase-img", "onlymid-img", "shared-img"}
    # shared-img exists at both the base and the top - top's own wins, and is
    # a distinct instance/path from the base's.
    top_shared = project.base_images["shared-img"]
    base_shared = project.base.base.base_images["shared-img"]
    assert top_shared.path != base_shared.path
    assert top_shared.path.is_relative_to(tmp_path / "top")


def test_three_level_bottom_only_task_survives_two_overriding_layers(tmp_path):
    project = three_layer_project(tmp_path)
    app = project["overridden"]

    # Sanity-check the fixture: the task really is only declared at the base.
    assert "overridden-onlytask" in project.base.base["overridden"].tasks
    # "overridden" has no tasks of its own at mid or top - only at the base,
    # two layers down from where app.tasks is actually being read.
    task = app.tasks["overridden-onlytask"]
    assert task.dockerfile.exists()
    assert task.path == project.base.base["overridden"].path / "tasks" / "onlytask"


def test_three_level_dependency_resolves_to_top_level_instance(tmp_path):
    # onlybase is a pass-through app (base-only); a dependency on "overridden"
    # (overridden at every layer) must resolve to the *top*-level instance -
    # not the stale base-only one - matching how soft/hard_dependencies now
    # resolve via .project (the top), not .containing_project.
    base = tmp_path / "base"
    _write_app(
        base,
        "depender",
        values="harness:\n  dependencies:\n    hard: [overridden]\n",
    )
    project = three_layer_project(tmp_path)
    depender = project["depender"]

    assert depender.containing_project is project.base.base
    [dep] = depender.hard_dependencies
    assert dep is project["overridden"]
    assert dep is not project.base.base["overridden"]


def test_app_test_fragment_reads_own_values(resources_project):
    # myapp's own values.yaml declares unit test commands directly.
    unit = resources_project["myapp"].test.unit
    assert unit.enabled is True
    assert unit.commands == ["tox", 'echo "hello"']


def test_app_test_fragment_falls_back_to_defaults(resources_project):
    # accounts declares no test config of its own - everything comes from
    # deployment-configuration/value-template.yaml's app defaults.
    test = resources_project["accounts"].test
    assert test.unit.enabled is True
    assert test.unit.commands == []
    assert test.api.enabled is False
    assert test.api.checks == ["all"]
    assert test.e2e.enabled is False
    assert test.e2e.smoketest is True


def test_app_test_fragment_commands_empty_when_unit_tests_disabled(tmp_path):
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          myapp:
            Dockerfile: |
              FROM scratch
            deploy:
              values.yaml: |
                harness:
                  test:
                    unit:
                      enabled: false
                      commands: ['pytest tests/']
    """,
    )
    project = chain(tmp_path, tmp_path, config=CHDeployConfig())
    assert project["myapp"].test.unit.commands == []


def test_app_openapi_reads_server_urls_from_real_spec():
    # samples' real api/openapi.yaml declares servers: [{url: /api}].
    project = CHProject(CLOUDHARNESS_ROOT, config=CHDeployConfig())
    assert project["samples"].openapi.server_urls == ["/api"]


def test_app_openapi_empty_when_no_spec_file(resources_project):
    # myapp has no api/openapi.yaml at all in this fixture tree.
    openapi = resources_project["myapp"].openapi
    assert openapi.exists() is False
    assert openapi.server_urls == []


def test_app_secrets_reads_real_declaration():
    # samples' real values.yaml declares harness.secrets.asecret = "value".
    project = CHProject(CLOUDHARNESS_ROOT, config=CHDeployConfig())
    assert project["samples"].secrets == {"asecret": "value"}


def test_app_secrets_empty_when_not_declared(resources_project):
    assert resources_project["myapp"].secrets == {}


def test_app_database_reads_own_values(resources_project):
    # myapp's own values.yaml declares harness.database.connect_string: "".
    assert resources_project["myapp"].database.get("connect_string") == ""


def test_app_database_connect_string_unset_when_not_declared():
    # events gets the app-defaults' own database block (connect_string:
    # None), not an empty-string sentinel - it never opted into one.
    project = CHProject(CLOUDHARNESS_ROOT, config=CHDeployConfig())
    assert project["events"].database.get("connect_string") is None


def test_hosts_info_prints_port_forward_and_hosts_lines(
    tmp_path, monkeypatch, capsys, caplog
):
    monkeypatch.setattr("ch_cli_tools.api.get_cluster_ip", lambda local: "10.0.0.5")
    values = create_helm_chart(
        [CLOUDHARNESS_ROOT, RESOURCES],
        output_path=tmp_path,
        include=["myapp"],
        exclude=["legacy"],
        domain="my.local",
        namespace="test",
        local=False,
        tag=1,
        registry="reg",
    )

    with caplog.at_level(logging.INFO):
        hosts_info(values)

    out = capsys.readouterr().out
    # myapp's own values.yaml sets harness.subdomain: mysubdomain; service
    # name/port (myapp/80) come from the default app-values template cascade.
    # myapp-inst1 (myapp's instance) is deployed too, so both host lines are
    # set-built (order not guaranteed) - check token membership, not position.
    assert "kubectl port-forward -n test service/myapp 80:80" in out
    service_hosts_line = next(
        line for line in out.splitlines() if line.startswith("127.0.0.1\t")
    )
    assert "myapp.test" in service_hosts_line.split("\t")[1].split()

    domain_hosts_line = next(
        line for line in caplog.text.splitlines() if line.startswith("10.0.0.5\t")
    )
    assert set(domain_hosts_line.split("\t")[1].split()) == {
        "my.local",
        "myinstance.my.local",
        "mysubdomain.my.local",
    }


def test_hosts_info_falls_back_to_localhost_when_cluster_ip_unavailable(
    tmp_path, monkeypatch, caplog
):
    def _raise(local):
        raise RuntimeError("no cluster reachable")

    monkeypatch.setattr("ch_cli_tools.api.get_cluster_ip", _raise)
    values = create_helm_chart(
        [CLOUDHARNESS_ROOT, RESOURCES],
        output_path=tmp_path,
        include=["myapp"],
        exclude=["legacy"],
        domain="my.local",
        namespace="test",
        local=False,
        tag=1,
        registry="reg",
    )

    with caplog.at_level(logging.INFO):
        hosts_info(values)

    assert "Cannot get cluster ip" in caplog.text
    # myapp-inst1 (myapp's instance) gets its own host too - set-built, so order
    # isn't guaranteed.
    hosts_line = next(
        line for line in caplog.text.splitlines() if line.startswith("127.0.0.1\t")
    )
    assert set(hosts_line.split("\t")[1].split()) == {
        "my.local",
        "myinstance.my.local",
        "mysubdomain.my.local",
    }


def _vscode_debug_project(tmp_path):
    return write_tree(
        tmp_path,
        {
            "deployment-configuration": {
                "values-template.yaml": "name: vscodetest\nmainapp: debugapp\n",
                "vscode-debug-template.json": json.dumps(
                    {
                        "name": "CloudHarness: Run/Debug",
                        "type": "cloudcode.kubernetes",
                        "debug": [],
                    }
                ),
            },
            "applications": {
                "debugapp": {
                    "server": {
                        "Dockerfile": "FROM scratch\n",
                        "setup.py": "",
                    },
                    "deploy": {"values.yaml": "harness:\n  sourceRoot: /custom/src\n"},
                },
            },
        },
    )


def test_create_vscode_debug_configuration_adds_debug_entry_for_deployed_app(
    tmp_path, monkeypatch
):
    root = _vscode_debug_project(tmp_path)
    monkeypatch.chdir(root)
    values = create_helm_chart(
        [root],
        output_path=tmp_path / "out",
        domain="my.local",
        namespace="test",
        local=False,
        tag=1,
        registry="reg",
    )

    launch = create_vscode_debug_configuration([root], values)

    assert launch["version"] == "0.2.0"
    [conf] = launch["configurations"]
    assert conf["name"] == "CloudHarness: Run/Debug"
    assert conf["debug"] == [
        {
            "image": "reg/vscodetest/debugapp:1",
            "sourceFileMap": {
                "justMyCode": False,
                "${workspaceFolder}/applications/debugapp/server": "/custom/src",
            },
        }
    ]
    assert json.loads((root / ".vscode" / "launch.json").read_text()) == launch


def test_create_vscode_debug_configuration_includes_an_app_instance(tmp_path, monkeypatch):
    """A deployed app instance (e.g. "debugapp-instance1") is in values.apps but not in
    scanned_apps/CHProject[name] - it must still get a debug entry, pointing at its
    parent app's own source directory (deploy/instances/<name> holds no backend code)."""
    root = _vscode_debug_project(tmp_path)
    write_tree(
        root,
        {"applications": {"debugapp": {"deploy": {"instances": {"instance1": {
            "values.yaml": "harness:\n  subdomain: instance1\n",
        }}}}}},
    )
    monkeypatch.chdir(root)
    values = create_helm_chart(
        [root],
        output_path=tmp_path / "out",
        domain="my.local",
        namespace="test",
        local=False,
        tag=1,
        registry="reg",
    )

    launch = create_vscode_debug_configuration([root], values)

    [conf] = launch["configurations"]
    assert conf["debug"] == [
        {
            "image": "reg/vscodetest/debugapp:1",
            "sourceFileMap": {
                "justMyCode": False,
                "${workspaceFolder}/applications/debugapp/server": "/custom/src",
            },
        }
    ] * 2, "the instance runs the parent's own image/source - generation must not crash"


def test_create_vscode_debug_configuration_preserves_other_configurations_and_replaces_its_own(
    tmp_path, monkeypatch
):
    root = _vscode_debug_project(tmp_path)
    monkeypatch.chdir(root)
    write_tree(
        root,
        {
            ".vscode": {
                "launch.json": json.dumps(
                    {
                        "version": "0.2.0",
                        "configurations": [
                            {"name": "Some other debugger", "type": "python"},
                            {"name": "CloudHarness: Run/Debug", "stale": True},
                        ],
                    }
                ),
            },
        },
    )
    values = create_helm_chart(
        [root],
        output_path=tmp_path / "out",
        domain="my.local",
        namespace="test",
        local=False,
        tag=1,
        registry="reg",
    )

    launch = create_vscode_debug_configuration([root], values)

    names = [conf["name"] for conf in launch["configurations"]]
    assert names == ["Some other debugger", "CloudHarness: Run/Debug"]
    [cloudharness_conf] = [
        conf
        for conf in launch["configurations"]
        if conf["name"] == "CloudHarness: Run/Debug"
    ]
    assert "stale" not in cloudharness_conf


def test_app_harness_config_defaults_to_empty_dict_when_no_harness_key(tmp_path):
    project = minimal_project(tmp_path)
    assert project["myapp"].harness_config == {}


def test_hard_dependency_excluded_from_deployment_raises(tmp_path):
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          dependee: {}
          depender:
            deploy:
              values.yaml: |
                harness:
                  dependencies:
                    hard:
                      - dependee
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig(excludes=["dependee"]))

    with pytest.raises(DependencyUnknownError):
        project["depender"].hard_dependencies


def test_auto_deploy_app_without_dockerfile_or_image_raises(tmp_path):
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          noimage:
            deploy:
              values.yaml: |
                harness:
                  deployment:
                    auto: true
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig())

    with pytest.raises(ValuesValidationError):
        project["noimage"].is_buildable


def test_registry_merges_project_fields_and_clears_secret_when_local(tmp_path):
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
            mainapp: myapp
            registry:
              pullPolicy: Always
              secret:
                name: existing-secret
        applications:
          myapp:
            Dockerfile: |
              FROM scratch
    """,
    )

    project = CHProject(
        tmp_path, config=CHDeployConfig(local=True, registry="myregistry")
    )
    values = project.build_final_helm_values(write_on_disk=False)

    assert values.registry.name == "myregistry"
    assert values.registry.secret is None
    assert values.registry.additional_properties.get("pullPolicy") == "Always"


def _local_ip_project(tmp_path, **config_kwargs):
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
            mainapp: myapp
        applications:
          myapp:
            Dockerfile: |
              FROM scratch
    """,
    )
    return CHProject(tmp_path, config=CHDeployConfig(**config_kwargs))


def test_local_deployment_sets_local_ip(tmp_path):
    values = _local_ip_project(tmp_path, local=True).build_final_helm_values(write_on_disk=False)

    assert values.local is True
    assert values.to_dict()["localIp"] == STUB_LOCAL_IP


def test_local_ip_is_the_address_reachable_from_the_pods(tmp_path, monkeypatch):
    calls = []

    def recording(**kwargs):
        calls.append(kwargs)
        return STUB_LOCAL_IP

    monkeypatch.setattr("ch_cli_tools.model.get_cluster_ip", recording)
    _local_ip_project(tmp_path, local=True).build_final_helm_values(write_on_disk=False)

    assert calls == [{"local": True, "in_cluster": True}]


def test_local_ip_is_written_to_values_yaml(tmp_path):
    out = tmp_path / "deployment"
    _local_ip_project(tmp_path, local=True, output_path=str(out)).build_final_helm_values()

    written = yaml.load((out / "helm" / "values.yaml").read_text())
    assert written["localIp"] == STUB_LOCAL_IP


def test_non_local_deployment_has_no_local_ip(tmp_path):
    values = _local_ip_project(tmp_path, local=False).build_final_helm_values(write_on_disk=False)

    assert "localIp" not in values.to_dict()


def test_local_ip_lookup_failure_does_not_abort_generation(tmp_path, monkeypatch):
    def unreachable(local=False, in_cluster=False):
        raise OSError("Network is unreachable")

    monkeypatch.setattr("ch_cli_tools.model.get_cluster_ip", unreachable)
    values = _local_ip_project(tmp_path, local=True).build_final_helm_values(write_on_disk=False)

    assert values.local is True
    assert "localIp" not in values.to_dict()


def test_registry_absent_when_nothing_registry_related_is_configured(tmp_path):
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
            mainapp: myapp
        applications:
          myapp:
            Dockerfile: |
              FROM scratch
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig())
    values = project.build_final_helm_values(write_on_disk=False)
    assert values.registry is None


def test_registry_name_falls_back_to_config_when_project_declares_it_null(tmp_path):
    # A project's own values-template.yaml may document the registry section
    # with a null "name" placeholder, meant to be filled in by -r/--registry.
    # dict.setdefault only fills in a *missing* key, so a present-but-null
    # "name" used to survive untouched and fail StrictStr validation downstream
    # (RegistryConfig.name) whenever no -r flag was passed either.
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
            mainapp: myapp
            registry:
              name:
              secret:
                name: existing-secret
        applications:
          myapp:
            Dockerfile: |
              FROM scratch
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig())
    values = project.build_final_helm_values(write_on_disk=False)

    assert values.registry.name == ""


def test_validate_raises_on_malformed_secret_definition(tmp_path):
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          myapp:
            deploy:
              values.yaml: |
                harness:
                  secrets:
                    mySecret:
                      manager: 123
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig())

    with pytest.raises(ValuesValidationError):
        project.validate()


def test_validate_warns_on_nfs_storage_class_and_write_many_collisions(tmp_path):
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          myapp:
            deploy:
              values.yaml: |
                harness:
                  deployment:
                    volume:
                      name: myapp-data
                      usenfs: true
                      writeMany: false
                      storageClass: efs-sc
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig())
    warnings = project.validate()

    assert any("the nfs server storage class prevails" in w for w in warnings)
    assert any("always mounted ReadWriteMany" in w for w in warnings)


def test_validate_warns_on_use_services_dependency_not_deployed(tmp_path):
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        applications:
          myapp:
            deploy:
              values.yaml: |
                harness:
                  use_services:
                    - name: idonotexist
    """,
    )

    project = CHProject(tmp_path, config=CHDeployConfig(includes=["myapp"]))
    warnings = project.validate()

    assert any("idonotexist" in w for w in warnings)


def test_own_dockerfile_path_ignores_cloned_dependency_dockerfile(tmp_path):
    write_tree_from_yaml(
        tmp_path,
        """
        dependencies:
          somerepo:
            Dockerfile: |
              FROM scratch
    """,
    )
    assert own_dockerfile_path(tmp_path) == tmp_path / "Dockerfile"


def test_own_dockerfile_path_ignores_subapps_dockerfile(tmp_path):
    write_tree_from_yaml(
        tmp_path,
        """
        subapps:
          widget:
            Dockerfile: |
              FROM scratch
    """,
    )
    assert own_dockerfile_path(tmp_path) == tmp_path / "Dockerfile"


def _git(*args, cwd):
    subprocess.run(
        ["git", "-c", "user.email=t@t.com", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def test_content_hash_ignores_untracked_changes_in_a_cloned_dependency(tmp_path):
    write_tree(tmp_path, {"Dockerfile": "FROM scratch\n"})
    repo = tmp_path / "dependencies" / "somerepo"
    write_tree(repo, {"file.txt": "a"})
    _git("init", cwd=repo)
    _git("add", "file.txt", cwd=repo)
    _git("commit", "-m", "initial", cwd=repo)

    before = content_hash(tmp_path)
    (repo / "file.txt").write_text("b")  # uncommitted change
    assert content_hash(tmp_path) == before


def test_content_hash_changes_when_dependency_commit_changes(tmp_path):
    write_tree(tmp_path, {"Dockerfile": "FROM scratch\n"})
    repo = tmp_path / "dependencies" / "somerepo"
    write_tree(repo, {"file.txt": "a"})
    _git("init", cwd=repo)
    _git("add", "file.txt", cwd=repo)
    _git("commit", "-m", "initial", cwd=repo)

    before = content_hash(tmp_path)
    (repo / "file.txt").write_text("b")
    _git("commit", "-am", "update", cwd=repo)
    assert content_hash(tmp_path) != before


def test_test_image_gets_a_content_hash_tag_that_follows_its_content(tmp_path):
    """Left untagged, a test image resolves to `latest`, which already exists in
    the registry, so a changed test would never trigger a rebuild."""
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        test:
          test-e2e:
            Dockerfile: |
              FROM scratch
            afile.txt: a
        """,
    )
    project = chain(tmp_path, config=CHDeployConfig(registry="reg"))
    assert "test-e2e" in project.test_images

    before = project.qualify_image(project.test_images["test-e2e"])
    assert ":" in before, "expected a content-hash tag, got an untagged reference"

    (tmp_path / "test" / "test-e2e" / "afile.txt").write_text("b")
    project = chain(tmp_path, config=CHDeployConfig(registry="reg"))
    after = project.qualify_image(project.test_images["test-e2e"])
    assert after != before


def test_test_api_builds_from_project_root_unlike_other_test_images(tmp_path):
    # test-api's Dockerfile COPYs libraries/tools from outside test/test-api
    # (it needs the whole repo as context); test-e2e's doesn't, same as any
    # other test image - test-api is a hardcoded, legacy-matching exception.
    write_tree_from_yaml(
        tmp_path,
        """
        deployment-configuration:
          values-template.yaml: |
            name: testproj
        test:
          test-api:
            Dockerfile: |
              FROM scratch
          test-e2e:
            Dockerfile: |
              FROM scratch
        """,
    )
    project = chain(tmp_path, config=CHDeployConfig())

    assert project.test_images["test-api"].build_context == tmp_path
    assert project.test_images["test-e2e"].build_context == tmp_path / "test" / "test-e2e"


def test_deploy_runs_helm_dependency_update_then_upgrade(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "ch_cli_tools.api.subprocess.run",
        lambda cmd, **kwargs: calls.append((cmd, kwargs)),
    )

    deploy("test", output_path=str(tmp_path))

    helm_path = tmp_path / "helm"
    assert calls[0] == (["helm", "dependency", "update"], {"cwd": helm_path})
    assert calls[1] == (
        [
            "helm",
            "upgrade",
            "test",
            str(helm_path),
            "-n",
            "test",
            "--install",
            "--reset-values",
        ],
        {},
    )
