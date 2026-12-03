"""Optional Edge/Playwright GUI verification. Uses a simulated serial endpoint, never hardware."""
import base64
import json
import os
import subprocess
import time
import unittest
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / 'tests/hw_reports'


class AlgorithmUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ARTIFACTS.mkdir(exist_ok=True)
        cls.server = subprocess.Popen([str(ROOT/'gui/web/FIELD.exe'), '--no-browser', '--port=0'],
                                      stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        cls.origin = cls.server.stdout.readline().decode().strip().split()[-1]
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(channel='msedge', headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.server.terminate()
        cls.server.wait(timeout=5)

    def test_demo_layout_and_controls(self):
        page=self.browser.new_page(viewport={'width':1440,'height':1100},device_scale_factor=1)
        errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        page.goto(self.origin+'/algorithm.html?demo=1')
        page.get_by_text('演示数据',exact=False).wait_for()
        self.assertTrue(page.locator('#calibrate').is_disabled())
        page.wait_for_function("() => document.getElementById('actual0').firstChild.textContent !== '—'")
        self.assertEqual(page.locator('.node').count(),10)
        page.get_by_role('switch',name='启用 S4 背景补偿',exact=True).uncheck()
        page.wait_for_function("() => document.getElementById('notice').textContent.includes('已关闭')")
        self.assertFalse(page.get_by_role('switch',name='启用 S4 背景补偿',exact=True).is_checked())
        page.get_by_role('switch',name='启用 S4 背景补偿',exact=True).check()
        page.wait_for_timeout(500)
        page.locator('#freeze').click()
        frozen=page.locator('#actual0').inner_text()
        page.wait_for_timeout(350)
        self.assertEqual(page.locator('#actual0').inner_text(),frozen)
        page.locator('#freeze').click()
        with page.expect_download() as downloaded:
            page.locator('#export').click()
        self.assertIn('demo',downloaded.value.suggested_filename)
        # Refill the demo window after switch-reset checks for visual inspection.
        page.locator('#demo').click();page.locator('#demo').click();page.wait_for_timeout(200)
        page.screenshot(path=str(ARTIFACTS/'algorithm-desktop.png'),full_page=True)
        page.set_viewport_size({'width':390,'height':844})
        page.wait_for_timeout(150)
        self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
        page.screenshot(path=str(ARTIFACTS/'algorithm-mobile.png'),full_page=True)
        self.assertEqual(errors,[])
        page.close()

    def test_device_protocol_and_persistent_node_switch(self):
        page=self.browser.new_page(viewport={'width':1280,'height':1000})
        page.on('pageerror',lambda error:print('Browser error:',error))
        pending=[];sent=[];state={'profile':1,'flags':255,'bypass':0,'calibrated':1,'trace':0,'running':1,'v2_only':1}
        seq=0
        calibration_due=None
        calibration_fail=False
        save_fail=False
        old_firmware=False
        persisted={'flags':255,'bypass':0}
        def endpoint(route):
            nonlocal seq,calibration_due
            op=route.request.url.split('/api/')[-1]
            result={}
            if op=='session':result={'token':'test','transport':'windows-serial'}
            elif op=='ports':result={'ports':['SIMULATED']}
            elif op=='connect':
                state.update(persisted)
                result={'connection':'fake'}
            elif op=='write':
                command=route.request.post_data_json['command'];sent.append(command)
                if command=='ML VERSION':pending.append('VERSION proto=2 fw=test board=sim sensors=sim')
                elif command=='ML NODES':pending.append('NODES '+' '.join(f'{k}={v}' for k,v in state.items()))
                elif command.startswith('ML TRACE '):
                    state['trace']=int(command[-1]);pending.append('TRACE '+command[-1])
                elif command.startswith('ML NODE '):
                    _,_,node,enabled=command.split();node=int(node);enabled=int(enabled)
                    bits={1:0,2:1,3:128,4:8,5:4,6:2,7:64,8:16,9:32}
                    if node==1:
                        if enabled:state['bypass'] &= ~(1<<node)
                        else:state['bypass'] |= 1<<node
                    elif enabled:state['flags'] |= bits[node]
                    else:state['flags'] &= ~bits[node]
                    if save_fail:pending.append('Error: node applied but Flash save failed')
                    elif old_firmware:pending.append(f'NODE s={node} enabled={enabled}')
                    else:
                        persisted.update(flags=state['flags'],bypass=state['bypass'])
                        pending.append(f'NODE s={node} enabled={enabled} saved=1')
                elif command=='ML STOP':state['running']=0;pending.append('Stopped')
                elif command=='ML START':state['running']=1;pending.append('Sensor started successfully')
                elif command=='ML CALIB':
                    state['calibrated']=0
                    calibration_due=time.monotonic()+.5
                result={'ok':True}
            elif op=='read':
                time.sleep(.03)
                if calibration_due is not None and time.monotonic()>=calibration_due:
                    state['calibrated']=0 if calibration_fail else 1
                    pending.append('Calibration FAIL' if calibration_fail else 'Calibration OK')
                    calibration_due=None
                if state['trace'] and state['running']:
                    seq+=1
                    for i in range(10):
                        bits=[0,0,1,128,8,4,2,64,16,32]
                        run=0 if state['bypass']&(1<<i) or (bits[i] and not state['flags']&bits[i]) else 1
                        pending.append(f'N seq={seq} t={seq*100000} p=1 s={i} run={run} valid=1 err=0 x={10+i} y=2 z=3 rx=4 ry=5 rz=6')
                data=('\r\n'.join(pending)+'\r\n').encode() if pending else b'';pending.clear()
                result={'connected':True,'data':base64.b64encode(data).decode()}
            route.fulfill(status=200,content_type='application/json',body=json.dumps(result))
        page.route('**/api/**',endpoint)
        page.goto(self.origin+'/algorithm.html')
        page.wait_for_function("() => document.querySelector('#port').value === 'SIMULATED'")
        self.assertTrue(page.locator('#calibrate').is_disabled())
        page.locator('#connect').click()
        page.wait_for_function("() => document.getElementById('actual0').firstChild.textContent === '14.000'")
        page.wait_for_function("() => !document.getElementById('sync').disabled")
        self.assertTrue(page.locator('#profile').is_disabled())
        self.assertTrue(page.locator('#profile option[value="0"]').evaluate('(e) => e.hidden && e.disabled'))
        page.get_by_role('switch',name='启用 S4 背景补偿',exact=True).uncheck()
        try:
            page.wait_for_function("() => document.getElementById('stageState').textContent === '节点已旁路'",timeout=6000)
        except Exception:
            print('UI diagnostic:',page.locator('#notice').inner_text(),page.locator('#stageState').inner_text(),sent,state)
            raise
        self.assertIn('已立即生效并保存到 Flash',page.locator('#notice').inner_text())
        self.assertFalse(persisted['flags']&8)
        page.locator('#connect').click()
        page.wait_for_function("() => document.getElementById('connect').textContent === '连接设备'")
        page.locator('#connect').click()
        page.wait_for_function("() => !document.getElementById('sync').disabled")
        self.assertFalse(page.get_by_role('switch',name='启用 S4 背景补偿',exact=True).is_checked())
        save_fail=True
        page.get_by_role('switch',name='启用 S5 低通滤波',exact=True).uncheck()
        page.wait_for_function("() => document.getElementById('notice').textContent.includes('Flash save failed')")
        self.assertTrue(persisted['flags']&4)
        self.assertFalse(page.get_by_role('switch',name='启用 S5 低通滤波',exact=True).is_checked())
        self.assertIn('error',page.locator('#notice').get_attribute('class'))
        save_fail=False
        page.get_by_role('switch',name='启用 S5 低通滤波',exact=True).check()
        page.wait_for_function("() => document.getElementById('notice').textContent.includes('已立即生效并保存到 Flash')")
        old_firmware=True
        page.get_by_role('switch',name='启用 S4 背景补偿',exact=True).check()
        page.wait_for_function("() => document.getElementById('notice').textContent.includes('设备未确认保存')")
        self.assertFalse(persisted['flags']&8)
        old_firmware=False
        page.locator('#stop').click();page.wait_for_function("() => document.getElementById('notice').textContent.includes('采集已停止')")
        self.assertTrue(page.locator('#calibrate').is_disabled())
        page.locator('#start').click();page.wait_for_function("() => document.getElementById('notice').textContent.includes('标定完成')")
        page.locator('#calibrate').click()
        page.wait_for_function("() => document.getElementById('calibrate').textContent === '标定中…'")
        self.assertTrue(page.locator('#calibrate').is_disabled())
        self.assertTrue(page.locator('#stop').is_disabled())
        page.wait_for_function("() => document.getElementById('notice').textContent.includes('重新标定完成')")
        self.assertEqual(sent.count('ML CALIB'),1)
        self.assertEqual(page.locator('#calibrate').inner_text(),'重新标定')
        self.assertTrue(page.locator('#calibrate').is_enabled())
        calibration_fail=True
        page.locator('#calibrate').click()
        page.wait_for_function("() => document.getElementById('notice').textContent.includes('重新标定未完成')")
        self.assertIn('Calibration FAIL',page.locator('#notice').inner_text())
        self.assertIn('error',page.locator('#notice').get_attribute('class'))
        self.assertTrue(page.locator('#calibrate').is_enabled())
        page.locator('#connect').click();page.wait_for_function("() => document.getElementById('connect').textContent === '连接设备'")
        self.assertTrue(page.locator('#calibrate').is_disabled())
        self.assertIn('ML NODE 4 0',sent);self.assertIn('ML TRACE 0',sent)
        self.assertFalse(any(c.startswith(('ML CHFLAG','ML SAVECFG','ML SET ')) for c in sent))
        page.close()


if __name__=='__main__':unittest.main(verbosity=2)
