from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_docker_teamd_init import CFGGEN, ROOT, load_cfggen


LOGROTATE = ROOT / "files/image_config/logrotate"


class LogrotateConfigTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfggen = load_cfggen()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("rsyslog.j2", "on_demand_archived_log_clean_up.j2"):
            shutil.copyfile(LOGROTATE / name, self.root / name)
        self.capture = self.root / "cfggen-args"
        stub = self.root / "sonic-cfggen"
        stub.write_text(f'#!/bin/bash\nprintf \'%s\\0\' "$@" > {shlex.quote(str(self.capture))}\n')
        stub.chmod(0o755)
        self.script = (LOGROTATE / "logrotate-config.sh").read_text().replace(
            "/usr/share/sonic/templates", shlex.quote(str(self.root))
        ).replace("/etc/logrotate.d/rsyslog", shlex.quote(str(self.root / "rsyslog")))

    def startup_args(self):
        env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}")
        subprocess.run(["bash", "-c", self.script], env=env, check=True)
        return self.capture.read_text().rstrip("\0").split("\0")

    def render(self, args):
        output = StringIO()
        with mock.patch.object(sys, "argv", [str(CFGGEN), *args]), redirect_stdout(output):
            self.cfggen.main()
        return output.getvalue()

    def test_stock_config_matches_full_db_render_at_each_size(self):
        args = self.startup_args()
        self.assertNotIn("-d", args)
        for size in (204800, 409600, 409601):
            with self.subTest(size=size):
                args[-1] = f'{{"var_log_kb":{size}}}'
                self.assertEqual(self.render(args), self.render(["-d", *args]))

    def test_organization_template_still_gets_db_values(self):
        (self.root / "rsyslog_organization.j2").write_text(
            "# Device type={{ DEVICE_METADATA.localhost.type }}\n"
        )
        args = self.startup_args()
        self.assertIn("-d", args)
        self.assertIn("# Device type=LeafRouter", self.render(args))


if __name__ == "__main__":
    unittest.main()
