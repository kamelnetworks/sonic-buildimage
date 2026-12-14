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
        start = re.search(r'^static int ' + name + r'\([^;{}]*\)\s*\{', source, re.MULTILINE).start()
        return source[start:source.index('\n}', start) + len('\n}')]

    controls = (
        "FPGA_I2C_MUX_CHANNEL_UNKNOWN", "FPGA_I2C_STARTUP_CLEAR_ATTEMPTS",
        "I2C_MASTER_CH_1", "I2C_MASTER_CH_7", "I2C_MASTER_CH_10", "I2C_MASTER_CH_TOTAL",
        "I2C_MASTER_FREQ_1", "I2C_MASTER_CTRL_1", "I2C_MASTER_STATUS_1",
        "I2C_MASTER_DATA_1", "I2C_MASTER_PORT_ID_1",
    )
    definitions = [re.search(r'^#define\s+' + name + r'\s+[^\n]+', source, re.MULTILINE).group()
                   for name in controls]
    registers = [re.search(r'^enum \{\n    ' + first + r'[^}]+\};', source, re.MULTILINE).group()
                 for first in ("I2C_SR_BIT_RXAK", "I2C_CR_BIT_BCST")]
    observation = re.search(r'^struct fpga_i2c_startup_observation \{[^}]+\};', source, re.MULTILINE).group()
    harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
typedef uint8_t u8;
typedef uint16_t u16;
#define __iomem
enum { I2C_SMBUS_WRITE, I2C_SMBUS_READ, I2C_SMBUS_BYTE, I2C_SMBUS_I2C_BLOCK_DATA };

struct i2c_dev_data {
    struct {
        unsigned char master_bus, switch_addr, channel;
    } pca9548;
    struct fpga_i2c_startup_observation *startup_observation;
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

static int calls[32], failures[32], ack_steps[32], status_bytes[32], call_count, retry_delays;
static unsigned int log_count;
static int log_attempt[3], log_outcome[3];
static unsigned int log_ack_step[3], log_status[3];

static void pr_info(const char *format, int attempt, unsigned int ack_step,
                    unsigned int status, int outcome) {
    assert(strstr(format, "startup ACK observation:"));
    assert(!fpga_i2c_master_locks[6]);
    assert(log_count < 3);
    log_attempt[log_count] = attempt;
    log_ack_step[log_count] = ack_step;
    log_status[log_count] = status;
    log_outcome[log_count++] = outcome;
}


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

static unsigned long jiffies;
static bool expire_wait;
static int read_status;
static unsigned char fake_pci[4096];
static struct { void *data_base_addr; } fpga_dev = { fake_pci };

#define check(reg) ((void)(reg))
#define info(...) ((void)0)
#define msecs_to_jiffies(ms) (ms)

static int ioread8(void *reg) {
    (void)reg;
    jiffies += expire_wait ? 13 : 1;
    return read_status;
}

static void iowrite8(int value, void *reg) {
    (void)value;
    (void)reg;
}
'''
    transaction = r'''
static int smbus_access(struct i2c_adapter *adapter, u16 addr,
                       unsigned short flags, char rw, u8 cmd, int size,
                       union i2c_smbus_data *data) {
    (void)flags;
    (void)rw;
    (void)size;
    (void)data;
    assert(fpga_i2c_master_locks[adapter->data.pca9548.master_bus - 1]);
    assert(call_count < 32);
    int index = call_count++;
    calls[index] = (addr << 8) | cmd;
    if (adapter->data.startup_observation && failures[index] == -ETIMEDOUT) {
        for (int step = 1; step <= (ack_steps[index] ? ack_steps[index] : 1); step++) {
            expire_wait = step == (ack_steps[index] ? ack_steps[index] : 1);
            read_status = expire_wait ? status_bytes[index]
                : (1 << I2C_SR_BIT_MIF) | (1 << I2C_SR_BIT_MCF);
            int ret = i2c_wait_ack(adapter, 12, 1);
            assert(ret == (expire_wait ? -ETIMEDOUT : 0));
        }
    }
    return failures[index];
}
'''
    bindings = r'''
void reset(void) {
    memset(fpga_i2c_mux_selection, 0, sizeof(fpga_i2c_mux_selection));
    memset(fpga_i2c_startup_error, 0, sizeof(fpga_i2c_startup_error));
    memset(failures, 0, sizeof(failures));
    memset(ack_steps, 0, sizeof(ack_steps));
    memset(status_bytes, 0, sizeof(status_bytes));
    log_count = 0;
    jiffies = 0;
    call_count = 0;
    retry_delays = 0;
}

void fail_call(int index, int error) { failures[index] = error; }
int calls_made(void) { return call_count; }
int get_call(int index) { return calls[index]; }
void set_wait(int index, int ack_step, int status) {
    failures[index] = -ETIMEDOUT;
    ack_steps[index] = ack_step;
    status_bytes[index] = status;
}
unsigned int observation_count(void) { return log_count; }
int observation_attempt(int index) { return log_attempt[index]; }
unsigned int observation_ack(int index) { return log_ack_step[index]; }
unsigned int observation_status(int index) { return log_status[index]; }
int observation_outcome(int index) { return log_outcome[index]; }
int delays_used(void) { return retry_delays; }

int clear_mux(int master, int mux, int optics) {
    struct i2c_adapter adapter = { .data = {.pca9548 = { master, mux, 0 }} };
    int result = fpga_i2c_startup_clear_mux(&adapter, optics);
    assert(adapter.data.startup_observation == NULL);
    return result;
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
    test_source.write_text('\n'.join((harness, *definitions, *registers, observation, function('i2c_wait_ack'), transaction,
                                      function('fpga_i2c_access'), function('fpga_i2c_startup_clear_mux'), bindings)))
    subprocess.run(
        [compiler, '-std=c11', '-Wall', '-Wextra', '-Werror', '-Wno-unused-but-set-variable', '-shared', '-fPIC',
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


def observations(mux):
    return [(mux.observation_attempt(i), mux.observation_ack(i),
             mux.observation_status(i), mux.observation_outcome(i))
            for i in range(mux.observation_count())]


def test_fan_startup_reports_address_and_control_byte_timeouts_after_recovery(mux):
    mux.set_wait(0, 1, 0x20)
    mux.set_wait(1, 2, 0x21)
    assert mux.clear_mux(7, 0x77, 0) == 0
    assert observations(mux) == [(1, 1, 0x20, 0), (2, 2, 0x21, 0)]


def test_fan_startup_reports_all_attempts_on_exhaustion(mux):
    for index in range(3):
        mux.set_wait(index, 2, index)
    assert mux.clear_mux(7, 0x77, 0) == -errno.ETIMEDOUT
    assert observations(mux) == [(i + 1, 2, i, -errno.ETIMEDOUT) for i in range(3)]


def test_no_fan_observation_for_other_paths(mux):
    assert mux.clear_mux(7, 0x77, 0) == 0
    mux.set_wait(1, 1, 0x20)
    assert mux.clear_mux(10, 0x77, 1) == 0
    mux.fail_call(3, -errno.ENXIO)
    assert mux.clear_mux(7, 0x77, 0) == -errno.ENXIO
    assert observations(mux) == []
