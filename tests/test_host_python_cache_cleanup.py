import os
from pathlib import Path
import shutil
import subprocess


ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "src/sonic-build-hooks/scripts/post_run_cleanup"
CLEANUP = HOOK.with_name("remove_host_python_caches")


def test_cleanup_removes_host_caches_but_preserves_docker_and_runtime_mounts(tmp_path):
    host_module = tmp_path / "usr/lib/python3/dist-packages/host package"
    host_cache = host_module / "__pycache__"
    similar_path = tmp_path / "var/lib/docker-backup/__pycache__"
    protected_paths = [
        tmp_path / path / "__pycache__" for path in (
            "var/lib/docker/overlay2/example/diff/usr/lib/python3/dist-packages/layer",
            "proc/fixture",
            "sys/fixture",
            "dev/fixture",
        )
    ]
    for cache in [host_cache, similar_path, *protected_paths]:
        cache.mkdir(parents=True)
        (cache / "sample.pyc").write_bytes(b"fixture bytecode")
    host_source = host_module / "sample.py"
    host_source.write_text("VALUE = 1\n")

    subprocess.run([CLEANUP, tmp_path], check=True)

    assert not host_cache.exists()
    assert not similar_path.exists()
    assert host_source.read_text() == "VALUE = 1\n"
    for cache in protected_paths:
        assert (cache / "sample.pyc").read_bytes() == b"fixture bytecode"


def test_hook_continues_after_cache_scan_error(tmp_path):
    root = tmp_path / "root"
    cache = root / "usr/lib/python3/__pycache__"
    cache.mkdir(parents=True)
    (cache / "sample.pyc").touch()

    # Simulate a vanished entry deterministically. Real find reports a failed
    # lookup for this path and still traverses the fixture root.
    scan_bin = tmp_path / "scan-bin"
    scan_bin.mkdir()
    find = scan_bin / "find"
    find.write_text('#!/bin/bash\nexec "$REAL_FIND" "$VANISHED_ENTRY" "$@"\n')
    find.chmod(0o755)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    helper = hooks / CLEANUP.name
    helper.write_text(
        '#!/bin/bash\nPATH="$SCAN_BIN:$PATH" exec "$REAL_CLEANUP" "$FIXTURE_ROOT"\n'
    )
    helper.chmod(0o755)

    # Redirect the buildinfo directory and intercept the hook's destructive
    # commands. The cache helper and its find expression run on real files.
    (hooks / "buildinfo_base.sh").write_text("""
VERSION_DEB_PREFERENCE=/etc/apt/preferences.d/fixture
get_version_cache_option() { :; }
apt-get() { :; }
rm() { printf 'rm %s\\n' "$*"; }
symlink_build_hooks() { printf 'symlink_build_hooks %s\\n' "$*"; }
set_reproducible_mirrors() { printf 'set_reproducible_mirrors %s\\n' "$*"; }
find() { printf 'find %s\\n' "$*" >&3; }
xargs() { cat >/dev/null; }
exec 3>&1
""")
    hook = tmp_path / HOOK.name
    hook.write_text(HOOK.read_text().replace("/usr/local/share/buildinfo/scripts", str(hooks)))

    result = subprocess.run(
        ["bash", hook, "host-image"],
        env={**os.environ, "LC_ALL": "C", "REAL_FIND": shutil.which("find"),
             "VANISHED_ENTRY": str(root / "vanished"), "FIXTURE_ROOT": str(root),
             "SCAN_BIN": str(scan_bin), "REAL_CLEANUP": str(CLEANUP)},
        capture_output=True,
        text=True,
        check=True,
    )

    assert not cache.exists()
    assert "No such file or directory" in result.stderr
    assert "Warning: host Python cache cleanup was incomplete" in result.stderr.splitlines()
    assert "symlink_build_hooks -d" in result.stdout.splitlines()
    assert "set_reproducible_mirrors -d" in result.stdout.splitlines()
    assert "rm -f /etc/apt/preferences.d/fixture" in result.stdout.splitlines()
    assert "rm -f /etc/apt/preferences.d/01-versions-deb" in result.stdout.splitlines()
    assert "find /usr/share/doc -depth" in result.stdout
