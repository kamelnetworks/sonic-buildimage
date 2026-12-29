from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
CLEANUP = ROOT / "src/sonic-build-hooks/scripts/remove_host_python_caches"


def test_cleanup_removes_host_caches_but_preserves_docker_layers(tmp_path):
    host_module = tmp_path / "usr/lib/python3/dist-packages/host package"
    host_cache = host_module / "__pycache__"
    similar_path = tmp_path / "var/lib/docker-backup/__pycache__"
    layer_cache = (
        tmp_path / "var/lib/docker/overlay2/example/diff"
        / "usr/lib/python3/dist-packages/layer/__pycache__"
    )
    for cache in (host_cache, similar_path, layer_cache):
        cache.mkdir(parents=True)
        (cache / "sample.pyc").write_bytes(b"fixture bytecode")
    host_source = host_module / "sample.py"
    host_source.write_text("VALUE = 1\n")

    subprocess.run([CLEANUP, tmp_path], check=True)

    assert not host_cache.exists()
    assert not similar_path.exists()
    assert host_source.read_text() == "VALUE = 1\n"
    assert (layer_cache / "sample.pyc").read_bytes() == b"fixture bytecode"
