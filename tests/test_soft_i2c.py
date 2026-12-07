"""以编译后的 MA03 软件 I2C 验证开漏总线稳定前不误读 ACK 和数据。"""
import unittest

from test_ak09974c_firmware import Firmware


class SoftI2CTests(unittest.TestCase):
    def setUp(self):
        self.f = Firmware()
        self.now_us = 0
        self.scl = 0
        self.sda = 0
        self.release_us = 0
        self.low_us = 0
        self.read_pattern = None
        self.bit = -1
        self.written = []
        self.slave_ack = False
        for name in ('IIC_Start', 'IIC_Stop', 'I2C_WriteByte', 'I2C_WaitAck',
                     'I2C_ReadByte', 'I2C_SendAck', 'I2C_DevicePresent'):
            self.f.stubs.pop(self.f.sym[name], None)
        self.f.stub('Delay_us', self.delay)
        self.f.stub('plat_swi2c_scl', self.clock)
        self.f.stub('plat_swi2c_sda', self.data)
        self.f.stub('plat_swi2c_sda_read', self.read)

    def delay(self):
        self.now_us += self.f.reg(0)

    def clock(self):
        high = self.f.reg(1)
        if high and not self.scl:
            self.bit += 1
            self.written.append(self.sda)
        elif not high and self.scl:
            self.low_us = self.now_us
        self.scl = high

    def data(self):
        high = self.f.reg(1)
        if high and not self.sda:
            self.release_us = self.now_us
        self.sda = high

    def read(self):
        if not self.sda or self.slave_ack:
            return 0
        # 模拟电平转换及上拉造成的 2 us 稳定时间，避免无从机时把残留低电平当 ACK。
        if self.now_us - self.release_us < 2:
            return 0
        if self.read_pattern is not None:
            bit = (self.read_pattern >> (7 - self.bit)) & 1
            return bit if self.now_us - self.low_us >= 2 else 0
        return 1

    def test_released_bus_does_not_report_phantom_ack(self):
        self.assertEqual(self.f.call('I2C_WaitAck', 0), 1)

    def test_slave_ack_is_accepted(self):
        self.slave_ack = True
        self.assertEqual(self.f.call('I2C_WaitAck', 0), 0)

    def test_read_waits_for_open_drain_data_to_settle(self):
        self.read_pattern = 0xC2
        self.assertEqual(self.f.call('I2C_ReadByte', 0), 0xC2)

    def test_write_transmits_msb_first(self):
        self.f.call('I2C_WriteByte', 0, 0xA6)
        self.assertEqual(self.written, [1, 0, 1, 0, 0, 1, 1, 0])


if __name__ == '__main__':
    unittest.main()
