const {test}=require('node:test');
const assert=require('node:assert/strict');
const {spawn,execFileSync}=require('node:child_process');
const http=require('node:http');
const fs=require('node:fs');
const path=require('node:path');

test('continuous serial batches reuse one TCP connection and retry without losing bytes',
  {skip:process.platform!=='win32',timeout:100000},async()=>{
  const root=path.resolve(__dirname,'..'),build=path.join(root,'bridge/build/stream-test');fs.mkdirSync(build,{recursive:true});
  const exe=path.join(build,'stream-test.exe');
  const compiler=path.join(process.env.WINDIR,'Microsoft.NET/Framework64/v4.0.30319/csc.exe');
  execFileSync(compiler,['/nologo','/target:exe','/main:BridgeStreamHarness','/reference:System.Web.Extensions.dll','/out:'+exe,
    path.join(root,'bridge/Server.cs'),path.join(__dirname,'bridge-stream-harness.cs')],{windowsHide:true});
  fs.copyFileSync(path.join(root,'index.html'),path.join(build,'index.html'));
  const server=spawn(exe,['--no-browser','--port=0'],{windowsHide:true});
  const agent=new http.Agent({keepAlive:true,maxSockets:1});const sockets=new Set();
  try{
    const origin=await new Promise((resolve,reject)=>{server.stdout.on('data',b=>{const m=b.toString().match(/http:\/\/127\.0\.0\.1:\d+/);if(m)resolve(m[0]);});server.on('error',reject);server.on('exit',code=>reject(Error('测试服务退出 '+code)));});
    function request(route,headers={},method='GET',body=''){
      return new Promise((resolve,reject)=>{
        const req=http.request(origin+route,{agent,method,headers:{...headers,...(body?{'Content-Length':Buffer.byteLength(body)}:{})}},res=>{
          let text='';res.setEncoding('utf8');res.on('data',b=>text+=b);res.on('end',()=>resolve({status:res.statusCode,headers:res.headers,data:JSON.parse(text)}));res.on('error',reject);
        });
        req.on('socket',socket=>{sockets.add(socket);});req.on('error',reject);req.end(body);
      });
    }
    const session=await request('/api/session');assert.equal(session.headers.connection,'keep-alive');
    const headers={'X-Field-Key':session.data.token,'X-Field-Connection':'stream-test'};
    const first=await request('/api/read',{...headers,'X-Field-Read':'1'});assert.equal(first.data.connected,true);
    const replay=await request('/api/read',{...headers,'X-Field-Read':'1'});assert.deepEqual(replay.data,first.data);
    assert.equal((await request('/api/read',{...headers,'X-Field-Read':'3'})).status,400);
    assert.equal((await request('/api/read',{...headers,'X-Field-Connection':'old-session','X-Field-Read':'2'})).status,400);
    let expected=0,samples=0,pending='';
    function accept(data){
      pending+=Buffer.from(data.data,'base64').toString();const lines=pending.split('\n');pending=lines.pop();
      for(const line of lines){assert.equal(line,`sensor0:${expected++},2,3`);samples++;}
    }
    accept(first.data);
    const duration=Number(process.env.FIELD_STREAM_TEST_MS||70000),start=Date.now();let requests=0,sequence=2;
    while(Date.now()-start<duration){
      const reply=await request('/api/read',{...headers,'X-Field-Read':String(sequence++)});
      assert.equal(reply.status,200);assert.equal(reply.data.connected,true);accept(reply.data);requests++;
    }
    assert.equal(sockets.size,1,'持续采集必须复用同一个 TCP 连接');
    assert(requests<duration/15,'小包应合并后返回');assert(samples>=duration*.9,'模拟数据流应达到约 1000Hz');
    // POST 请求体之后继续 GET，确认连接复用不会让解析错位。
    assert.equal((await request('/api/write',headers,'POST',JSON.stringify({command:'invalid'}))).status,400);
    assert.equal((await request('/api/ports',headers)).status,200);
    const closed=await request('/api/ports',{...headers,Connection:'close'});assert.equal(closed.headers.connection,'close');
    console.log(`持续 ${Date.now()-start}ms：${samples} 个连续样本，${requests} 次读取，${sockets.size} 个 TCP 连接，无丢失或重复。`);
  }finally{agent.destroy();server.kill();}
});
