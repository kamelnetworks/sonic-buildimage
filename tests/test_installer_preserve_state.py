"""Check the installer state-preservation helper and its install.sh wiring.

The SSH host keys and /etc/network/interfaces.d/eth0-mac live outside
/etc/sonic, so config-setup's migration does not carry them. The installer
embedded in the new image copies them into the new overlay before first boot
(#280, #282). The shell test exercises the helper against temporary trees.
"""
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class InstallerPreserveStateTest(unittest.TestCase):
    def test_helper_behaviour(self):
        subprocess.run(
            ['sh', str(ROOT / 'installer' / 'tests' / 'test_preserve_sonic_state.sh')],
            check=True,
            capture_output=True,
            text=True,
        )

    def test_install_sh_calls_helper_for_sonic_installs(self):
        install = (ROOT / 'installer' / 'install.sh').read_text()
        self.assertIn('. ./preserve_sonic_state.sh', install)
        self.assertIn(
            'if [ "$install_env" = "sonic" ]; then\n'
            '    preserve_sonic_state "$demo_mnt/$image_dir/rw"\n'
            'fi',
            install,
        )


if __name__ == '__main__':
    unittest.main()
