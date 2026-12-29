import os
from pathlib import Path
import subprocess

import pytest


POSTINST = (Path(__file__).resolve().parents[2] /
            "debian/platform-modules-questone2.postinst")
UNIT = "platform-modules-questone2.service"


def run_postinst(cmdline, previous_version="", start_status=0):
    return subprocess.run(
        ["bash", "-c", """
            cat() { printf '%s\\n' "$BOOT_CMDLINE"; }
            depmod() { echo "depmod $*"; }
            pip3() { echo "unexpected pip3 $*"; }
            function /usr/local/bin/platform_api_mgnt.sh { echo "unexpected platform-api $*"; }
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


@pytest.mark.parametrize("cmdline", ["quiet", "SONIC_BOOT_TYPE=warm", "SONIC_BOOT_TYPE=fast-reboot"])
def test_fresh_install_adds_native_link_without_reloading(cmdline):
    result = run_postinst(cmdline)
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "depmod -a",
        f"systemctl --no-reload add-wants multi-user.target {UNIT}",
        f"systemctl start {UNIT}",
    ]


def test_upgrade_refreshes_unit_definitions_without_sysv_enable():
    result = run_postinst("SONIC_BOOT_TYPE=warm", previous_version="1.0")
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "depmod -a",
        f"systemctl add-wants multi-user.target {UNIT}",
        f"systemctl start {UNIT}",
    ]


def test_platform_start_failure_is_reported():
    result = run_postinst("quiet", start_status=5)
    assert result.returncode == 5
    assert result.stderr == "start failed\n"
