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
    subprocess.run(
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
