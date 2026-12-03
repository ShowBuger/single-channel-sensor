const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const C=require('../core.js');

function transport(read,write=async()=>({ok:true,json:async()=>({ok:true})}),signals=AbortSignal){
  const requests=[];
  const context=vm.createContext({ReadableStream,WritableStream,AbortController,AbortSignal:signals,TextEncoder,TextDecoder,Uint8Array,atob,setTimeout,clearTimeout,
    fetch:async(url,options)=>{
      requests.push({url,options});
      if(url==='/api/connect')return {ok:true,json:async()=>({connection:'session'})};
      if(url==='/api/disconnect')return {ok:true,json:async()=>({ok:true})};
      if(url==='/api/write')return write(options);
      return read(options,requests);
    }});
  vm.runInContext(fs.readFileSync(require.resolve('../bridge-client.js'),'utf8'),context);
  const api=new context.LocalSerialApi();api.token='test';api.selected='COM9';
  return {api,requests};
}
function waiting(signal){return new Promise((resolve,reject)=>{if(signal.aborted)reject(signal.reason);else signal.addEventListener('abort',()=>reject(signal.reason),{once:true});});}

test('temporary fetch failure keeps the serial session and retries the same batch without duplicate samples',async()=>{
  let reads=0;
  const {api,requests}=transport(async options=>{
    reads++;
    if(reads===1)throw new TypeError('Failed to fetch');
    if(reads===2)return {ok:true,json:async()=>({data:btoa('sensor0:1,2,3\n'),connected:true})};
    return waiting(options.signal);
  });
  const client=new C.SerialClient(api,{settleMs:0});const samples=[];client.on('sample',v=>samples.push(v));
  try{
    await client.connect();
    await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error('没有恢复读取')),1500);client.on('sample',()=>{clearTimeout(timer);resolve();});});
    assert.equal(client.connected,true);assert.deepEqual(samples,[[1,2,3]]);
    assert.deepEqual(requests.filter(r=>r.url==='/api/read').map(r=>r.options.headers['X-Field-Read']),['1','1','2']);
  }finally{await client.disconnect();}
});

test('server rejection is fatal and is never retried',async()=>{
  const {api,requests}=transport(async()=>({ok:false,json:async()=>({error:'串口会话已改变，请重新连接。'})}));
  const port=await api.requestPort();await port.open({baudRate:921600});
  await assert.rejects(port.readable.getReader().read(),/会话已改变/);
  assert.equal(requests.filter(r=>r.url==='/api/read').length,1);await port.close();
});

test('a timeout while receiving the HTTP body retries the same batch',async()=>{
  let reads=0;
  const {api,requests}=transport(async options=>{
    if(++reads===1)return {ok:true,json:()=>waiting(options.signal).catch(()=>{throw new DOMException('Body aborted','AbortError');})};
    return {ok:true,json:async()=>({data:btoa('sensor0:4,5,6\n'),connected:true})};
  },undefined,{any:AbortSignal.any,timeout:()=>AbortSignal.timeout(5)});
  const port=await api.requestPort();await port.open({baudRate:921600});
  const reader=port.readable.getReader();
  try{const value=await reader.read();assert.equal(new TextDecoder().decode(value.value),'sensor0:4,5,6\n');}
  finally{await reader.cancel();reader.releaseLock();await port.close();}
  assert.deepEqual(requests.filter(r=>r.url==='/api/read').slice(0,2).map(r=>r.options.headers['X-Field-Read']),['1','1']);
});

test('persistent fetch failure has a bounded number of retries',async()=>{
  const {api,requests}=transport(async()=>{throw new TypeError('Failed to fetch');});
  const port=await api.requestPort();await port.open({baudRate:921600});
  await assert.rejects(port.readable.getReader().read(),/Failed to fetch/);
  assert.equal(requests.filter(r=>r.url==='/api/read').length,4);await port.close();
});

test('disconnect cancels retry backoff and does not reconnect or resend commands',async()=>{
  const {api,requests}=transport(async()=>{throw new TypeError('Failed to fetch');});
  const port=await api.requestPort();await port.open({baudRate:921600});
  await new Promise(resolve=>setTimeout(resolve,20));await port.close();
  assert.equal(requests.filter(r=>r.url==='/api/read').length,1);
  assert.equal(requests.filter(r=>r.url==='/api/connect').length,1);
});

test('failed writes are never retried automatically',async()=>{
  const {api,requests}=transport(options=>waiting(options.signal),async()=>{throw new TypeError('Failed to fetch');});
  const port=await api.requestPort();await port.open({baudRate:921600});
  const writer=port.writable.getWriter();
  await assert.rejects(writer.write(new TextEncoder().encode('ML START\n')),/Failed to fetch/);
  writer.releaseLock();assert.equal(requests.filter(r=>r.url==='/api/write').length,1);await port.close();
});
