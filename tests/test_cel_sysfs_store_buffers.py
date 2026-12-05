"""Guard the sysfs store handlers of the release platforms' Celestica modules.

sysfs hands a store handler 'count' bytes followed by a NUL. A handler that
copies 'buf' with strcpy() into a 'count'-sized array writes one byte too
many, which FORTIFY_SOURCE turns into a kernel panic (#205: 'reboot' arms the
watchdog through setreg and panicked Seastone 2 and Silverstone-X). Sizing the
array 'count + 1' fixes the copy, but it still puts a write-sized allocation
on the kernel stack, so the handlers must use a fixed-size buffer and reject
oversize writes with -EINVAL. This only reads the sources; the modules are
built with the image.
"""
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
HANDLERS = {
    'platform/broadcom/sonic-platform-modules-cel/seastone2/modules/baseboard_cpld.c': (
        'setreg_store',
    ),
    'platform/broadcom/sonic-platform-modules-cel/seastone2/modules/switchboard_fpga.c': (
        'set_fpga_reg_value',
        'cpld1_setreg_store',
        'cpld2_setreg_store',
    ),
    'platform/marvell-teralynx/sonic-platform-modules-cel/silverstone-x/modules/lpc_basecpld.c': (
        'setreg_store',
    ),
    'platform/marvell-teralynx/sonic-platform-modules-cel/silverstone-x/modules/fpga_system.c': (
        'set_fpga_reg_value',
    ),
    'platform/marvell-teralynx/sonic-platform-modules-cel/silverstone-x/modules/i2c_switchcpld.c': (
        'setreg_store',
    ),
}
# Any array extent that is not a literal or a macro is a variable-length array.
ARRAY_DECL = re.compile(
    r'\b(?:unsigned\s+char|char|u8|uint8_t|int|long|u16|uint16_t|u32|uint32_t)'
    r'\s+\w+\s*\[\s*([^\]]*?)\s*\]')
CONSTANT_EXTENT = re.compile(
    r'(?:\d+|0x[0-9a-fA-F]+|[A-Z_][A-Z0-9_]*)'
    r'(?:\s*[+*]\s*(?:\d+|0x[0-9a-fA-F]+|[A-Z_][A-Z0-9_]*))*')
UNBOUNDED_COPY = re.compile(r'\bstrcpy\s*\(\s*\w+\s*,\s*buf\s*\)')
LENGTH_GUARD = re.compile(
    r'if\s*\(\s*count\s*>=\s*(?:sizeof\s*\(\s*clone\s*\)|32)\s*\)\s*'
    r'\{?\s*return\s+-EINVAL\s*;', re.S)
BOUNDED_COPY = 'strscpy(clone, buf, sizeof(clone))'


class CelSysfsStoreBufferTest(unittest.TestCase):
    def function_body(self, text, name):
        match = re.search(
            r'\bstatic\s+ssize_t\s+' + re.escape(name) + r'\s*\([^;{]*\)\s*\{',
            text, re.S)
        if match is None:
            return None
        depth = 1
        pos = match.end()
        while pos < len(text) and depth:
            if text[pos] == '{':
                depth += 1
            elif text[pos] == '}':
                depth -= 1
            pos += 1
        if depth:
            return None
        return text[match.end():pos - 1]

    def bodies(self):
        found = []
        for path, names in HANDLERS.items():
            text = (ROOT / path).read_text(errors='replace')
            for name in names:
                body = self.function_body(text, name)
                self.assertIsNotNone(body, f'{path}: {name} not found')
                found.append((path, name, body))
        self.assertEqual(len(found), 7, 'expected seven sysfs store handlers')
        return found

    def test_no_variable_length_array_in_store_handlers(self):
        offenders = [f'{path}: {name}: {match.group(0)}'
                     for path, name, body in self.bodies()
                     for match in ARRAY_DECL.finditer(body)
                     if match.group(1) and not CONSTANT_EXTENT.fullmatch(match.group(1))]
        self.assertEqual(offenders, [],
                         'use a fixed-size buffer sized for the register/value syntax')

    def test_store_handlers_reject_oversize_writes_before_the_copy(self):
        for path, name, body in self.bodies():
            guard = LENGTH_GUARD.search(body)
            self.assertIsNotNone(
                guard,
                f'{path}: {name} must return -EINVAL for count >= sizeof(clone)')
            copy = body.find(BOUNDED_COPY)
            self.assertNotEqual(copy, -1,
                                f'{path}: {name} must copy with {BOUNDED_COPY}')
            self.assertLess(guard.start(), copy,
                            f'{path}: {name} must reject oversize writes before the copy')

    def test_no_unbounded_copy_of_the_sysfs_buffer(self):
        files = [ROOT / name for name in HANDLERS]
        offenders = [f'{path.relative_to(ROOT)}:{number}: {line.strip()}'
                     for path in files
                     for number, line in enumerate(path.read_text(errors='replace').splitlines(), 1)
                     if UNBOUNDED_COPY.search(line)]
        self.assertEqual(offenders, [],
                         'copy a sysfs buffer with strscpy(dst, buf, sizeof(dst))')


if __name__ == '__main__':
    unittest.main()
