"""用实际 ARM 固件验证 MA03 参考传感器降级、恢复和串口状态。"""
import json
import struct
import unittest

import test_ak09974c_firmware as fw

SCRATCH=0x20014000


class ReferenceFallbackTests(unittest.TestCase):
    def setUp(self):
        f=self.f=fw.Firmware()
        f.call('Config_SetDefaults',f.sym['g_config'])
        self.actual=fw.FakeAK(f.bus,(100,-200,300))
        self.reference=fw.FakeAK(f.bus,(10,20,-30))
        f.bus.devs={0x21:self.actual,0x22:self.reference}

    def cfg(self):
        return json.loads(self.f.command('ML GETCFG').split('CFG_BEGIN\r\n')[1].split('\r\nCFG_END')[0])

    def sample(self):
        f=self.f
        self.assertEqual(f.call('get_sensor_data'),0)
        f.call('data_process')
        f.call('format_processed_sensor_data',0,SCRATCH,384)
        return f.string(SCRATCH)

    def test_missing_reference_starts_calibrates_and_emits_actual_only(self):
        f=self.f
        del f.bus.devs[0x22]
        before=self.cfg()
        self.assertEqual(f.call('sensor_start'),0)
        self.assertEqual(self.cfg(),before)
        self.assertIn('running=1 calibrated=1',f.command('ML STATUS'))
        self.assertIn('samples=300 attempts=300',f.command('ML STATUS'))
        self.assertIn('ref_valid=0',f.command('ML STATUS'))
        self.assertEqual(f.call('Sensor_GetNodeBypass') & 16,16)
        cal=f.sym['sensor_calibration']
        for got,raw in zip(f.floats(cal,3),(100,-200,300)):
            self.assertAlmostEqual(got,raw*1.1,places=3)
        self.assertEqual(f.floats(cal+16,4),(0,0,0,0))
        self.assertEqual(f.floats(cal+48,4),(0,0,0,0))
        f.command('ML FORMAT v2')
        f.command('ML REFOUT 1')
        f.call('Sensor_SetTrace',1)
        self.actual.field[0]+=100
        line=self.sample()
        self.assertIn('valid=1',line)
        self.assertIn('ref_valid=0',line)
        self.assertNotIn(' rx=',line)
        self.assertGreater(f.floats(f.sym['processed_sensor_data'],1)[0],0)
        self.assertEqual(f.call('Sensor_TakeTrace',SCRATCH+512),1)
        executed=struct.unpack('<H',f.u.mem_read(SCRATCH+512+250,2))[0]
        self.assertFalse(executed & (1<<4))
        self.assertTrue(executed & (1<<2))
        f.call('Sensor_FormatTrace',SCRATCH+512,4,SCRATCH,384)
        self.assertIn('s=4 run=0 valid=1',f.string(SCRATCH))
        self.assertEqual(f.call('Sensor_SetNode',4,1),1)
        self.assertEqual(self.cfg(),before)

    def test_invalid_reference_id_or_configuration_still_allows_start(self):
        for failure in ('id','config'):
            with self.subTest(failure=failure):
                self.setUp()
                f=self.f
                if failure=='id':
                    stream=self.reference.stream
                    self.reference.stream=lambda reg:[0,0,0,0] if reg==0 else stream(reg)
                else:
                    apply=f.sym['Config_ApplyToSensor']
                    # 第二颗器件应用配置时失败，保留实际器件的真实初始化和配置。
                    from unicorn import UC_HOOK_CODE
                    def fail_reference(u,address,size,data):
                        if address==apply and f.reg(2)==f.sym['reference_sensors']:
                            from unicorn.arm_const import UC_ARM_REG_R0,UC_ARM_REG_PC,UC_ARM_REG_LR
                            u.reg_write(UC_ARM_REG_R0,1)
                            u.reg_write(UC_ARM_REG_PC,u.reg_read(UC_ARM_REG_LR))
                    f.u.hook_add(UC_HOOK_CODE,fail_reference)
                self.assertEqual(f.call('sensor_start'),0)
                self.assertEqual(f.call('Sensor_ReferenceAvailable'),0)

    def test_missing_or_invalid_actual_sensor_still_prevents_start(self):
        for failure in ('missing','id'):
            with self.subTest(failure=failure):
                self.setUp()
                if failure=='missing': del self.f.bus.devs[0x21]
                else:
                    stream=self.actual.stream
                    self.actual.stream=lambda reg:[0,0,0,0] if reg==0 else stream(reg)
                self.assertEqual(self.f.call('sensor_start'),1)
                self.assertEqual(self.f.u.mem_read(self.f.sym['SENSOR_Run'],1),b'\x00')

    def test_restart_recovers_reference_without_changing_user_flags(self):
        for enabled in (False,True):
            with self.subTest(enabled=enabled):
                self.setUp()
                f=self.f
                f.call('Sensor_SetNode',4,int(enabled))
                before=self.cfg()
                del f.bus.devs[0x22]
                self.assertEqual(f.call('sensor_start'),0)
                f.bus.devs[0x22]=self.reference
                self.assertEqual(f.call('sensor_start'),0)
                self.assertEqual(f.call('Sensor_ReferenceAvailable'),1)
                self.assertEqual(f.call('Sensor_GetNodeBypass') & 16,0)
                self.assertEqual(self.cfg(),before)
                self.assertNotEqual(f.floats(f.sym['sensor_calibration']+16,3),(0,0,0))
                f.command('ML FORMAT v2')
                f.command('ML REFOUT 1')
                f.call('Sensor_SetTrace',1)
                self.assertIn('ref_valid=1',self.sample())
                self.assertEqual(f.call('Sensor_TakeTrace',SCRATCH+512),1)
                executed=struct.unpack('<H',f.u.mem_read(SCRATCH+512+250,2))[0]
                self.assertEqual(bool(executed & 16),enabled)

    def test_processing_uses_queued_frame_reference_validity(self):
        f=self.f
        del f.bus.devs[0x22]
        self.assertEqual(f.call('sensor_start'),0)
        # 故障前已入队的双传感器帧，不能被当前全局降级状态重解释。
        pair=struct.pack('<4f4fBB2x',110,-220,330,0,11,22,-33,0,1,0)
        f.u.mem_write(SCRATCH,pair)
        f.u.mem_write(SCRATCH+64,struct.pack('<IIIHBBB3x',10000,10000,1,100,1,0,0))
        f.call('Sensor_SetTrace',1)
        f.call('Sensor_ProcessSample',SCRATCH,SCRATCH+64)
        self.assertEqual(f.call('Sensor_TakeTrace',SCRATCH+512),1)
        self.assertTrue(struct.unpack('<H',f.u.mem_read(SCRATCH+512+250,2))[0] & 16)
        # 参考恢复后的旧单传感器帧仍需旁路补偿。
        f.bus.devs[0x22]=self.reference
        self.assertEqual(f.call('sensor_start'),0)
        f.u.mem_write(SCRATCH,pair[:33]+b'\x01'+pair[34:])
        f.call('Sensor_SetTrace',1)
        f.call('Sensor_ProcessSample',SCRATCH,SCRATCH+64)
        self.assertEqual(f.call('Sensor_TakeTrace',SCRATCH+512),1)
        self.assertFalse(struct.unpack('<H',f.u.mem_read(SCRATCH+512+250,2))[0] & 16)


if __name__=='__main__':
    unittest.main(verbosity=2)
