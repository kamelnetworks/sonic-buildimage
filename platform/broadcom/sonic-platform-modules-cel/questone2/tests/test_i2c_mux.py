"""Exercise the Questone 2 FPGA SMBus wrapper with fault-injected mux writes."""

import ctypes
import errno
from pathlib import Path
import re
import shutil
import subprocess

import pytest


DRIVER = Path(__file__).resolve().parents[1] / 'modules/questone2_switchboard.c'


@pytest.fixture(scope='module')
def library(tmp_path_factory):
    compiler = shutil.which('cc')
    if not compiler:
        pytest.skip('the SMBus wrapper test requires a C compiler')

    source = DRIVER.read_text()
    def function(name):
        start = source.index(f'static int {name}(', source.index('Wrapper of smbus_access'))
        return source[start:source.index('\n}', start) + len('\n}')]

    definitions = re.findall(r'^#define FPGA_I2C_(?:MUX_CHANNEL_UNKNOWN|STARTUP_CLEAR_ATTEMPTS) .*$',
                             source, re.MULTILINE)
    definitions += re.findall(r'^#define I2C_MASTER_CH_7\s+7$', source, re.MULTILINE)
    harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
typedef uint8_t u8;
typedef uint16_t u16;
enum { I2C_SMBUS_WRITE, I2C_SMBUS_READ, I2C_SMBUS_BYTE, I2C_SMBUS_I2C_BLOCK_DATA };

struct i2c_dev_data {
    struct {
        unsigned char master_bus, switch_addr, channel;
    } pca9548;
};
struct i2c_adapter {
    struct i2c_dev_data data;
};
union i2c_smbus_data {
    unsigned char block[34];
};

static int fpga_i2c_master_locks[10];
static uint16_t fpga_i2c_mux_selection[10];
static int fpga_i2c_startup_error[10];
static int calls[32], failures[32], call_count, retry_delays;

static void mutex_lock(int *lock) {
    assert(!*lock);
    *lock = 1;
}

static void mutex_unlock(int *lock) {
    assert(*lock);
    *lock = 0;
}

static void usleep_range(unsigned long min, unsigned long max) {
    assert(min > 0 && max >= min);
    ++retry_delays;
}

static struct i2c_dev_data *i2c_get_adapdata(struct i2c_adapter *adapter) {
    return &adapter->data;
}

static int smbus_access(struct i2c_adapter *adapter, u16 addr,
                       unsigned short flags, char rw, u8 cmd, int size,
                       union i2c_smbus_data *data) {
    (void)flags;
    (void)rw;
    (void)size;
    (void)data;
    assert(fpga_i2c_master_locks[adapter->data.pca9548.master_bus - 1]);
    assert(call_count < 32);
    calls[call_count] = (addr << 8) | cmd;
    return failures[call_count++];
}
'''
    bindings = r'''
void reset(void) {
    memset(fpga_i2c_mux_selection, 0, sizeof(fpga_i2c_mux_selection));
    memset(fpga_i2c_startup_error, 0, sizeof(fpga_i2c_startup_error));
    memset(failures, 0, sizeof(failures));
    call_count = 0;
    retry_delays = 0;
}

void fail_call(int index, int error) { failures[index] = error; }
int calls_made(void) { return call_count; }
int get_call(int index) { return calls[index]; }
int delays_used(void) { return retry_delays; }

int clear_mux(int master, int mux, int optics) {
    struct i2c_adapter adapter = { .data = {.pca9548 = { master, mux, 0 }} };
    return fpga_i2c_startup_clear_mux(&adapter, optics);
}

int read_cage(int master, int mux, int channel, int offset) {
    struct i2c_adapter adapter = { .data = {.pca9548 = { master, mux, channel }} };
    union i2c_smbus_data data = { .block = {1} };
    return fpga_i2c_access(&adapter, 0x50, 0, I2C_SMBUS_READ, offset,
                          I2C_SMBUS_I2C_BLOCK_DATA, &data);
}
'''
    directory = tmp_path_factory.mktemp('questone_mux')
    test_source = directory / 'mux.c'
    shared_library = directory / 'mux.so'
    test_source.write_text('\n'.join((harness, *definitions, function('fpga_i2c_access'),
                                      function('fpga_i2c_startup_clear_mux'), bindings)))
    subprocess.run(
        [compiler, '-std=c11', '-Wall', '-Wextra', '-Werror', '-shared', '-fPIC',
         str(test_source), '-o', str(shared_library)],
        check=True, capture_output=True, text=True,
    )
    return ctypes.CDLL(str(shared_library))


@pytest.fixture
def mux(library):
    library.reset()
    return library


def calls(mux):
    return [mux.get_call(i) for i in range(mux.calls_made())]


def test_qsfp8_reselects_its_channel_after_a_failed_select(mux):
    mux.fail_call(0, -errno.ENXIO)
    assert mux.read_cage(2, 0x74, 3, 0) == -errno.ENXIO
    assert calls(mux) == [0x7408]

    assert mux.read_cage(2, 0x74, 3, 0) == 0
    assert mux.read_cage(2, 0x74, 3, 127) == 0
    assert mux.read_cage(2, 0x74, 3, 128) == 0
    assert calls(mux) == [0x7408, 0x7408, 0x5000, 0x507f, 0x5080]


def test_failed_old_mux_disable_blocks_reads_on_another_mux(mux):
    assert mux.read_cage(10, 0x72, 0, 0) == 0
    mux.fail_call(2, -errno.ETIMEDOUT)
    assert mux.read_cage(10, 0x73, 1, 0) == -errno.ETIMEDOUT
    assert calls(mux) == [0x7201, 0x5000, 0x7200]

    assert mux.read_cage(10, 0x73, 1, 0) == 0
    assert calls(mux)[3:] == [0x7200, 0x7302, 0x5000]


def test_failed_eeprom_transfer_reselects_only_its_own_master(mux):
    assert mux.read_cage(10, 0x74, 0, 0) == 0
    mux.fail_call(3, -errno.EIO)
    assert mux.read_cage(2, 0x74, 3, 0) == -errno.EIO
    assert mux.read_cage(10, 0x74, 0, 128) == 0
    assert mux.read_cage(2, 0x74, 3, 0) == 0
    assert calls(mux) == [0x7401, 0x5000, 0x7408, 0x5000, 0x5080, 0x7408, 0x5000]


def test_mux_reset_precedes_optoe_client_registration():
    source = DRIVER.read_text()
    assert source.index('could not clear mux') < source.index('i2c_new_client_device(i2c_adap')


def test_sfp_mux_at_fan_address_recovers_on_last_attempt(mux):
    mux.fail_call(0, -errno.ETIMEDOUT)
    mux.fail_call(1, -errno.ETIMEDOUT)
    assert mux.clear_mux(10, 0x77, 1) == 0
    assert calls(mux) == [0x7700] * 3
    assert mux.delays_used() == 2


def test_exhausted_optics_startup_clear_blocks_only_its_master(mux):
    for index in range(3):
        mux.fail_call(index, -errno.ETIMEDOUT)
    assert mux.clear_mux(10, 0x72, 1) == -errno.ETIMEDOUT
    assert mux.delays_used() == 2
    assert mux.clear_mux(10, 0x77, 1) == 0
    assert mux.read_cage(10, 0x77, 1, 0) == -errno.ETIMEDOUT
    assert calls(mux) == [0x7200] * 3 + [0x7700]

    assert mux.read_cage(2, 0x74, 3, 0) == 0
    assert calls(mux)[-2:] == [0x7408, 0x5000]


def test_fan_mux_skips_probe_and_selects_on_first_access(mux):
    assert mux.clear_mux(7, 0x77, 0) == 0
    assert calls(mux) == []
    assert mux.delays_used() == 0

    mux.fail_call(0, -errno.ETIMEDOUT)
    assert mux.read_cage(7, 0x77, 3, 0) == -errno.ETIMEDOUT
    assert calls(mux) == [0x7708]

    assert mux.read_cage(7, 0x77, 3, 0) == 0
    assert calls(mux) == [0x7708, 0x7708, 0x5000]


def test_non_timeout_startup_error_is_not_retried(mux):
    mux.fail_call(0, -errno.ENXIO)
    assert mux.clear_mux(2, 0x74, 1) == -errno.ENXIO
    assert mux.read_cage(2, 0x74, 3, 0) == -errno.ENXIO
    assert calls(mux) == [0x7400]
    assert mux.delays_used() == 0
