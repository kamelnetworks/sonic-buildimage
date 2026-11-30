# Issue 212: CMIS loopback page-13h write NACK on Silverstone-X

Status: investigation only, no functional change. Public analysis is in
<https://github.com/kamelnetworks/sonic-buildimage/issues/212#issuecomment-7278077566>.

The CMIS page/offset is correct in both 202411 and 202611 (page 13h, byte 183,
flat offset 0xA37). The failure is at/before the I2C write.

Ranked suspects:

1. 202411 Silverstone-X can run a private `optoe.ko` from the platform package.
   It only registers `optoe1`/`optoe2`, while `sfp.py` asks for `optoe3` for
   QSFP-DD. If this copy wins the depmod ordering, a QSFP-DD stays on the legacy
   QSFP class (or loses its device on the failed rebind). 202611 removes the
   private copy (`e2f075981`) and always uses the kernel driver.
2. 202411 has no CMIS bank support. The kernel optoe patch only supports bank 0;
   bank-select arrived in 202611 (`15a20e6`). A page-only write is wrong if the
   module is not in bank 0.
3. `fpga-xiic-i2c` ISR bit 0x2 is `XIIC_INTR_TX_ERROR_MASK`, a real slave NACK.
   The driver maps it to `-ETIMEDOUT`, soft-resets and retries 5 times; optoe
   retries the byte write for 25 ms. That produces the repeated dmesg lines.
4. 202411 uses default-application lane masks; 202611 maps `0xff` to the active
   application's lane count (`80a4857`). Lower probability for Ethernet200.

Next read-only checks: dump page-13h bytes 128 and 180-183 with
`sfputil read-eeprom`; inspect `/sys/bus/i2c/devices/37-0050/{name,dev_class,write_max,max_bank_size}`
and `modinfo -n optoe`; then i2cdetect/i2cget on bus 37. Only then try
`sfputil write-eeprom ... -n 13 -o 183 -d 01 --verify` to separate API from
module write-protect/busy behaviour.
