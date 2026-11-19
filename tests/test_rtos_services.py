"""Exercise compiled H7 RTOS services with real FreeRTOS queues/event groups.

Use the single-precision Unicorn build described in README.md. Task switching
and wall time are controlled here; hardware watchdog reset still needs a board.
"""
import struct
import unittest

import test_ak09974c_firmware as fw

SCRATCH = 0x20010000


class TaskStopped(Exception):
    pass


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.f = fw.Firmware()
        self.feeds = 0
        self.f.stub('vTaskStartScheduler', lambda: 0)
        self.f.stub('plat_sys_reset', lambda: 0)
        self.f.stub('plat_wdt_feed', self.feed)
        # Create the actual tasks, heap objects, queues and log sink, without
        # switching CPU context. All nonblocking kernel operations remain real.
        self.f.call('rtos_main')
        self.f.stubs.pop(self.f.sym['Log_Print'])

    def feed(self):
        self.feeds += 1

    def word(self, symbol):
        return struct.unpack('<I', self.f.u.mem_read(self.f.sym[symbol], 4))[0]

    def status(self):
        self.f.call('rtos_get_service_status', SCRATCH + 2048)
        return struct.unpack('<9I', self.f.u.mem_read(SCRATCH + 2048, 36))

    def log(self, message='message'):
        self.f.u.mem_write(SCRATCH, b'TEST\0')
        self.f.u.mem_write(SCRATCH + 256, message.encode() + b'\0')
        self.f.call('Log_Print', 3, SCRATCH, SCRATCH + 256)

    def run_supervisor(self, windows):
        masks = iter(windows)

        def delay():
            try:
                mask = next(masks)
            except StopIteration:
                raise TaskStopped()
            self.f.u.mem_write(self.word('s_heartbeats'), struct.pack('<I', mask))
            self.assertEqual(self.f.reg(1), 500)
            return 1

        self.f.stub('xTaskDelayUntil', delay)
        with self.assertRaises(TaskStopped):
            self.f.call('task_supervisor', 0)

    def drain_logs(self):
        self.drain_task('task_log', 's_log_queue')

    def drain_task(self, task, queue):
        # Stop at the empty input instead of entering a blocking kernel wait.
        # Filled-queue receive and all forwarding operations execute unchanged.
        receive = self.f.sym['xQueueReceive']

        def wait_guard(u, address, size, data):
            if address == receive and self.f.reg(0) == self.word(queue):
                # uxMessagesWaiting is exposed through its public API outside
                # emulation; while running we count the known queued records.
                if not remaining[0]:
                    raise TaskStopped()
                remaining[0] -= 1

        remaining = [self.f.call('uxQueueMessagesWaiting', self.word(queue))]
        from unicorn import UC_HOOK_CODE
        handle = self.f.u.hook_add(UC_HOOK_CODE, wait_guard)
        try:
            with self.assertRaises(TaskStopped):
                self.f.call(task, 0)
        finally:
            self.f.u.hook_del(handle)

    def test_healthy_windows_feed_and_clear_heartbeat_bits(self):
        self.run_supervisor([31, 31, 31])
        self.assertEqual(self.feeds, 3)
        self.assertEqual(self.status()[:3], (31, 0, 3))
        bits = struct.unpack('<I', self.f.u.mem_read(self.word('s_heartbeats'), 4))[0]
        self.assertEqual(bits, 0)
        reply = self.f.command('ML STATUS')
        self.assertIn('SUP heartbeat=1F faults=00 feeds=3', reply)
        self.assertIn('LOG queued=0 drops=0 high_water=0', reply)
        self.assertIn('heap_min=', reply)

    def test_lock_wait_heartbeats_do_not_impersonate_the_owner(self):
        self.f.stub('xTaskGetCurrentTaskHandle', lambda: self.word('s_proc_task'))
        polls = [0]

        def locked():
            self.assertEqual(self.f.reg(1), 100)
            polls[0] += 1
            return int(polls[0] == 4)

        self.f.stub('xQueueSemaphoreTake', locked)
        self.f.call('sensor_lock')
        self.assertEqual(polls[0], 4)
        bits = struct.unpack('<I', self.f.u.mem_read(self.word('s_heartbeats'), 4))[0]
        self.assertEqual(bits, 2)  # ACQ/CMD owners remain unreported

    def test_each_missing_task_latches_fault_and_late_recovery_cannot_feed(self):
        for bit in (1, 2, 4, 8, 16):
            with self.subTest(bit=bit):
                self.setUp()
                self.run_supervisor([31, 31 ^ bit, 31])
                self.assertEqual(self.feeds, 1)
                self.assertEqual(self.status()[:3], (31, bit, 1))

    def test_legacy_feed_only_reports_calling_task_after_scheduler_start(self):
        self.f.stubs.pop(self.f.sym['IWDG_Feed'])
        self.f.stub('xTaskGetSchedulerState', lambda: 1)
        self.f.call('IWDG_Feed')
        self.assertEqual(self.feeds, 1)
        for state in (0, 2):  # suspended and running must never bypass T_SUP
            self.f.stub('xTaskGetSchedulerState', lambda: state)
            for index, name in enumerate(('acq', 'proc', 'cmd', 'tx', 'log')):
                self.f.stub('xTaskGetCurrentTaskHandle', lambda: self.word(f's_{name}_task'))
                self.f.call('IWDG_Feed')
                bits = struct.unpack('<I', self.f.u.mem_read(self.word('s_heartbeats'), 4))[0]
                self.assertTrue(bits & (1 << index))
        self.assertEqual(self.feeds, 1)

    def test_log_overflow_is_bounded_and_never_writes_uart(self):
        for _ in range(12):
            self.log()
        self.assertEqual(self.f.output, [])
        self.assertEqual(self.status()[3:6], (4, 8, 8))
        self.drain_logs()
        self.assertEqual(self.status()[3], 6)  # two more dropped at TX reserve
        self.assertEqual(self.f.call('uxQueueMessagesWaiting', self.word('s_tx_queue')), 6)
        # Command replies can still occupy the two reserved slots.
        self.f.u.mem_write(SCRATCH, b'OK\r\n\0')
        self.f.call('command_response', SCRATCH)
        self.f.call('command_response', SCRATCH)
        self.assertEqual(self.f.call('uxQueueMessagesWaiting', self.word('s_tx_queue')), 8)
        self.f.stub('vTaskDelay', lambda: 0)
        self.drain_task('task_transmit', 's_tx_queue')
        self.assertEqual(self.f.output, ['[I][TEST] message\r\n'] * 6 + ['OK\r\n'] * 2)

    def test_boot_logging_and_heap_budget(self):
        self.f.call('Log_SetSink', 0)
        self.log('boot')
        self.assertEqual(self.f.output, ['[I][TEST] boot\r\n'])
        self.assertGreater(self.status()[8], 4096)

    def test_long_calibration_reports_progress_without_feeding_watchdog(self):
        self.f.call('Config_SetDefaults', self.f.sym['g_config'])
        self.f.u.mem_write(self.f.sym['SENSOR_Run'], b'\x01')
        self.f.stubs.pop(self.f.sym['IWDG_Feed'])
        self.f.stub('xTaskGetSchedulerState', lambda: 2)
        self.f.stub('xTaskGetCurrentTaskHandle', lambda: self.word('s_acq_task'))
        calls = [0]

        def read():
            calls[0] += 1
            self.f.u.mem_write(self.f.sym['sensor_data'],
                              struct.pack('<4f4fB3x', 1, 2, 3, 25, 4, 5, 6, 25, 1))
            return 0

        self.f.stub('get_sensor_data', read)
        self.assertEqual(self.f.call('Sensor_CalibrateOwned'), 0)
        self.assertEqual(calls[0], 300)
        self.assertGreaterEqual(self.f.bus.now, 3000)
        bits = struct.unpack('<I', self.f.u.mem_read(self.word('s_heartbeats'), 4))[0]
        self.assertEqual(bits, 1)
        self.assertEqual(self.feeds, 0)

    def test_flash_erase_yields_reports_progress_and_bounds_stuck_hardware(self):
        self.f.u.mem_map(0x52000000, 0x10000)
        status_register = 0x52002110  # H743 FLASH->SR2, QW bit 2
        self.f.stub('HAL_FLASH_Unlock', lambda: 0)
        self.f.stub('HAL_FLASH_Lock', lambda: 0)
        self.f.stub('FLASH_Erase_Sector', lambda: self.f.u.mem_write(status_register, struct.pack('<I', 4)))
        self.f.stub('FLASH_WaitForLastOperation', lambda: 0)
        self.f.stub('HAL_FLASH_Program', lambda: 0)
        self.f.stubs.pop(self.f.sym['IWDG_Feed'])
        self.f.stub('xTaskGetSchedulerState', lambda: 2)
        self.f.stub('xTaskGetCurrentTaskHandle', lambda: self.word('s_cmd_task'))
        finish = [2000]

        def yield_tick():
            self.assertEqual(self.f.reg(0), 1)
            self.f.bus.now += 1
            if self.f.bus.now == finish[0]:
                self.f.u.mem_write(status_register, bytes(4))

        self.f.stub('vTaskDelay', yield_tick)
        self.f.u.mem_write(SCRATCH, bytes(32))
        self.assertEqual(self.f.call('plat_cfgstore_write', SCRATCH, 32, self.f.sym['IWDG_Feed'] | 1), 0)
        self.assertEqual(self.f.bus.now, 2000)
        finish[0] = -1
        self.assertEqual(self.f.call('plat_cfgstore_write', SCRATCH, 32, self.f.sym['IWDG_Feed'] | 1), 1)
        self.assertEqual(self.f.bus.now, 7000)
        self.assertEqual(self.feeds, 0)
        bits = struct.unpack('<I', self.f.u.mem_read(self.word('s_heartbeats'), 4))[0]
        self.assertEqual(bits, 4)

    def test_log_truncation_keeps_complete_line_and_level_filter(self):
        self.log('x' * 400)
        self.drain_logs()
        self.assertEqual(self.f.call('xQueueReceive', self.word('s_tx_queue'), SCRATCH + 1024, 0), 1)
        # The ARM build uses the smallest enum representation (one byte here).
        self.assertEqual(self.f.u.mem_read(SCRATCH + 1024, 1), b'\x02')
        line = self.f.string(SCRATCH + 1025)
        self.assertTrue(line.startswith('[I][TEST] '))
        self.assertTrue(line.endswith('\r\n'))
        self.assertEqual(len(line), 159)
        self.f.call('Log_SetLevel', 0)
        self.log('filtered')
        self.assertEqual(self.f.call('uxQueueMessagesWaiting', self.word('s_log_queue')), 0)

    def test_stopped_acquisition_does_not_block_processing_heartbeat(self):
        # Empty sample queues (ML STOP or calibration) are legitimate. Exercise
        # T_PROC's timeout path, with a kernel-wait stub advancing each poll.
        self.f.stub('xTaskGetCurrentTaskHandle', lambda: self.word('s_proc_task'))
        count = [0]

        def timeout():
            count[0] += 1
            self.assertEqual(self.f.reg(2), 100)
            if count[0] == 4:
                raise TaskStopped()
            return 0

        self.f.stub('xQueueReceive', timeout)
        with self.assertRaises(TaskStopped):
            self.f.call('task_processing', 0)
        bits = struct.unpack('<I', self.f.u.mem_read(self.word('s_heartbeats'), 4))[0]
        self.assertEqual(bits, 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
