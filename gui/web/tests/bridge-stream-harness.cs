using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO.Ports;
using System.Reflection;
using System.Text;
using System.Threading;

internal static class BridgeStreamHarness {
    static int Main(string[] args) {
        // 仅测试程序注入模拟字节，生产程序不增加虚拟串口接口。
        var type=typeof(FieldBridge);
        const BindingFlags flags=BindingFlags.Static|BindingFlags.NonPublic;
        var gate=type.GetField("Gate",flags).GetValue(null);
        var queue=(Queue<byte>)type.GetField("Received",flags).GetValue(null);
        var ready=(AutoResetEvent)type.GetField("DataReady",flags).GetValue(null);
        type.GetField("connection",flags).SetValue(null,"stream-test");
        type.GetField("serial",flags).SetValue(null,new SerialPort());
        new Thread(delegate() {
            int sequence=0;var clock=Stopwatch.StartNew();
            while(true) {
                // Windows 的休眠粒度可能为 15ms；按实际经过时间补齐 1000Hz 数据。
                int target=(int)clock.ElapsedMilliseconds+1;
                lock(gate) {
                    while(sequence<target) {
                        byte[] bytes=Encoding.ASCII.GetBytes("sensor0:"+(sequence++)+",2,3\n");
                        foreach(byte value in bytes)queue.Enqueue(value);
                    }
                }
                ready.Set();Thread.Sleep(1);
            }
        }) { IsBackground=true }.Start();
        return (int)type.GetMethod("Main",flags).Invoke(null,new object[]{args});
    }
}
