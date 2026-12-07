"""验证编译后的采集状态机不延时、不重复触发，并支持取消和超时恢复。"""
import struct
import unittest

import test_ak09974c_firmware as fw

CTX=0x20014000


class AsyncAcquisitionTests(unittest.TestCase):
    def setUp(self):
        self.f=fw.Firmware()
        f=self.f
        f.call('Config_SetDefaults',f.sym['g_config'])
        self.actual=fw.FakeAK(f.bus,(100,-200,300))
        self.reference=fw.FakeAK(f.bus,(10,20,-30))
        f.bus.devs={0x21:self.actual,0x22:self.reference}
        self.scan()
        f.u.mem_write(CTX,bytes(128))
        def blocked():
            raise AssertionError('异步 Step 不允许调用延时')
        f.stub('Delay_ms',blocked)
        f.stub('plat_delay_ms',blocked)

    def scan(self):
        self.assertEqual(self.f.call('Scan_Ports'),1)
        self.f.u.mem_write(self.f.sym['SENSOR_Run'],b'\x01')

    def step(self):
        return self.f.call('Sensor_AcquisitionStep',CTX)

    def complete(self):
        for _ in range(110):
            result=self.step()
            if result: return result
            self.f.bus.now+=self.f.call('Sensor_AcquisitionWaitMs',CTX)
        self.fail('状态机未在有限次数内完成')

    def test_single_conversion_waits_without_retriggering_or_delaying(self):
        f=self.f
        self.assertEqual(f.parse({'product':'MA03','sensor':{'opmode':0}}),0)
        # 扫描中的驱动初始化也会延时，先恢复原启动期延时桩。
        f.stub('Delay_ms',lambda:setattr(f.bus,'now',f.bus.now+f.reg(0)))
        self.scan()
        f.stub('Delay_ms',lambda:self.fail('Step 内出现同步等待'))
        before=f.bus.now
        self.assertEqual(self.step(),0)
        writes=list(self.actual.writes)
        for _ in range(10): self.assertEqual(self.step(),0)
        self.assertEqual(self.actual.writes,writes)
        self.assertEqual(f.bus.now,before)
        self.assertEqual(f.call('Sensor_AcquisitionWaitMs',CTX),3)
        self.assertEqual(self.complete(),1)
        self.assertEqual(f.u.mem_read(CTX+32,1),b'\x01')

    def test_continuous_ready_pair_requires_no_delay(self):
        f=self.f
        f.bus.now+=10
        before=f.bus.now
        writes=list(self.actual.writes)
        self.assertEqual(self.complete(),1)
        self.assertEqual(f.bus.now,before)
        self.assertEqual(self.actual.writes,writes)
        self.assertEqual((self.actual.drdy,self.reference.drdy),(0,0))
        self.assertEqual(f.u.mem_read(CTX+36+15,1),b'\x00')

    def test_reference_timeout_latches_actual_only_until_rescan(self):
        f=self.f
        f.bus.now+=10
        self.actual.tick()
        self.reference.drdy=0
        self.reference.next_cycle=None
        before=f.bus.now
        self.assertEqual(self.complete(),1)
        self.assertAlmostEqual(f.bus.now-before,100,places=3)
        self.assertEqual(f.u.mem_read(CTX+32,2),b'\x01\x01')
        self.assertEqual(f.u.mem_read(CTX+52,1),b'\x00')
        self.assertEqual(self.actual.drdy,0)
        self.assertEqual(f.call('Sensor_ReferenceAvailable'),0)
        self.reference.next_cycle=f.bus.now+1
        self.assertEqual(self.complete(),1)
        self.assertEqual(f.u.mem_read(CTX+32,2),b'\x01\x01')
        f.stub('Delay_ms',lambda:setattr(f.bus,'now',f.bus.now+f.reg(0)))
        self.scan()
        self.assertEqual(self.complete(),1)
        self.assertEqual(f.u.mem_read(CTX+32,2),b'\x01\x00')

    def test_reference_fault_or_disconnect_keeps_actual_samples_and_stops_polling(self):
        for fault in ('overrange','disconnect'):
            with self.subTest(fault=fault):
                self.setUp()
                f=self.f
                f.bus.now+=10
                if fault=='overrange': self.reference.err=1
                else: del f.bus.devs[0x22]
                self.assertEqual(self.complete(),1)
                self.assertEqual(f.u.mem_read(CTX+32,2),b'\x01\x01')
                self.assertEqual(f.floats(CTX+16,4),(0,0,0,0))
                self.assertEqual(f.call('Sensor_GetNodeBypass') & 16,16)
                f.bus.devs.pop(0x22,None)
                reads=[]
                write=f.bus.write_byte
                def track(b):
                    if f.bus.phase=='addr': reads.append(b>>1)
                    write(b)
                f.bus.write_byte=track
                self.assertEqual(self.complete(),1)
                self.assertNotIn(0x22,reads)

    def test_reference_data_read_error_keeps_actual_sample(self):
        f=self.f
        f.bus.now+=10
        self.assertEqual(self.step(),0)
        self.assertEqual(self.step(),0)
        del f.bus.devs[0x22]
        self.assertEqual(self.step(),1)
        self.assertEqual(f.u.mem_read(CTX+32,2),b'\x01\x01')

    def test_reference_trigger_error_keeps_actual_sample(self):
        f=self.f
        self.assertEqual(f.parse({'product':'MA03','sensor':{'opmode':0}}),0)
        f.stub('Delay_ms',lambda:setattr(f.bus,'now',f.bus.now+f.reg(0)))
        self.scan()
        del f.bus.devs[0x22]
        self.assertEqual(self.complete(),1)
        self.assertEqual(f.u.mem_read(CTX+32,2),b'\x01\x01')

    def test_actual_disconnect_still_invalidates_sample(self):
        del self.f.bus.devs[0x21]
        self.assertEqual(self.complete(),1)
        self.assertEqual(self.f.u.mem_read(CTX+32,1),b'\x00')
        self.assertEqual(self.f.u.mem_read(CTX+52,1),b'\x01')

    def test_stop_and_explicit_cancel_discard_inflight_sample(self):
        f=self.f
        self.assertEqual(self.step(),0)
        f.u.mem_write(f.sym['SENSOR_Run'],b'\x00')
        self.assertEqual(self.step(),2)
        self.assertEqual(f.u.mem_read(CTX+32,1),b'\x00')
        f.u.mem_write(f.sym['SENSOR_Run'],b'\x01')
        self.assertEqual(self.step(),0)
        sequence=struct.unpack('<I',f.u.mem_read(CTX+44,4))[0]
        f.call('Sensor_AcquisitionCancel',CTX)
        self.assertEqual(self.step(),0)
        self.assertNotEqual(struct.unpack('<I',f.u.mem_read(CTX+44,4))[0],sequence)

    def test_driver_without_ready_status_uses_conversion_deadline(self):
        f=self.f
        descriptor=CTX+256
        driver=bytearray(f.u.mem_read(f.sym['g_drv_ak09974c'],48))
        driver[4]=0  # 模拟没有 ready 的通用驱动，如 MLX90393
        struct.pack_into('<H',driver,8,20)
        struct.pack_into('<I',driver,20,0)
        struct.pack_into('<I',driver,40,0)
        f.u.mem_write(descriptor,bytes(driver))
        f.u.mem_write(f.sym['s_drv'],struct.pack('<I',descriptor))
        f.stub('ak_trigger',lambda:0)
        self.assertEqual(f.call('Sensor_AcquisitionPeriodMs'),50)
        before=f.bus.now
        self.assertEqual(self.step(),0)
        self.assertEqual(f.call('Sensor_AcquisitionWaitMs',CTX),20)
        self.assertEqual(self.complete(),1)
        self.assertAlmostEqual(f.bus.now-before,20)

    def test_fault_is_a_complete_invalid_sample(self):
        self.f.bus.now+=10
        self.actual.err=1
        self.assertEqual(self.complete(),1)
        self.assertEqual(self.f.u.mem_read(CTX+32,1),b'\x00')
        self.assertEqual(self.f.u.mem_read(CTX+52,1),b'\x02')

    def test_millisecond_deadline_survives_counter_wrap(self):
        f=self.f
        self.assertEqual(f.parse({'product':'MA03','sensor':{'opmode':0}}),0)
        f.stub('Delay_ms',lambda:setattr(f.bus,'now',f.bus.now+f.reg(0)))
        self.scan()
        f.bus.now=0xFFFFFFFE
        f.stub('plat_tick_ms',lambda:int(f.bus.now)&0xFFFFFFFF)
        self.assertEqual(self.step(),0)
        self.assertEqual(f.call('Sensor_AcquisitionWaitMs',CTX),3)
        self.assertEqual(self.complete(),1)
        self.assertEqual(f.u.mem_read(CTX+32,1),b'\x01')

    def test_late_task_cannot_extend_continuous_conversion_timeout(self):
        self.assertEqual(self.step(),0)
        self.f.bus.now+=101
        self.assertEqual(self.step(),1)
        self.assertEqual(self.f.u.mem_read(CTX+52,1),b'\x03')

    def test_rtos_releases_lock_during_wait_and_cancels_old_epoch(self):
        f=self.f
        f.stub('vTaskStartScheduler',lambda:0)
        f.stub('plat_sys_reset',lambda:0)
        f.call('rtos_main')
        self.assertEqual(f.parse({'product':'MA03','sensor':{'opmode':0}}),0)
        f.stub('Delay_ms',lambda:setattr(f.bus,'now',f.bus.now+f.reg(0)))
        self.scan()
        mutex=struct.unpack('<I',f.u.mem_read(f.sym['s_sensor_lock'],4))[0]
        events=[]
        from unicorn import UC_HOOK_CODE
        def track(u,address,size,data):
            if address==f.sym['xQueueSemaphoreTake'] and f.reg(0)==mutex:
                events.append('lock')
            if address==f.sym['xQueueGenericSend'] and f.reg(0)==mutex:
                events.append('unlock')
        f.u.hook_add(UC_HOOK_CODE,track)
        waits=[0]
        def wait():
            self.assertEqual(events[-1],'unlock')
            waits[0]+=1
            if waits[0]==1:
                # 模拟在转换等待期间应用新版本配置；原在途样本必须取消。
                f.u.mem_write(f.sym['s_epoch'],struct.pack('<I',2))
            f.bus.now+=f.reg(0)
            return 0
        f.stub('vTaskDelay',wait)
        class Finished(Exception):
            pass
        def period():
            self.assertEqual(events[-1],'unlock')
            raise Finished()
        f.stub('xTaskDelayUntil',period)
        before=sum(w==(0x3C,[1]) for w in self.actual.writes)
        with self.assertRaises(Finished): f.call('task_acquisition',0)
        self.assertEqual(waits[0],2)
        self.assertEqual(sum(w==(0x3C,[1]) for w in self.actual.writes)-before,2)
        queue=struct.unpack('<I',f.u.mem_read(f.sym['s_sample_queue'],4))[0]
        self.assertEqual(f.call('uxQueueMessagesWaiting',queue),1)
        self.assertEqual(f.call('xQueueReceive',queue,CTX,0),1)
        self.assertEqual(struct.unpack('<I',f.u.mem_read(CTX+56,4))[0],2)
        self.assertEqual(f.u.mem_read(CTX+32,1),b'\x01')


if __name__=='__main__':
    unittest.main(verbosity=2)
