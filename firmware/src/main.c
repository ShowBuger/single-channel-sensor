#include "plat.h"
#include "board.h"
#include "drivers/bsp/bsp_delay.h"
#include "drivers/bsp/bsp_i2c_soft.h"
#include "drivers/bsp/bsp_uart.h"
#include "drivers/sensors/sensor_hal.h"
#include "drivers/sensors/tca9548a/tca9548a.h"
#include "app/sensor_manager.h"
#include "app/algo_params.h"
#include "app/config_import.h"
#include "app/config_parser.h"
#include "app/config_manager.h"
#include "app/command_handler.h"
#include "drivers/sensors/sensor_hal.h"
#include "drivers/bsp/log_manager.h"
#include <string.h>
#include <math.h>
#include <stdlib.h>
#include <stdio.h>
#ifdef USE_FREERTOS
#include "FreeRTOS.h"
#include "task.h"
#include "app/rtos_services.h"
#endif

/* -----------------------------------------------------------------------
 * Watchdog — the application-facing name stays IWDG_Feed (used across modules
 * and hooked by the emulator tests). After RTOS startup this reports progress;
 * only T_SUP may refresh the hardware watchdog. Boot/bare-metal feed directly.
 * ----------------------------------------------------------------------- */
void IWDG_Feed(void)
{
#ifdef USE_FREERTOS
    if(xTaskGetSchedulerState()!=taskSCHEDULER_NOT_STARTED) {
        rtos_heartbeat_current();
        return;
    }
#endif
    plat_wdt_feed();
}

/* -----------------------------------------------------------------------
 * main
 * ----------------------------------------------------------------------- */
/* P3: FreeRTOS entry point (rtos_main.c) */
#ifdef USE_FREERTOS
extern void rtos_main(void);
#endif

int main(void)
{
    plat_sys_init();    /* caches, HAL, clock tree; captures reset flags */
    Delay_Init();

    SoftI2C_Init();
    Serial_Init();
    plat_wdt_start();   /* 启动看门狗，统一在代码里管理，避免依赖 option bytes */
    Config_Init_All();
    ConfigImport_Init(); /* 初始化配置导入模块 */
    CommandHandler_Init(); /* 初始化命令处理模块 */

    LOG_I("SYS", "System Reset");
    LOG_I("SYS", "Reset flags=0x%08lX IWDG=%u", (unsigned long)plat_reset_flags(),
          (unsigned)plat_reset_was_watchdog());
    IWDG_Feed();        /* 初始化耗时较长，喂一次防止在此处复位 */
    I2C_ScanDevices(0); /* 初始化传感器前打印总线上实际应答的地址 */
    IWDG_Feed();
    sensor_start();     /* 内含指定地址探测、配置应用和校准 */

#ifdef USE_FREERTOS
    /* P3: Start FreeRTOS scheduler (does not return) */
    rtos_main();
#else
    /* Bare-metal super loop (P0-P2 behavior) */
    while (1)
    {
        IWDG_Feed();        /* 主循环每次迭代喂狗 */
        CommandHandler_Process();
        if (SENSOR_Run[0] == 1)
        {
            get_sensor_data();
            Sensor_ProcessSample(&sensor_data[0],&sensor_timing);
            print_processed_sensor_data(0);
            AlgoTrace_t trace;
            if(Sensor_TakeTrace(&trace)) {
                char line[256];
                for(unsigned i=0;i<ALGO_STAGE_COUNT;i++)
                    if(Sensor_FormatTrace(&trace,i,line,sizeof(line))>0) Serial_SendString(line);
            }
            plat_delay_ms(100);  /* 100ms 间隔 = 10 Hz 采集频率 */
        }
    }
#endif
}
