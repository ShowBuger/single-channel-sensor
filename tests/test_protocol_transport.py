"""在 H7 模拟固件上验证接收切行、协议整帧与中断发送等待。"""
import json
import struct
import unittest

import test_ak09974c_firmware as fw

BUFFER=0x20011000


class ProtocolTransportTests(unittest.TestCase):
    def setUp(self):
        self.f=fw.Firmware()

    def receive(self,data):
        for byte in data:
            self.f.call('on_rx_byte',byte)

    def line(self):
        if not self.f.call('Serial_GetCommandFlag'):
            return None
        self.f.call('Serial_GetCommandBuffer')
        return self.f.string(self.f.reg(0))

    def test_burst_commands_crlf_and_incomplete_line(self):
        self.receive(b'ML FLAG\r\nML GETCFG\nML STA')
        self.assertEqual(self.line(),'ML FLAG')
        self.assertEqual(self.line(),'ML GETCFG')
        self.assertIsNone(self.line())
        self.receive(b'TUS\r')
        self.assertEqual(self.line(),'ML STATUS')

    def test_isr_cannot_overwrite_current_command(self):
        self.receive(b'ML FLAG\n')
        self.assertEqual(self.f.call('Serial_GetCommandFlag'),1)
        self.receive(b'ML STOP\n')
        self.f.call('Serial_GetCommandBuffer')
        self.assertEqual(self.f.string(self.f.reg(0)),'ML FLAG')
        self.assertEqual(self.line(),'ML STOP')

    def test_overlong_and_nul_lines_are_discarded_in_full(self):
        self.receive(b'ML STOP'+b' '*80+b'\nML FLAG\nabc\0ML STOP\nML STATUS\n')
        self.assertEqual(self.line(),'ML FLAG')
        self.assertEqual(self.line(),'ML STATUS')
        self.assertIsNone(self.line())
        self.f.call('Serial_GetRxStats',BUFFER,BUFFER+4)
        self.assertEqual(struct.unpack('<II',self.f.u.mem_read(BUFFER,8)),(0,2))

    def test_ring_overflow_never_executes_truncated_tail(self):
        self.receive(b'x'*1100)
        self.assertIsNone(self.line())
        self.receive(b'ML STOP\nML FLAG\n')
        # 丢失字节后的第一条残行保守丢弃，到换行后恢复同步。
        self.assertEqual(self.line(),'ML FLAG')
        self.assertIsNone(self.line())
        self.f.call('Serial_GetRxStats',BUFFER,BUFFER+4)
        dropped,lines=struct.unpack('<II',self.f.u.mem_read(BUFFER,8))
        self.assertEqual(dropped,76)
        self.assertGreaterEqual(lines,2)

    def test_no_argument_commands_require_exact_match(self):
        for cmd in ('ML STARTjunk','ML RESETjunk','ML GETCFGjunk'):
            self.assertIn('Unknown:',self.f.command(cmd))

    def initialize_transport(self):
        f=self.f
        f.stub('vTaskStartScheduler',lambda:0)
        f.stub('plat_sys_reset',lambda:0)
        f.call('rtos_main')
        f.call('Config_SetDefaults',f.sym['g_config'])
        f.call('CommandHandler_SetResponseCallback',f.sym['command_response']|1)

    def pop_reply(self):
        f=self.f
        queue=struct.unpack('<I',f.u.mem_read(f.sym['s_tx_queue'],4))[0]
        self.assertEqual(f.call('xQueueReceive',queue,BUFFER,0),1)
        return f.string(BUFFER+1)  # ARM 小枚举占一个字节

    def test_getcfg_is_one_complete_queue_frame(self):
        self.initialize_transport()
        self.assertEqual(self.f.command('ML GETCFG'),'')
        reply=self.pop_reply()
        self.assertTrue(reply.startswith('CFG_BEGIN\r\n'))
        self.assertTrue(reply.endswith('\r\nCFG_END\r\n'))
        cfg=json.loads(reply.split('\r\n')[1])
        self.assertEqual(cfg['product'],'MA03')
        self.assertEqual(cfg['sensor']['range'],0)
        self.assertEqual(cfg['algo']['rotation_disabled'],0)
        self.assertEqual(self.f.output,[])

    def test_import_replies_use_the_same_transmit_queue(self):
        self.initialize_transport()
        for cmd,reply in [('ML IMPORT_START 2','READY\r\n'),
                          ('ML IMPORT_DATA {}','ACK_2\r\n'),
                          ('ML IMPORT_CANCEL','IMPORT_CANCELLED\r\n')]:
            self.assertEqual(self.f.command(cmd),'')
            self.assertEqual(self.pop_reply(),reply)
        self.assertEqual(self.f.output,[])

    def test_oversized_config_frame_is_rejected_without_leaking_fragments(self):
        self.initialize_transport()
        for chunk in ('CFG_BEGIN\r\n','x'*1400,'tail\r\nCFG_END\r\n','OK\r\n'):
            self.f.u.mem_write(BUFFER,chunk.encode()+b'\0')
            self.f.call('command_response',BUFFER)
        self.assertEqual(self.pop_reply(),'Error: response frame too long\r\n')
        self.assertEqual(self.pop_reply(),'OK\r\n')

    def test_dma_uart_waits_for_completion_and_aborts_on_timeout(self):
        f=self.f
        f.stub('xTaskGetSchedulerState',lambda:2)
        f.stub('xTaskGetCurrentTaskHandle',lambda:0x20018000)
        calls=[]
        waits=[]
        notify_result=[1]
        f.u.mem_write(f.sym['s_uart_tx_dma'],struct.pack('<I',0x40020010))
        def start_dma():
            self.assertEqual(f.reg(1),f.sym['s_dma_tx'])
            self.assertGreaterEqual(f.reg(1),0x24000000)
            self.assertEqual(f.reg(1)%32,0)
            self.assertEqual(bytes(f.u.mem_read(f.reg(1),f.reg(2))),b'hello')
            calls.append('start')
            return 0
        f.stub('HAL_UART_Transmit_DMA',start_dma)
        f.stub('HAL_UART_AbortTransmit',lambda:calls.append('abort'))
        def notify():
            waits.append(f.reg(2))
            return notify_result[0] if f.reg(2) else 0
        f.stub('ulTaskGenericNotifyTake',notify)
        f.u.mem_write(BUFFER,b'hello\0')
        f.call('plat_uart_write',BUFFER,5)
        self.assertEqual(calls,['start'])
        self.assertEqual(waits,[0,100])
        self.assertEqual(f.call('plat_uart_tx_errors'),0)
        notify_result[0]=0
        f.call('plat_uart_write',BUFFER,5)
        self.assertEqual(calls,['start','start','abort'])
        self.assertEqual(f.call('plat_uart_tx_errors'),1)
        f.stub('HAL_UART_Transmit_DMA',lambda:2)  # HAL_BUSY 不能误判为已发送
        f.call('plat_uart_write',BUFFER,5)
        self.assertEqual(calls[-1],'abort')
        self.assertEqual(f.call('plat_uart_tx_errors'),2)

    def test_dma_splits_large_output_and_keeps_staging_buffer_until_complete(self):
        f=self.f
        f.stub('xTaskGetSchedulerState',lambda:2)
        f.stub('xTaskGetCurrentTaskHandle',lambda:0x20018000)
        f.u.mem_write(f.sym['s_uart_tx_dma'],struct.pack('<I',0x40020010))
        payload=bytes(i%251 for i in range(3000))
        f.u.mem_write(BUFFER,payload)
        sent=[]
        def start():
            sent.append(bytes(f.u.mem_read(f.reg(1),f.reg(2))))
            return 0
        f.stub('HAL_UART_Transmit_DMA',start)
        def completion():
            if not f.reg(2): return 0
            # 原始任务缓冲改变不会影响已启动的 DMA 缓冲。
            f.u.mem_write(BUFFER,b'Z'*1280)
            self.assertEqual(bytes(f.u.mem_read(f.sym['s_dma_tx'],len(sent[-1]))),sent[-1])
            return 1
        f.stub('ulTaskGenericNotifyTake',completion)
        f.call('plat_uart_write',BUFFER,len(payload))
        self.assertEqual([len(chunk) for chunk in sent],[1280,1280,440])
        self.assertEqual(b''.join(sent),payload)
        self.assertEqual(f.call('plat_uart_tx_errors'),0)

    def test_profile_counts_overruns_and_rebases_late_acquisition(self):
        self.initialize_transport()
        f=self.f
        f.u.mem_write(f.sym['SENSOR_Run'],b'\x01')
        f.stub('xTaskGetTickCount',lambda:int(f.bus.now))
        attempts=[0]
        def sample():
            attempts[0]+=1
            f.bus.now+=12 if attempts[0]==1 else 4
            return 1  # 完成一轮采集
        f.stub('Sensor_AcquisitionStep',sample)
        class Finished(Exception):
            pass
        delays=[0]
        def late():
            delays[0]+=1
            if delays[0]==2:
                # 上轮晚到后 wake 应重置到 12 ms，而非保持旧节拍 0。
                self.assertEqual(struct.unpack('<I',f.u.mem_read(f.reg(0),4))[0],12)
                raise Finished()
            return 0
        f.stub('xTaskDelayUntil',late)
        with self.assertRaises(Finished): f.call('task_acquisition',0)
        f.call('rtos_get_perf_status',BUFFER)
        acquired,last,maximum,overruns,_,_,_,_,late_wakes=struct.unpack('<9I',f.u.mem_read(BUFFER,36))
        self.assertEqual((acquired,last,maximum,overruns,late_wakes),(2,4000,12000,1,1))
        f.call('CommandHandler_SetResponseCallback',0)
        self.assertIn('acq_max_us=12000 overruns=1 late_wakes=1',f.command('ML PROF'))

    def test_uart_callback_notifies_only_the_active_writer(self):
        f=self.f
        waiter=0x20018000
        f.u.mem_write(f.sym['s_tx_waiter'],struct.pack('<I',waiter))
        notified=[]
        f.stub('vTaskGenericNotifyGiveFromISR',lambda:notified.append(f.reg(0)))
        f.call('HAL_UART_TxCpltCallback',f.sym['s_uart'])
        self.assertEqual(notified,[waiter])
        self.assertEqual(f.u.mem_read(f.sym['s_tx_waiter'],4),bytes(4))
        f.call('HAL_UART_TxCpltCallback',f.sym['s_uart'])
        self.assertEqual(notified,[waiter])


if __name__=='__main__':
    unittest.main(verbosity=2)
