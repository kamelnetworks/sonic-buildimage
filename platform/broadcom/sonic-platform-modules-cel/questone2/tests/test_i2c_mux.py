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
        match = re.search(rf'^static int {name}\([^;]*?\)\n\{{', source, re.MULTILINE)
        start = match.start()
        return source[start:source.index('\n}', start) + len('\n}')]

    definitions = re.findall(r'^#define FPGA_I2C_(?:MUX_CHANNEL_UNKNOWN|STARTUP_CLEAR_ATTEMPTS|RECOVERY_DELAY_MS) .*$',
                             source, re.MULTILINE)
    definitions.extend(re.findall(r'^#define I2C_MASTER_CH_(?:[0-9]+|TOTAL) .*$',
                                  source, re.MULTILINE))
    topology_start = source.index('enum PORT_TYPE {')
    topology_end = source.index('struct fpga_device{', topology_start)
    topology = source[topology_start:topology_end]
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

'''
    mocks = r'''
#define ARRAY_SIZE(array) (sizeof(array) / sizeof((array)[0]))
static unsigned long jiffies;
#define time_before(a, b) ((long)((a) - (b)) < 0)
#define msecs_to_jiffies(ms) (ms)

struct i2c_adapter {
    struct i2c_dev_data data;
};
union i2c_smbus_data {
    unsigned char block[34];
};

static int fpga_i2c_master_locks[10];
static uint16_t fpga_i2c_mux_selection[10];
static int fpga_i2c_startup_error[10];
static bool fpga_i2c_recovery_armed[10];
static unsigned long fpga_i2c_retry_at[10];
static int calls[64], portids[64], failures[64], call_count, retry_delays;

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

static int smbus_access_on_port(struct i2c_adapter *adapter, unsigned int portid,
                                u16 addr, unsigned short flags, char rw, u8 cmd, int size,
                                union i2c_smbus_data *data) {
    (void)flags;
    (void)rw;
    (void)size;
    (void)data;
    assert(fpga_i2c_master_locks[adapter->data.pca9548.master_bus - 1]);
    assert(call_count < (int)ARRAY_SIZE(calls));
    calls[call_count] = (addr << 8) | cmd;
    portids[call_count] = portid;
    return failures[call_count++];
}
'''
    bindings = r'''
static struct i2c_adapter fixture_adapter(int master, int mux, int channel) {
    for (unsigned int portid = 0; portid < ARRAY_SIZE(fpga_i2c_bus_dev); portid++) {
        const struct i2c_switch *device = &fpga_i2c_bus_dev[portid];
        if (device->master_bus == master && device->switch_addr == mux && device->channel == channel) {
            struct i2c_adapter result = { .data = {.portid = portid, .pca9548 = *device} };
            return result;
        }
    }

    assert(false);
    return (struct i2c_adapter){0};
}

void reset(void) {
    memset(fpga_i2c_mux_selection, 0, sizeof(fpga_i2c_mux_selection));
    memset(fpga_i2c_startup_error, 0, sizeof(fpga_i2c_startup_error));
    memset(fpga_i2c_recovery_armed, 0, sizeof(fpga_i2c_recovery_armed));
    memset(fpga_i2c_retry_at, 0, sizeof(fpga_i2c_retry_at));
    jiffies = 0;
    memset(failures, 0, sizeof(failures));
    call_count = 0;
    retry_delays = 0;
}

void fail_call(int index, int error) { failures[index] = error; }
int calls_made(void) { return call_count; }
int get_call(int index) { return calls[index]; }
int get_portid(int index) { return portids[index]; }
void arm_recovery(int master) { fpga_i2c_recovery_armed[master - 1] = true; }
void advance_ms(unsigned int delay) { jiffies += delay; }
void wrap_clock_soon(void) { jiffies = (unsigned long)-500; }
int delays_used(void) { return retry_delays; }

int clear_mux(int master, int mux, int optics) {
    struct i2c_adapter adapter = fixture_adapter(master, mux, 0);
    return fpga_i2c_startup_clear_mux(&adapter, optics);
}

int read_cage(int master, int mux, int channel, int offset) {
    struct i2c_adapter adapter = fixture_adapter(master, mux, channel);
    union i2c_smbus_data data = { .block = {1} };
    return fpga_i2c_access(&adapter, 0x50, 0, I2C_SMBUS_READ, offset,
                          I2C_SMBUS_I2C_BLOCK_DATA, &data);
}
'''
    directory = tmp_path_factory.mktemp('questone_mux')
    test_source = directory / 'mux.c'
    shared_library = directory / 'mux.so'
    test_source.write_text('\n'.join((harness, *definitions, topology, mocks, function('smbus_access'),
                                      function('fpga_i2c_recover_master'), function('fpga_i2c_access'),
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


def test_fan_startup_clear_recovers_on_last_attempt(mux):
    mux.fail_call(0, -errno.ETIMEDOUT)
    mux.fail_call(1, -errno.ETIMEDOUT)
    assert mux.clear_mux(7, 0x77, 0) == 0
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


def test_exhausted_fan_startup_clear_leaves_lazy_select_available(mux):
    for index in range(3):
        mux.fail_call(index, -errno.ETIMEDOUT)
    assert mux.clear_mux(7, 0x77, 0) == -errno.ETIMEDOUT
    assert calls(mux) == [0x7700] * 3
    assert mux.read_cage(7, 0x77, 0, 0) == 0
    assert calls(mux)[-2:] == [0x7701, 0x5000]


def test_non_timeout_startup_error_is_not_retried(mux):
    mux.fail_call(0, -errno.ENXIO)
    assert mux.clear_mux(2, 0x74, 1) == -errno.ENXIO
    assert mux.read_cage(2, 0x74, 3, 0) == -errno.ENXIO
    assert calls(mux) == [0x7400]
    assert mux.delays_used() == 0


def test_optics_master_recovers_only_after_all_muxes_are_cleared(mux):
    for index in range(3):
        mux.fail_call(index, -errno.ETIMEDOUT)
    assert mux.clear_mux(10, 0x72, 1) == -errno.ETIMEDOUT
    mux.advance_ms(1000)
    assert mux.read_cage(10, 0x77, 1, 0) == -errno.ETIMEDOUT
    assert calls(mux) == [0x7200] * 3

    mux.arm_recovery(10)
    assert mux.read_cage(10, 0x77, 1, 0) == 0
    assert calls(mux)[3:] == [0x7200, 0x7300, 0x7400, 0x7500, 0x7600, 0x7700, 0x7702, 0x5000]
    assert [mux.get_portid(i) for i in range(3, 11)] == [0, 8, 16, 24, 32, 40, 41, 41]
    assert mux.read_cage(10, 0x77, 1, 127) == 0
    assert calls(mux)[-1] == 0x507f


def test_partial_recovery_stays_blocked_and_restarts_from_first_mux(mux):
    mux.fail_call(0, -errno.ENXIO)
    assert mux.clear_mux(10, 0x72, 1) == -errno.ENXIO
    mux.arm_recovery(10)
    mux.advance_ms(1000)

    mux.fail_call(2, -errno.ETIMEDOUT)
    assert mux.read_cage(10, 0x77, 1, 0) == -errno.ETIMEDOUT
    mux.advance_ms(999)
    assert mux.read_cage(10, 0x77, 1, 0) == -errno.ETIMEDOUT
    assert calls(mux) == [0x7200, 0x7200, 0x7300]
    assert mux.read_cage(2, 0x74, 3, 0) == 0

    mux.advance_ms(1)
    assert mux.read_cage(10, 0x77, 1, 0) == 0
    assert calls(mux)[5:] == [0x7200, 0x7300, 0x7400, 0x7500, 0x7600, 0x7700, 0x7702, 0x5000]


def test_optics_recovery_deadline_survives_jiffies_wrap(mux):
    mux.wrap_clock_soon()
    mux.fail_call(0, -errno.ENXIO)
    assert mux.clear_mux(2, 0x74, 1) == -errno.ENXIO
    mux.arm_recovery(2)
    mux.advance_ms(999)
    assert mux.read_cage(2, 0x74, 3, 0) == -errno.ENXIO
    assert calls(mux) == [0x7400]

    mux.advance_ms(1)
    assert mux.read_cage(2, 0x74, 3, 0) == 0
    assert calls(mux) == [0x7400, 0x7400, 0x7408, 0x5000]
