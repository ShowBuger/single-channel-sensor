# 测试文件

MA03 自 1.3.0 起仅编入 v2。算法测试自动跳过两个已移除的 legacy 窗口用例，
黄金回放明确跳过；原黄金文件保留为历史档案。双档合成比较需使用历史提交 `2597b35`，
当前构建会拒绝生成比较报告。MA03 新增覆盖默认 v2、旧配置迁移、拒绝 legacy 命令/导入、
底层强制 v2、300 个有效样本标定及 GUI 锁定配置档。详见 `docs/MA03仅使用v2算法说明.md`。

本目录包含项目的测试代码。

## 监督任务与非阻塞日志测试

使用下文 H743 单精度模拟构建后执行：

```powershell
$env:FIRMWARE_BUILD_DIR = 'firmware/build/emu'
python tests/test_rtos_services.py
```

测试执行编译后的服务代码及真实 FreeRTOS 队列、事件组，控制任务轮询和时间，
覆盖各任务心跳缺失、故障锁存、喂狗入口隔离、停采/锁等待、300 点标定、
Flash 擦除让出 CPU 和超时、日志队列溢出、TX 预留、整行发送、截断与级别过滤。
调度器切换和外设由测试控制，不替代板上任务卡死复位、采样率、栈水位实测。

## 测试结构

- `unit/` - 单元测试
- `integration/` - 集成测试

## 运行测试

网页测试：`node --test gui/web/tests/*.test.cjs`。

固件按板型构建：`firmware/tools/build.ps1 -Board <ma01_l432|ma02_f103|ma03_h743>`，
所有板型统一输出到 `firmware/build`；切换板型时脚本会清理旧构建目录。
板型同时决定 MCU 与编入的传感器驱动（MA01=MLX90393，MA02=TMAG3001，MA03=AK09974C）。

TMAG固件回归（MA02 / STM32F103）：先执行 `firmware/tools/build.ps1 -Board ma02_f103`，安装
`python -m pip install unicorn`，再执行
`set FIRMWARE_BUILD_DIR=firmware/build` 与 `python tests/test_tmag_firmware.py`。
需要 ARM GNU 工具链的 `arm-none-eabi-nm` 及 Node.js 在 PATH 中。

测试运行实际ARM二进制，以外设模型替代I2C和时间，验证寄存器应用、完整回包、
型号/数值校验、待机触发、连续模式10个新样本、超时喂狗、失败回执与Flash读写。

MA03（AK09974C）固件回归：使用下文的 H743 模拟构建（`-DBOARD=ma03_h743 -DFW_EMU_SP_FPU=ON`），
再执行 `python tests/test_ak09974c_firmware.py`（`FIRMWARE_BUILD_DIR` 指向该构建目录）。测试以寄存器级AK09974C模型替代I2C，验证
VIO→软复位→ID→设置→RUN 的初始化顺序、运行中禁止改设置、RUN单独写入、常规/宽量程换算、
连续模式等待新数据、单次触发、超时、`ML GETCFG` 与 `config_ma03.json` 模板。
自检/阈值等可选API需按测试文件说明的链接参数保留，否则该项跳过。

## H743 模拟构建与算法黄金样本（重构 P0）

Unicorn 的 Cortex-M7 模型不支持双精度 VFP 指令，H743 正式固件（`fpv5-d16`）中的
`strtod` 等会触发 `UC_ERR_INSN_INVALID`。模拟测试需使用单精度 FPU 的专用构建
（C 代码路径相同，double 由软件库实现），正式固件不得使用此选项：

```
cmake -B firmware/build/emu -S firmware -G Ninja -DCMAKE_BUILD_TYPE=Debug -DFW_EMU_SP_FPU=ON
cmake --build firmware/build/emu
set FIRMWARE_BUILD_DIR=firmware/build/emu
python tests/test_ak09974c_firmware.py
python tests/test_legacy_golden.py
```

`test_legacy_golden.py` 在模拟器中运行现有 `data_process()`，用 7 组确定性激励
（静态噪声、阶跃、斜坡、尖峰、共模干扰、Z 符号变化、无效样本）× 10 组开关/标定组合，
与 `tests/golden/legacy_pipeline_ak09974c.json` 逐位比较。重构后的 legacy 配置档必须
保持逐位一致（见 `docs/固件重构设计方案.md` 第 17.4、17.9 节）。只有在基线提交上才允许
用 `--record` 重新录制。预测补偿依赖 `MEASURE_INTERVAL`，因此黄金样本按传感器型号区分，
当前只录制了 AK09974C。

## 算法阶段化与 v2 精度软件测试

使用上面的 H743 单精度模拟构建，设置 `FIRMWARE_BUILD_DIR` 后运行：

```powershell
$env:FIRMWARE_BUILD_DIR = 'firmware/build/emu'
python tests/test_legacy_golden.py
python tests/test_algo_pipeline.py
python tests/test_ak09974c_firmware.py
python tests/compare_algo_profiles.py
node --test gui/web/tests/*.test.cjs
```

新增算法测试直接执行 ARM 固件中的便携流水线接口，覆盖 S0 无效值、方向矩阵及零偏/噪声变换、
真实时间差与回绕、连续模式禁止伪时间对齐、K 增益、IIR 多速率一致性、回差死区、Z 开关、
参考调试不影响实际输出、尖峰/阶跃/超时解锁、legacy 时间窗口和静止归零。
集成测试覆盖 Schema 5 迁移、Schema 6 保存与校验、配置边界、参考协议、标定有效比例与元数据校验。

`compare_algo_profiles.py` 更新 `docs/算法合成对比报告.md`，使用确定性合成数据。
它不修改黄金文件，也不作为硬件精度或执行性能验收。细节和硬件待验项见 `docs/算法阶段化与精度改造说明.md`。

节点遥测覆盖在 `test_algo_pipeline.py` 和 `gui/web/tests/algorithm-model.test.cjs` 中。
可选的完整浏览器验证：安装 `python -m pip install playwright`，本机需有 Edge，然后执行
`python tests/test_algorithm_ui.py`。测试启动独立本地服务，以模拟串口验证节点开关及收帧，
不连接实际板卡；截图在 `tests/hw_reports/algorithm-desktop.png`、`algorithm-mobile.png`。

维护板型仍需编译 `ma01_l432`、`ma02_f103`、`ma03_h743`；H743 使用 FreeRTOS，
L4/F1 目前使用裸机适配。TMAG 回归仍按本文件前述方式运行。
