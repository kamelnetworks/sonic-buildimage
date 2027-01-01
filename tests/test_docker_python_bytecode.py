import importlib.util
import os
from pathlib import Path
import subprocess
import sys

import jinja2
import pytest


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "files/build_templates/build_docker_cache.j2"


def render(name):
    return jinja2.Template(TEMPLATE.read_text()).render(
        IMAGENAME="base:test", DOCKER_IMAGE_NAME=name,
    )


@pytest.mark.parametrize("name", [
    "docker-orchagent", "docker-syncd-brcm-legacy-th", "docker-teamd",
    "docker-database", "docker-fpm-frr", "docker-orchagent-dbg",
])
def test_precompiles_only_in_final_stage(name):
    dockerfile = render(name)
    extraction, final = dockerfile.split("FROM base:test AS final")
    assert "compileall" not in extraction
    assert "--invalidation-mode checked-hash" in final


def test_unrelated_image_keeps_original_finalization():
    assert "compileall" not in render("docker-platform-monitor")


def run_final_compile(module_dir):
    # Exercise the actual final-stage RUN command. Replace only the runtime
    # sys.path discovery so no host Python installation is modified.
    _, command = render("docker-orchagent").split("RUN set -e;", maxsplit=1)
    probe = """
python3() {
    if [ "$2" = "-c" ]; then
        printf '%s\\n' "$MODULE_DIR"
    else
        "$TEST_PYTHON" "$@"
    fi
}
"""
    return subprocess.run(
        ["sh", "-c", probe + "set -e;" + command],
        env={**os.environ, "MODULE_DIR": str(module_dir), "TEST_PYTHON": sys.executable},
        check=True,
        capture_output=True,
        text=True,
    )


def import_value(module_dir, prohibit_compile=False):
    code = ""
    if prohibit_compile:
        code = """
import importlib.machinery
def no_compile(*args, **kwargs):
    raise AssertionError("import compiled source")
importlib.machinery.SourceFileLoader.source_to_code = no_compile
"""
    result = subprocess.run(
        [sys.executable, "-EB", "-c", code + "import sample; print(sample.VALUE)"],
        cwd=module_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def test_precompiled_module_is_deterministic_and_rejects_stale_code(tmp_path):
    source = tmp_path / "sample.py"
    source.write_text('VALUE = "old"\n')
    os.utime(source, (1000, 1000))
    run_final_compile(tmp_path)

    cache = Path(importlib.util.cache_from_source(str(source)))
    original = cache.read_bytes()
    assert original[:4] == importlib.util.MAGIC_NUMBER
    assert int.from_bytes(original[4:8], "little") == 3  # hash and check-source bits
    assert cache.stat().st_mtime == cache.parent.stat().st_mtime == 0

    # A rewritten source mtime during an image copy must not invalidate
    # matching cached code or change its content on the next build.
    os.utime(source, (2000, 2000))
    assert import_value(tmp_path, prohibit_compile=True) == "old"
    run_final_compile(tmp_path)
    assert cache.read_bytes() == original

    # Changing the content while keeping both mtime and size must use source.
    source.write_text('VALUE = "new"\n')
    os.utime(source, (2000, 2000))
    assert import_value(tmp_path) == "new"


def test_compile_failure_names_file_and_keeps_good_bytecode(tmp_path):
    (tmp_path / "bad.py").write_text("def invalid(\n")
    good = tmp_path / "good.py"
    good.write_text("VALUE = 1\n")

    result = run_final_compile(tmp_path)

    assert "bad.py" in result.stderr
    assert "SyntaxError" in result.stderr
    assert Path(importlib.util.cache_from_source(str(good))).is_file()


@pytest.mark.parametrize(("stale_container", "final_status"), [(False, 37), (True, 0)],
                         ids=["finalization-failure", "stale-container-retry"])
def test_finalization_cleans_temporary_docker_state(tmp_path, stale_container, final_status):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text("""#!/bin/sh
echo "$*" >> "$DOCKER_CALLS"
case "$1 $2 $3" in
    "container inspect docker-orchagent-test") test -f "$STALE_CONTAINER"; exit $? ;;
    "container inspect "*) exit 1 ;;
    "container rm docker-orchagent-test") rm "$STALE_CONTAINER"; exit $? ;;
esac
case "$1" in
    create)
        test ! -f "$STALE_CONTAINER" || exit 125
        echo fixture-container-id ;;
    build)
        case " $* " in
            *" --target final "*) exit "$FINAL_STATUS" ;;
        esac ;;
esac
""")
    docker.chmod(0o755)
    j2 = bin_dir / "j2"
    j2.write_text("#!/bin/sh\nexit 0\n")
    j2.chmod(0o755)
    hooks = tmp_path / "src/sonic-build-hooks/scripts"
    hooks.mkdir(parents=True)
    (hooks / "utils.sh").touch()
    calls = tmp_path / "docker-calls"
    stale = tmp_path / "stale-container"
    if stale_container:
        stale.touch()

    result = subprocess.run(
        ["bash", ROOT / "scripts/collect_docker_version_files.sh",
         "docker-orchagent", "target", "docker-orchagent:test", ".", "Dockerfile"],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
             "DOCKER_CALLS": str(calls), "STALE_CONTAINER": str(stale),
             "FINAL_STATUS": str(final_status), "SONIC_VERSION_CACHE": ""},
        capture_output=True,
        text=True,
    )

    assert result.returncode == final_status, result.stderr
    commands = calls.read_text().splitlines()
    if stale_container:
        assert commands[:3] == [
            "container inspect docker-orchagent-test",
            "container rm docker-orchagent-test",
            "create --name docker-orchagent-test --entrypoint /bin/bash docker-orchagent:test",
        ]
    assert commands[-2:] == [
        "container rm fixture-container-id",
        "rmi tmp-docker-orchagent:test",
    ]


@pytest.mark.parametrize(("dockerfile_args", "cleanup_file"), [
    (["ctx/Dockerfile"], "ctx/Dockerfile.cleanup"),
    (["ctx/Dockerfile-dbg"], "ctx/Dockerfile-dbg.cleanup"),
    ([], "ctx/Dockerfile.cleanup"),
], ids=["release", "debug", "default"])
def test_finalization_builds_the_generated_cleanup_file(tmp_path, dockerfile_args, cleanup_file):
    (tmp_path / "ctx").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    # Like docker build, fail when the file named by -f does not exist.
    docker.write_text("""#!/bin/sh
case "$1 $2" in
    "container inspect") exit 1 ;;
    "build -f") echo "$3" >> "$BUILD_FILES"; test -f "$3" ;;
esac
""")
    docker.chmod(0o755)
    j2 = bin_dir / "j2"
    j2.write_text("#!/bin/sh\nexit 0\n")
    j2.chmod(0o755)
    hooks = tmp_path / "src/sonic-build-hooks/scripts"
    hooks.mkdir(parents=True)
    (hooks / "utils.sh").touch()
    build_files = tmp_path / "build-files"

    result = subprocess.run(
        ["bash", ROOT / "scripts/collect_docker_version_files.sh",
         "docker-database", "target", "docker-database:test", "ctx", *dockerfile_args],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
             "BUILD_FILES": str(build_files), "SONIC_VERSION_CACHE": ""},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert build_files.read_text().splitlines() == [cleanup_file, cleanup_file]
