import os
from pathlib import Path
import subprocess

import pytest


POSTINST = (Path(__file__).resolve().parents[2] /
            "debian/platform-modules-questone2.postinst")
WHEEL = ("/usr/share/sonic/device/x86_64-cel_questone_2-r0/"
         "sonic_platform-1.0-py3-none-any.whl")
UNIT = "platform-modules-questone2.service"


def run_postinst(cmdline, previous_version="", start_status=0):
    return subprocess.run(
        ["bash", "-c", """
            cat() { printf '%s\\n' "$BOOT_CMDLINE"; }
            depmod() { echo "depmod $*"; }
            pip3() { echo "pip3 $*"; }
            function /usr/local/bin/platform_api_mgnt.sh { echo "platform-api $*"; }
            systemctl() {
                echo "systemctl $*"
                if [ "$1" = start ] && [ "$START_STATUS" != 0 ]; then
                    echo "start failed" >&2
                    return "$START_STATUS"
                fi
            }
            . "$1" configure "$2"
        """, "test-postinst", str(POSTINST), previous_version],
        env={**os.environ, "BOOT_CMDLINE": cmdline, "START_STATUS": str(start_status)},
        text=True,
        capture_output=True,
        timeout=5,
    )


def test_fresh_warm_install_uses_local_wheel_and_starts_without_reload():
    result = run_postinst("quiet SONIC_BOOT_TYPE=warm console=tty0")
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "depmod -a",
        f"pip3 install --no-index --no-deps {WHEEL}",
        f"systemctl --no-reload enable {UNIT}",
        f"systemctl start {UNIT}",
    ]


@pytest.mark.parametrize(("cmdline", "previous_version"), [
    ("quiet", ""),
    ("SONIC_BOOT_TYPE=fast-reboot", ""),
    ("SONIC_BOOT_TYPE=fastfast", ""),
    ("SONIC_BOOT_TYPE=warm", "1.0"),
])
def test_other_installs_keep_existing_setup(cmdline, previous_version):
    result = run_postinst(cmdline, previous_version)
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "depmod -a",
        "platform-api install",
        f"systemctl enable {UNIT}",
        f"systemctl start {UNIT}",
    ]


def test_platform_start_failure_is_reported():
    result = run_postinst("SONIC_BOOT_TYPE=warm", start_status=5)
    assert result.returncode == 5
    assert result.stderr == "start failed\n"
