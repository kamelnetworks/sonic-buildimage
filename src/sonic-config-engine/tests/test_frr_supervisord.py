"""Render the docker-fpm-frr supervisord and critical_processes templates.

bfdd must run in every routing config mode, so BFD works for BGP peers in
separated, split, split-unified and unified mode (kamelnetworks #361).
"""
import configparser
import os
from unittest import TestCase

import jinja2

TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                            '..', '..', '..', 'dockers', 'docker-fpm-frr',
                            'frr', 'supervisord')

MODES = [
    # (docker_routing_config_mode, frr_mgmt_framework_config)
    (None, None),
    ('separated', None),
    ('separated', 'false'),
    ('separated', 'true'),
    ('split', None),
    ('split-unified', None),
    ('unified', 'true'),
]


def _metadata(mode, mgmt):
    localhost = {'hostname': 'sonic'}
    if mode is not None:
        localhost['docker_routing_config_mode'] = mode
    if mgmt is not None:
        localhost['frr_mgmt_framework_config'] = mgmt
    return {'localhost': localhost}


def _render(name, **data):
    # Same environment options sonic-cfggen uses.
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATE_DIR),
                             trim_blocks=True)
    return env.get_template(name).render(**data)


def _programs(rendered):
    parser = configparser.RawConfigParser(strict=False)
    parser.read_string(rendered)
    return {s[len('program:'):]: parser[s]
            for s in parser.sections() if s.startswith('program:')}


class TestFrrSupervisord(TestCase):
    def test_bfdd_program_in_every_mode(self):
        for mode, mgmt in MODES:
            with self.subTest(mode=mode, frr_mgmt_framework_config=mgmt):
                programs = _programs(_render('supervisord.conf.j2',
                                             DEVICE_METADATA=_metadata(mode, mgmt)))
                self.assertIn('bfdd', programs)
                bfdd = programs['bfdd']
                self.assertEqual(bfdd['command'], '/usr/lib/frr/bfdd -P 0')
                self.assertEqual(bfdd['dependent_startup'], 'true')
                self.assertEqual(bfdd['dependent_startup_wait_for'], 'zebra:running')

    def test_bfdd_program_without_device_metadata(self):
        # docker-sonic-vs renders the shared template too; DEVICE_METADATA
        # may be absent there.
        programs = _programs(_render('supervisord.conf.j2'))
        self.assertIn('bfdd', programs)

    def test_bfdd_is_critical_in_every_mode(self):
        for mode, mgmt in MODES:
            with self.subTest(mode=mode, frr_mgmt_framework_config=mgmt):
                lines = _render('critical_processes.j2',
                                DEVICE_METADATA=_metadata(mode, mgmt)).split()
                self.assertIn('program:bfdd', lines)
                self.assertEqual(lines.count('program:bfdd'), 1)

    def test_other_daemons_still_gated_on_mgmt_framework(self):
        # Only bfdd moved out of the frr_mgmt_framework_config gate.
        bgpcfgd = _programs(_render('supervisord.conf.j2',
                                    DEVICE_METADATA=_metadata('separated', None)))
        self.assertIn('bgpcfgd', bgpcfgd)
        for daemon in ('ospfd', 'pimd', 'pathd', 'frrcfgd'):
            self.assertNotIn(daemon, bgpcfgd)

        frrcfgd = _programs(_render('supervisord.conf.j2',
                                    DEVICE_METADATA=_metadata('unified', 'true')))
        self.assertNotIn('bgpcfgd', frrcfgd)
        for daemon in ('ospfd', 'pimd', 'pathd', 'frrcfgd'):
            self.assertIn(daemon, frrcfgd)
