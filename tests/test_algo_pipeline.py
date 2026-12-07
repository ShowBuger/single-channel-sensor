"""Run portable S0-S9 code from the ARM image, independently of the sensor manager.

Uses the same H7 single-precision Unicorn build as test_legacy_golden.py.
No new golden samples are recorded. All expectations are physical/behavioural.
"""
import json
import math
import struct
import unittest

import test_ak09974c_firmware as fw
from unicorn.arm_const import (UC_ARM_REG_SP, UC_ARM_REG_LR, UC_ARM_REG_PC,
                               UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)

BASE = 0x20010000
IN, TIME, CC, PARAMS, STATE, OUT, TRACE = (BASE+x for x in (0, 64, 128, 256, 512, 4608, 4864))
V2_ONLY='v2_only' in fw.Firmware().command('ML VERSION')


class Pipeline:
    def __init__(self, profile=1, flags=0, rate=100):
        self.f, self.flags, self.rate, self.seq = fw.Firmware(), flags, rate, 0
        self.f.call('Algo_DefaultParams', PARAMS)
        self.f.u.mem_write(PARAMS+12, bytes([profile]))
        self.f.call('Algo_Reset', STATE)
        self.f.u.mem_write(CC, bytes(104))
        self.f.u.mem_write(CC+64, b'\x01')  # calibrated
        self.f.u.mem_write(CC+80, bytes([1,0,0,0,1,0,0,0,1])*2)
        self.f.u.mem_write(CC+98, struct.pack('<Hf', 3, 0.1))
        self.f.u.mem_write(CC+68, struct.pack('<3f', 1,1,1))
        self.f.u.mem_write(CC+32, struct.pack('<4f4f', 1,1,1,0, 1,1,1,0))

    def param(self, key, value):
        offsets = {'dead':0, 'stab':8, 'spike_k':32, 'stab_k':36,
                   'kx':40, 'ky':44, 'kz':48}
        self.f.u.mem_write(PARAMS+offsets[key], struct.pack('<f', value))

    def step(self, a=(0,0,0), r=(0,0,0), valid=1, actual_us=None,
             reference_us=None, error=0, triggered=1, reference_output=1, trace=False, bypass=0,
             reference_invalid=0):
        self.seq += 1
        t = actual_us if actual_us is not None else round(self.seq*1e6/self.rate)
        tr = reference_us if reference_us is not None else t
        self.f.u.mem_write(IN, struct.pack('<4f4fBB2x', *a,25,*r,25,valid,reference_invalid))
        self.f.u.mem_write(TIME, struct.pack('<IIIHBBB3x', t&0xFFFFFFFF,tr&0xFFFFFFFF,
                                           self.seq,self.rate,1,triggered,error))
        u = self.f.u
        stop = 0x0803FFF0
        sp = 0x2001F000
        u.reg_write(UC_ARM_REG_SP, sp)
        u.reg_write(UC_ARM_REG_LR, stop|1)
        for reg, v in zip((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3),
                          (IN,TIME,CC,PARAMS)):
            u.reg_write(reg,v)
        u.mem_write(sp,struct.pack('<6I', self.flags,reference_output,STATE,OUT,bypass,TRACE if trace else 0))
        # Algo_Process has eight arguments; extra zero is harmless stack space.
        u.emu_start(self.f.sym['Algo_ProcessTrace' if trace else 'Algo_Process']|1,stop,count=2_000_000)
        assert u.reg_read(UC_ARM_REG_PC)==stop
        b=bytes(u.mem_read(OUT,68))
        return b[32],struct.unpack_from('<3f',b),struct.unpack_from('<3f',b,16)


class AlgorithmTests(unittest.TestCase):
    def test_invalid_reference_bypasses_compensation_and_keeps_other_nodes(self):
        p=Pipeline(flags=1|8|16)
        p.f.u.mem_write(CC,struct.pack('<4f',1,2,3,0))
        p.f.u.mem_write(CC+68,struct.pack('<3f',2,3,4))
        valid,a,r=p.step((11,22,33),(math.nan,math.inf,-math.inf),
                         reference_invalid=1,trace=True)
        self.assertEqual((valid,a,r),(1,(20,60,120),(0,0,0)))
        self.assertEqual(p.f.floats(OUT+16,4),(0,0,0,0))
        executed=struct.unpack('<H',p.f.u.mem_read(TRACE+250,2))[0]
        self.assertFalse(executed & (1<<4))
        self.assertEqual(executed & ((1<<2)|(1<<8)),(1<<2)|(1<<8))
        self.assertEqual(p.step((math.nan,0,0),reference_invalid=1)[0],0)

    def test_invalid_reference_noise_is_excluded_and_recovery_resets_alignment(self):
        p=Pipeline(flags=2|8)
        p.param('dead',1)
        p.f.u.mem_write(CC+48,struct.pack('<3f',100,100,100))
        self.assertAlmostEqual(p.step((1.3,0,0),reference_invalid=1)[1][0],1.3)
        p=Pipeline(flags=8)
        p.step(r=(100,0,0),actual_us=11000,reference_us=10000)
        p.step((5,0,0),reference_invalid=1)
        self.assertEqual(p.step((5,0,0),(2,0,0),actual_us=32000,reference_us=30000)[1][0],3)

    @unittest.skipUnless(V2_ONLY,'MA03 build policy')
    def test_ma03_cannot_execute_legacy_even_with_unvalidated_parameters(self):
        p,q=Pipeline(profile=0,flags=255),Pipeline(profile=1,flags=255)
        for i in range(8):
            self.assertEqual(p.step((i,2,-3),(1,0,0),trace=True),q.step((i,2,-3),(1,0,0),trace=True))
        self.assertEqual(bytes(p.f.u.mem_read(TRACE+252,1)),b'\x01')
        self.assertEqual(struct.unpack('<H',p.f.u.mem_read(TRACE+248,2))[0],1023)

    def test_trace_does_not_change_outputs_in_either_profile(self):
        for profile in ((1,) if V2_ONLY else (0,1)):
            normal, traced = Pipeline(profile=profile, flags=255), Pipeline(profile=profile, flags=255)
            for i in range(20):
                a, r = (math.sin(i)*4, 2, -3), (i*.1, 1, -.5)
                self.assertEqual(normal.step(a, r), traced.step(a, r, trace=True))
            data=bytes(traced.f.u.mem_read(TRACE,256))
            present, executed=struct.unpack_from('<HH',data,248)
            self.assertEqual(present,1023 if profile else 1013)
            self.assertEqual(executed,present)
            self.assertEqual(data[253],1)

    def test_trace_records_real_stage_values_and_bypass(self):
        p=Pipeline(flags=8)
        _,a,_=p.step((10,20,30),(1,2,3),trace=True)
        self.assertEqual(a,(9,18,27) if V2_ONLY else (9,22,33))
        data=bytes(p.f.u.mem_read(TRACE,256))
        self.assertEqual(struct.unpack_from('<3f',data,0),(10,20,30))
        self.assertEqual(struct.unpack_from('<3f',data,4*12),a)
        self.assertTrue(struct.unpack_from('<H',data,250)[0] & (1<<4))
        _,a,_=p.step((10,20,30),(1,2,3),trace=True,bypass=1<<4)
        self.assertEqual(a,(10,20,30))
        self.assertFalse(struct.unpack('<H',p.f.u.mem_read(TRACE+250,2))[0] & (1<<4))

    def test_invalid_trace_never_replays_previous_valid_nodes(self):
        p=Pipeline(flags=4)
        p.step((10,20,30),trace=True)
        p.step((math.nan,0,0),trace=True)
        data=bytes(p.f.u.mem_read(TRACE,256))
        self.assertEqual(data[253:255],bytes([0,5]))
        self.assertEqual(struct.unpack_from('<HH',data,248),(0,0))

    def test_v2_background_gain_and_signs(self):
        p=Pipeline(flags=9)
        p.param('kx',2)
        valid,a,r=p.step((20,30,40),(3,4,5))
        self.assertEqual(valid,1)
        self.assertEqual(a,(14,26,35) if V2_ONLY else (14,34,45))
        self.assertEqual(r,(3,4,5))

    def test_time_alignment_uses_microseconds_and_reference_delta(self):
        p=Pipeline(flags=8)
        p.step((0,0,0),(1,0,0),actual_us=11000,reference_us=10000)
        _,a,_=p.step((5,0,0),(3,0,0),actual_us=22000,reference_us=20000)
        self.assertAlmostEqual(a[0],1.6,places=5)  # 5 - (3 + 2/10000*2000)

    def test_continuous_observation_does_not_invent_alignment(self):
        p=Pipeline(flags=8)
        p.step(r=(1,0,0),actual_us=11000,reference_us=10000,triggered=0)
        _,a,_=p.step((5,0,0),(3,0,0),actual_us=22000,reference_us=20000,triggered=0)
        self.assertEqual(a[0],2)

    def test_invalid_nan_and_faults_do_not_update_filter(self):
        p=Pipeline(flags=4)
        self.assertEqual(p.step((10,10,10))[1],(10,10,10))
        for a,error,valid in [((1000,0,0),0,0),((math.nan,0,0),0,1),((1000,0,0),2,1)]:
            self.assertEqual(p.step(a,error=error,valid=valid)[0],0)
        self.assertEqual(p.step((10,10,10))[1],(10,10,10))

    def test_mapping_overflow_is_not_emitted_as_valid_infinity(self):
        p=Pipeline(flags=16)
        p.f.u.mem_write(CC+68,struct.pack('<3f',1e38,1,1))
        self.assertEqual(p.step((100,0,0))[0],0)

    def test_unipolar_is_independent_of_mapping(self):
        p=Pipeline(flags=64)
        self.assertEqual(p.step((1,2,-3),r=(1,2,-4))[1:],((1,2,3),(1,2,-4)))
        self.assertEqual(p.step((1,2,3))[1][2],0)
        p=Pipeline(flags=16)
        self.assertEqual(p.step((1,2,-3))[1][2],-3)

    def test_hysteresis_uses_combined_compensation_noise(self):
        p=Pipeline(flags=2|8)
        p.param('dead',1)
        self.assertEqual(p.step((1.3,0,0))[1][0],0)  # threshold sqrt(2)
        self.assertAlmostEqual(p.step((1.5,0,0))[1][0],1.5)
        self.assertAlmostEqual(p.step((1.1,0,0))[1][0],1.1)
        self.assertEqual(p.step((.9,0,0))[1][0],0)

    def test_iir_time_constant_is_consistent_at_20_and_100_hz(self):
        results=[]
        for rate in (20,100):
            p=Pipeline(flags=4,rate=rate)
            p.step()
            for _ in range(rate):
                _,a,_=p.step((10,0,0))
            results.append(a[0])
        self.assertLess(abs(results[0]-results[1]),.1)
        self.assertGreater(min(results),9.8)

    def test_spike_rejects_two_points_then_accepts_real_step(self):
        p=Pipeline(flags=128)
        for _ in range(10): p.step()
        self.assertEqual(p.step((100,0,0))[1][0],0)
        self.assertEqual(p.step((100,0,0))[1][0],0)
        self.assertEqual(p.step()[1][0],0)
        for _ in range(3): _,a,_=p.step((100,0,0))
        self.assertEqual(a[0],100)
        self.assertEqual(p.step((100,7,0))[1][0],100)

    def test_spike_timeout_never_locks_on_ramp(self):
        p=Pipeline(flags=128)
        for _ in range(10): p.step()
        outputs=[p.step((i*50,0,0))[1][0] for i in range(1,36)]
        self.assertGreater(max(outputs),1000)

    def test_timestamp_wrap_is_safe(self):
        p=Pipeline(flags=8)
        p.step(r=(1,0,0),actual_us=0xFFFFF000,reference_us=0xFFFFF000)
        _,a,_=p.step((5,0,0),(2,0,0),actual_us=0x2000,reference_us=0x1000)
        self.assertAlmostEqual(a[0],2.5)

    def test_two_channel_states_are_independent(self):
        p,q=Pipeline(flags=4),Pipeline(flags=4)
        p.step((100,0,0))
        self.assertEqual(q.step((10,0,0))[1][0],10)

    def test_reference_debug_toggle_does_not_change_actual_filter_state(self):
        p,q=Pipeline(flags=4|8),Pipeline(flags=4|8)
        for i in range(40):
            a,r=(i,2*i,-i),(i*.1,0,0)
            self.assertEqual(p.step(a,r,reference_output=i%2)[1],q.step(a,r,reference_output=0)[1])

    def test_orientation_rotates_offsets_and_noise_with_samples(self):
        p=Pipeline(flags=1)
        p.f.u.mem_write(CC,struct.pack('<4f',10,20,30,0))
        p.f.u.mem_write(CC+32,struct.pack('<4f',1,2,3,0))
        p.f.u.mem_write(CC+80,struct.pack('<9b',0,1,0,1,0,0,0,0,-1))
        self.assertEqual(p.step((11,22,33))[1],(2,1,-3))
        self.assertEqual(struct.unpack('<3f',bytes(p.f.u.mem_read(OUT+52,12))),(2,1,3))

    def test_persisted_rotation_disable_applies_without_trace_or_runtime_bypass(self):
        p=Pipeline(flags=1)
        p.f.u.mem_write(PARAMS+13,b'\x01')
        p.f.u.mem_write(CC,struct.pack('<4f',10,20,30,0))
        p.f.u.mem_write(CC+80,struct.pack('<9b',0,1,0,1,0,0,0,0,-1))
        self.assertEqual(p.step((11,22,33))[1],(1,2,3))
        self.assertEqual(p.step((11,22,33),trace=True)[1],(1,2,3))
        self.assertFalse(struct.unpack('<H',p.f.u.mem_read(TRACE+250,2))[0] & (1<<1))

    @unittest.skipIf(V2_ONLY,'MA03 no longer contains legacy stages')
    def test_legacy_time_scaled_window(self):
        p=Pipeline(profile=0,flags=4,rate=100)
        for _ in range(50): p.step()
        self.assertAlmostEqual(p.step((50,0,0))[1][0],1)

    @unittest.skipIf(V2_ONLY,'MA03 no longer contains legacy windows')
    def test_timed_window_expires_old_samples_after_gap(self):
        p=Pipeline(profile=0,flags=4)
        p.step((100,0,0),actual_us=10000)
        self.assertEqual(p.step((10,0,0),actual_us=700000)[1][0],10)

    def test_stability_decay_matches_across_rates(self):
        values=[]
        for rate in (20,100):
            p=Pipeline(flags=32,rate=rate)
            p.param('stab',1)
            for _ in range(rate*2): _,a,_=p.step((.1,0,0))
            values.append(a[0])
        self.assertLess(abs(values[0]-values[1]),.003)
        self.assertLess(max(values),.04)

    def test_stationary_noise_above_absolute_tolerance_reaches_exact_zero(self):
        p=Pipeline(flags=32)
        for i in range(700):
            _,a,_=p.step((1+.2*math.sin(i),-.8+.1*math.cos(i),.5))
        self.assertEqual(a,(0,0,0))
        # Large real signals must immediately release the zeroed axis.
        self.assertEqual(p.step((10,0,0))[1],(10,0,0))

    def test_stationary_axes_zero_independently_of_loaded_axis(self):
        p=Pipeline(flags=32)
        for i in range(700):
            _,a,_=p.step((20+math.sin(i),1,.5))
        self.assertEqual(a[1:],(0,0))
        self.assertGreater(a[0],18)

    def test_stationary_zero_hysteresis_does_not_restart_on_small_excursion(self):
        p=Pipeline(flags=32)
        for i in range(700):
            # sigma=1: enter at 3; after dwell, 3.5 remains in the exit band.
            _,a,_=p.step((3.5 if i>150 and i%20==0 else 1,0,0))
        self.assertEqual(a,(0,0,0))

    def test_zero_noise_calibration_uses_absolute_tolerance(self):
        p=Pipeline(flags=32)
        p.f.u.mem_write(CC+32,bytes(32))
        for _ in range(700): _,a,_=p.step((.05,0,0))
        self.assertEqual(a,(0,0,0))

    def test_invalid_sample_requires_new_zero_dwell(self):
        p=Pipeline(flags=32)
        for _ in range(700): p.step((1,0,0))
        self.assertEqual(p.step((1,0,0))[1],(0,0,0))
        p.step(valid=0)
        self.assertEqual(p.step((1,0,0))[1],(1,0,0))


class FirmwareIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(V2_ONLY,'MA03 coordinate policy')
    def test_ma03_rotation_aligns_common_field_before_subtraction(self):
        f=fw.Firmware()
        f.call('Config_SetDefaults',f.sym['g_config'])
        self.assertIn('SET algo.flag=0x09',f.command('ML SET algo.flag 0x09'))
        self.assertIn('TRACE 1',f.command('ML TRACE 1'))
        cc=f.sym['sensor_calibration']
        # Nonzero raw offsets verify that the reference bias rotates as well.
        f.u.mem_write(cc,struct.pack('<4f4f',10,20,30,25,100,200,300,25))
        f.u.mem_write(cc+64,b'\x01')
        f.u.mem_write(f.sym['sensor_data'],struct.pack('<4f4fB3x',
                      13,24,35,25,97,204,295,25,1))
        f.call('data_process')
        result=f.floats(f.sym['processed_sensor_data'],3)
        self.assertEqual(result,(0,0,0))
        self.assertEqual(f.call('Sensor_TakeTrace',TRACE),1)
        data=bytes(f.u.mem_read(TRACE,256))
        self.assertEqual(struct.unpack_from('<3f',data,120+12),(-97,204,-295))
        self.assertEqual(struct.unpack_from('<3f',data,120+24),(3,4,5))
        for axis in ('kx','ky','kz'):
            self.assertIn('Error:',f.command('ML SET algo.'+axis+' -1'))
            self.assertIn('SET algo.'+axis+'=0.5',f.command('ML SET algo.'+axis+' 0.5'))
        self.assertEqual(f.parse({'product':'MA03','algo':{'ky':-1}}),0)
        self.assertNotEqual(f.call('Config_Validate',f.sym['g_config']),0)

    @unittest.skipUnless(V2_ONLY,'MA03 build policy')
    def test_ma03_rejects_legacy_commands_and_config_import_without_mutating_state(self):
        f=self.f
        original=bytes(f.u.mem_read(f.sym['g_config'],96))
        self.assertIn('v2_only',f.command('ML VERSION'))
        for value in ('0','legacy'):
            self.assertIn('Error:',f.command('ML SET algo.profile '+value))
            self.assertEqual(bytes(f.u.mem_read(f.sym['g_config'],96)),original)
            self.assertNotEqual(f.parse({'product':'MA03','algo':{'profile':value}}),0)
        f.u.mem_write(f.sym['g_config']+52,b'\x00')
        self.assertNotEqual(f.call('Config_Validate',f.sym['g_config']),0)

    @unittest.skipUnless(V2_ONLY,'MA03 build policy')
    def test_schema6_legacy_migration_preserves_configuration_and_does_not_write_flash(self):
        f=self.f
        record=bytearray(f.u.mem_read(f.sym['g_config'],96))
        record[52]=0
        struct.pack_into('<f',record,80,1.75)  # Kx
        struct.pack_into('<2f',record,84,-2.5,-0.75)
        record[2]=0x3B
        struct.pack_into('<I',record,92,sum(record[:92]))
        flash=0x081E0000
        f.u.mem_map(flash,0x20000)
        payload=struct.pack('<I',0x52454C57)+record
        f.u.mem_write(flash,payload)
        f.stub('plat_cfgstore_ptr',lambda:flash)
        self.assertEqual(f.call('Config_Load',f.sym['g_config']),0)
        loaded=bytes(f.u.mem_read(f.sym['g_config'],96))
        self.assertEqual(loaded[52],1)
        self.assertEqual(loaded[2],0x3B)
        self.assertEqual(struct.unpack_from('<f',loaded,80)[0],1.75)
        self.assertEqual(struct.unpack_from('<2f',loaded,84),(2.5,0.75))
        self.assertEqual(bytes(f.u.mem_read(flash,100)),payload)
        self.assertEqual(f.call('Config_Validate',f.sym['g_config']),0)

    def test_calibration_uses_300_valid_samples_without_counter_wrap(self):
        f=self.f
        f.u.mem_write(f.sym['SENSOR_Run'],b'\x01')
        attempts=0
        def acquire():
            nonlocal attempts
            attempts+=1
            if attempts in (25,125,225): return 1
            index=attempts-sum(attempts>=x for x in (25,125,225))
            a=(1000+index,-2000+2*index,3000-index)
            r=(100+index,200-index,300+3*index)
            f.u.mem_write(f.sym['sensor_data'],struct.pack('<4f4fB3x',*a,25,*r,25,1))
            return 0
        f.stub('get_sensor_data',acquire)
        self.assertEqual(f.call('Sensor_CalibrateOwned'),0)
        self.assertEqual(attempts,303)
        result=bytes(f.u.mem_read(f.sym['sensor_calibration'],68))
        for actual,expected in zip(struct.unpack_from('<3f',result),(1150.5,-1699,2849.5)):
            self.assertAlmostEqual(actual,expected,places=3)
        self.assertEqual(result[64],1)
        self.assertAlmostEqual(struct.unpack_from('<f',result,32)[0],math.sqrt(7525),places=3)

    def setUp(self):
        self.f=fw.Firmware()
        self.f.call('Config_SetDefaults',self.f.sym['g_config'])
        self.f.call('AlgoParams_Load',self.f.sym['g_config'])

    def test_node_commands_persist_enable_and_disable_and_protect_mandatory_stages(self):
        f=self.f
        flash=0x081E0000
        f.u.mem_map(flash,0x20000)
        writes=[]
        def save():
            payload=bytes(f.u.mem_read(f.reg(0),f.reg(1)))
            writes.append(payload)
            f.u.mem_write(flash,payload)
        f.stub('plat_cfgstore_ptr',lambda:flash)
        f.stub('plat_cfgstore_write',save)
        original=bytes(f.u.mem_read(f.sym['g_config'],96))
        self.assertIn('trace=0',f.command('ML NODES'))
        self.assertIn('Error:',f.command('ML NODE 0 0'))
        self.assertIn('Error:',f.command('ML NODE 999 0'))
        self.assertEqual(writes,[])
        self.assertEqual(bytes(f.u.mem_read(f.sym['g_config'],96)),original)
        if not V2_ONLY:
            self.assertIn('Error:',f.command('ML NODE 3 1'))
        for node,bit in ((2,1),(3,128),(4,8),(5,4),(6,2),(7,64),(8,16),(9,32)):
            if node==3 and not V2_ONLY:continue
            for enabled in (1,0):
                self.assertIn(f'NODE s={node} enabled={enabled} saved=1',f.command(f'ML NODE {node} {enabled}'))
                self.assertEqual(bool(f.config()[2]&bit),bool(enabled))
                self.assertEqual(bool(writes[-1][6]&bit),bool(enabled))
                self.assertEqual(f.call('Config_Load',f.sym['g_config']),0)
                self.assertEqual(bool(f.config()[2]&bit),bool(enabled))
                f.call('AlgoParams_Load',f.sym['g_config'])
                f.u.mem_write(f.sym['FLAG_RES'],f.config()[2:3])
                self.assertIn('bypass=0',f.command('ML NODES'))
        if V2_ONLY:
            for enabled in (0,1):
                self.assertIn(f'NODE s=1 enabled={enabled} saved=1',f.command(f'ML NODE 1 {enabled}'))
                self.assertEqual(writes[-1][57],1-enabled)
                self.assertEqual(f.call('Config_Load',f.sym['g_config']),0)
                f.call('AlgoParams_Load',f.sym['g_config'])
                self.assertIn(f'bypass={2 if not enabled else 0}',f.command('ML NODES'))
                cfg=json.loads(f.command('ML GETCFG').split('CFG_BEGIN\r\n')[1].split('\r\nCFG_END')[0])
                self.assertEqual(cfg['algo']['rotation_disabled'],1-enabled)
        count=len(writes)
        self.assertIn('TRACE 1',f.command('ML TRACE 1'))
        self.assertIn('trace=1',f.command('ML NODES'))
        self.assertIn('Error:',f.command('ML TRACE 2'))
        self.assertIn('TRACE 0',f.command('ML TRACE 0'))
        self.assertEqual(len(writes),count)

    def test_node_save_failure_reports_unsaved_live_state(self):
        f=self.f
        f.stub('plat_cfgstore_write',lambda:1)
        reply=f.command('ML NODE 5 1')
        self.assertIn('Error: node applied but Flash save failed',reply)
        self.assertNotIn('saved=1',reply)
        self.assertTrue(f.config()[2]&4)
        self.assertTrue(f.u.mem_read(f.sym['FLAG_RES'],1)[0]&4)
        self.assertEqual(f.parse({'algo':{'rotation_disabled':1}}),0)
        self.assertNotEqual(f.parse({'algo':{'rotation_disabled':2}}),0)

    def test_schema5_migration_preserves_parameters_and_selects_supported_profile(self):
        f=self.f
        old=bytearray(f.u.mem_read(f.sym['g_config'],52))
        old[0]=5; old[2]=0x3B
        struct.pack_into('<f',old,16,1.25)
        flash=0x081E0000
        f.u.mem_map(flash,0x20000)
        f.u.mem_write(flash,struct.pack('<I',0x52454C57)+old+struct.pack('<I',sum(old)))
        f.stub('plat_cfgstore_ptr',lambda:flash)
        self.assertEqual(f.call('Config_Load',f.sym['g_config']),0)
        result=bytes(f.u.mem_read(f.sym['g_config'],96))
        self.assertEqual(result[:3],bytes([6,2,0x3B]))
        self.assertEqual(struct.unpack_from('<f',result,16)[0],1.25)
        self.assertEqual(result[52],1 if V2_ONLY else 0)
        self.assertEqual(struct.unpack_from('<H',result,54)[0],500)
        self.assertEqual(f.call('Config_Validate',f.sym['g_config']),0)
        # Corrupt old payload must never be treated as a successful migration.
        f.u.mem_write(flash+4+16,b'\xFE')
        self.assertEqual(f.call('Config_Load',f.sym['g_config']),1)

    def test_schema6_roundtrip_and_corrupt_extension(self):
        f=self.f
        self.assertIn('SET algo.profile=v2',f.command('ML SET algo.profile v2'))
        self.assertIn('SET algo.kx=1.25',f.command('ML SET algo.kx 1.25'))
        flash=0x081E0000
        f.u.mem_map(flash,0x20000)
        f.stub('plat_cfgstore_ptr',lambda:flash)
        f.stub('plat_cfgstore_write',lambda:f.u.mem_write(flash,bytes(f.u.mem_read(f.reg(0),f.reg(1)))))
        self.assertEqual(f.call('Config_Save',f.sym['g_config']),0)
        self.assertEqual(f.call('Config_Load',f.sym['g_config']),0)
        self.assertEqual(bytes(f.u.mem_read(f.sym['g_config']+52,1)),b'\x01')
        f.u.mem_write(flash+4+52,b'\x00')
        self.assertEqual(f.call('Config_Load',f.sym['g_config']),1)

    def test_profile_and_bounds_validation_and_getcfg(self):
        f=self.f
        for command in ['ML SET algo.profile v2','ML SET algo.window_ms 250','ML SET algo.kx 1.25']:
            self.assertIn('SET ',f.command(command))
        for command in ['ML SET algo.profile unknown','ML SET algo.window_ms 501',
                        'ML SET algo.tau_lp_ms 0','ML SET algo.spike_k nan',
                        'ML SET algo.kx 101','ML SET algo.spike_hold_ms 1']:
            self.assertIn('Error:',f.command(command))
        text=f.command('ML GETCFG')
        cfg=json.loads(text.split('CFG_BEGIN\r\n')[1].split('\r\nCFG_END')[0])
        self.assertEqual(cfg['algo']['profile'],1)
        self.assertEqual(cfg['algo']['window_ms'],250)
        self.assertEqual(cfg['algo']['kx'],1.25)
        self.assertLess(len(json.dumps(cfg)),1023)

    def test_reference_output_requires_v2_wire_format(self):
        f=self.f
        self.assertIn('required',f.command('ML REFOUT 1'))
        self.assertEqual(f.command('ML FORMAT v2'),'FORMAT v2\r\n')
        self.assertEqual(f.command('ML REFOUT 1'),'REFOUT 1\r\n')
        self.assertEqual(f.command('ML FORMAT legacy'),'FORMAT legacy\r\n')

    def test_timed_calibration_metadata_and_quality_rejection(self):
        f=self.f
        f.bus.devs={0x21:fw.FakeAK(f.bus,(100,-200,300)),0x22:fw.FakeAK(f.bus,(10,20,-30))}
        self.assertIn('SET ',f.command('ML SET algo.profile v2'))
        self.assertEqual(f.call('sensor_start'),0)
        status=f.command('ML STATUS')
        self.assertIn('calibrated=1',status)
        self.assertIn('CALIB version=1 samples=300 attempts=300' if V2_ONLY else 'CALIB version=1 samples=100 attempts=100',status)
        self.assertIn('temp_valid=0',status)
        for got, raw in zip(f.floats(f.sym['sensor_calibration'],3),(100,-200,300)):
            self.assertAlmostEqual(got,raw*1.1,places=3)
        record=bytes(f.u.mem_read(f.sym['sensor_calibration'],68))
        meta=bytes(f.u.mem_read(f.sym['sensor_calibration_metadata'],32))
        checksum=2166136261
        for x in record+meta[:28]: checksum=((checksum^x)*16777619)&0xFFFFFFFF
        self.assertEqual(checksum,struct.unpack_from('<I',meta,28)[0])
        f.bus.devs[0x21].err=1
        self.assertEqual(f.call('Sensor_CalibrateOwned'),1)
        self.assertEqual(bytes(f.u.mem_read(f.sym['sensor_calibration']+64,1)),b'\x00')

    def test_calibration_requires_at_least_90_percent_valid_samples(self):
        f=self.f
        f.command('ML SET algo.profile v2')
        f.u.mem_write(f.sym['SENSOR_Run'],b'\x01')
        for failures,expected in ([(33,0),(34,1)] if V2_ONLY else [(10,0),(11,1)]):
            calls=[0]
            def read():
                calls[0]+=1
                valid=calls[0]>failures
                f.u.mem_write(f.sym['sensor_data'],struct.pack('<4f4fB3x',1,2,3,25,4,5,6,25,valid))
                return 0 if valid else 1
            f.stub('get_sensor_data',read)
            self.assertEqual(f.call('Sensor_CalibrateOwned'),expected)
            self.assertEqual(calls[0],min(300+failures,334) if V2_ONLY else 100)

    def test_wire_format_exports_invalid_samples_and_reference_fields(self):
        f=self.f
        f.command('ML FORMAT v2');f.command('ML REFOUT 1')
        addr=f.sym['sensor_data']
        f.u.mem_write(addr,struct.pack('<4f4fB3x',1,2,3,25,4,5,-6,25,1))
        f.call('data_process')
        f.call('format_processed_sensor_data',0,BASE,384)
        line=f.string(BASE)
        self.assertIn('valid=1',line)
        self.assertIn('rx=-4' if V2_ONLY else 'rx=4',line)
        self.assertIn('rrz=6' if V2_ONLY else 'rrz=-6',line)
        self.assertNotIn(' T=',line)  # AK09974C has no measured temperature
        f.u.mem_write(addr+32,b'\x00');f.call('data_process')
        f.call('format_processed_sensor_data',0,BASE,384)
        self.assertIn('valid=0',f.string(BASE))
        f.command('ML FORMAT legacy')
        self.assertEqual(f.call('format_processed_sensor_data',0,BASE,384),0)


if __name__=='__main__':
    unittest.main(verbosity=2)
