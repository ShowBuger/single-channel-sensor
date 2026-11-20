/** Acquisition owns sensor I/O; processing owns algorithm state.
 * A mutex serializes configuration/calibration with both owners. Queue packets
 * contain immutable readings, never aliases of sensor_data. */
#include "FreeRTOS.h"
#include "task.h"
#include "queue.h"
#include "semphr.h"
#include "event_groups.h"
#include "plat.h"
#include "board.h"
#include "sensor_manager.h"
#include "command_handler.h"
#include "rtos_types.h"
#include "rtos_services.h"
#include "log_manager.h"
#include "bsp_uart.h"
#include <string.h>

extern void IWDG_Feed(void);
static TaskHandle_t s_acq_task,s_proc_task,s_cmd_task,s_tx_task,s_log_task,s_sup_task;
static QueueHandle_t s_sample_queue,s_tx_queue;
static QueueHandle_t s_trace_queue;
static QueueHandle_t s_log_queue;
static EventGroupHandle_t s_heartbeats;
static RtosServiceStatus s_services;
static SemaphoreHandle_t s_sensor_lock;
static uint32_t s_epoch=1;
static uint32_t s_sample_drops,s_output_drops;
static uint8_t s_calibration_pending,s_calibration_result;

#define HEARTBEAT_ACQ (1U<<0)
#define HEARTBEAT_PROC (1U<<1)
#define HEARTBEAT_CMD (1U<<2)
#define HEARTBEAT_TX (1U<<3)
#define HEARTBEAT_LOG (1U<<4)
#define SERVICE_WAIT pdMS_TO_TICKS(100)
#define LOG_QUEUE_DEPTH 8U
#define TX_RESERVED_SLOTS 2U

typedef struct { char text[LOG_LINE_MAX]; } LogMessage;

void rtos_heartbeat_current(void)
{
    TaskHandle_t current=xTaskGetCurrentTaskHandle();
    EventBits_t bit=0;
    if(current==s_acq_task) bit=HEARTBEAT_ACQ;
    else if(current==s_proc_task) bit=HEARTBEAT_PROC;
    else if(current==s_cmd_task) bit=HEARTBEAT_CMD;
    else if(current==s_tx_task) bit=HEARTBEAT_TX;
    else if(current==s_log_task) bit=HEARTBEAT_LOG;
    if(bit) xEventGroupSetBits(s_heartbeats,bit);
}

/* Waiting for a healthy owner is normal. A wedged owner must stop reporting its
 * own heartbeat; waiting tasks cannot report on its behalf. */
static void sensor_lock(void)
{
    while(xSemaphoreTake(s_sensor_lock,SERVICE_WAIT)!=pdPASS) rtos_heartbeat_current();
}

static void log_drop(void)
{
    taskENTER_CRITICAL();
    s_services.log_drops++;
    taskEXIT_CRITICAL();
}

static void log_enqueue(const char *line)
{
    LogMessage msg;
    size_t n=strlen(line);
    if(n>=sizeof(msg.text)) n=sizeof(msg.text)-1;
    memcpy(msg.text,line,n); msg.text[n]=0;
    /* Never wait for queue space or UART, including while owning sensor_lock. */
    taskENTER_CRITICAL();
    if(xQueueSend(s_log_queue,&msg,0)!=pdPASS) s_services.log_drops++;
    else {
        s_services.log_queued++;
        uint32_t count=uxQueueMessagesWaiting(s_log_queue);
        if(count>s_services.log_high_water) s_services.log_high_water=count;
    }
    taskEXIT_CRITICAL();
}

static void task_log(void *param)
{
    (void)param;
    LogMessage line;
    TxMessage_t msg={.type=TX_MSG_LOG};
    for(;;) {
        rtos_heartbeat_current();
        if(xQueueReceive(s_log_queue,&line,SERVICE_WAIT)!=pdPASS) continue;
        /* Leave room for command replies and measurements. Logs are expendable. */
        if(uxQueueSpacesAvailable(s_tx_queue)<=TX_RESERVED_SLOTS) { log_drop(); continue; }
        memcpy(msg.text,line.text,sizeof(line.text));
        if(xQueueSend(s_tx_queue,&msg,0)!=pdPASS) log_drop();
    }
}

static void task_supervisor(void *param)
{
    (void)param;
    TickType_t wake=xTaskGetTickCount();
    for(;;) {
        vTaskDelayUntil(&wake,pdMS_TO_TICKS(500));
        /* Atomically sample and clear the last window. Faults latch until reset:
         * a late heartbeat cannot hide a missed deadline. Only T_SUP feeds IWDG. */
        EventBits_t seen=xEventGroupWaitBits(s_heartbeats,RTOS_HEARTBEAT_ALL,pdTRUE,pdFALSE,0);
        uint32_t missing=RTOS_HEARTBEAT_ALL & ~seen;
        uint32_t previous=s_services.watchdog_faults;
        taskENTER_CRITICAL();
        s_services.heartbeats=seen & RTOS_HEARTBEAT_ALL;
        s_services.watchdog_faults|=missing;
        taskEXIT_CRITICAL();
        if(!s_services.watchdog_faults) {
            plat_wdt_feed();
            s_services.watchdog_feeds++;
        } else if(!previous) {
            LOG_E("SUP","Heartbeat deadline missed: mask=0x%02lX; watchdog feed stopped",
                  (unsigned long)missing);
        }
    }
}

void rtos_get_service_status(RtosServiceStatus *status)
{
    taskENTER_CRITICAL();
    *status=s_services;
    taskEXIT_CRITICAL();
    status->sup_stack_free=s_sup_task ? uxTaskGetStackHighWaterMark(s_sup_task) : 0;
    status->log_stack_free=s_log_task ? uxTaskGetStackHighWaterMark(s_log_task) : 0;
    status->heap_min_free=xPortGetMinimumEverFreeHeapSize();
}

/* Called by T_CMD while holding s_sensor_lock. Transfer calibration to T_ACQ
 * and release the bus/config lock while waiting; T_TX remains schedulable. */
static uint8_t calibration_executor(void)
{
    if(xTaskGetCurrentTaskHandle()==s_acq_task) return Sensor_CalibrateOwned();
    s_calibration_pending=1;
    xSemaphoreGive(s_sensor_lock);
    while(!ulTaskNotifyTake(pdTRUE,SERVICE_WAIT)) rtos_heartbeat_current();
    sensor_lock();
    return s_calibration_result;
}
static void task_acquisition(void *param)
{
    (void)param;
    TickType_t wake=xTaskGetTickCount();
    for(;;) {
        IWDG_Feed();
        sensor_lock();
        if(s_calibration_pending) {
            s_sample_drops+=uxQueueMessagesWaiting(s_sample_queue);
            xQueueReset(s_sample_queue); s_epoch++;
            s_calibration_result=Sensor_CalibrateOwned();
            s_calibration_pending=0;
            xTaskNotifyGive(s_cmd_task);
            wake=xTaskGetTickCount();
        } else if(SENSOR_Run[0]) {
            SamplePacket_t packet;
            get_sensor_data();
            packet.value=sensor_data[0]; packet.timing=sensor_timing; packet.epoch=s_epoch;
            if(xQueueSend(s_sample_queue,&packet,0)!=pdPASS) s_sample_drops++;
        }
        TickType_t period=pdMS_TO_TICKS(sensor_timing.rate_hz==20 ? 50 : 10);
        xSemaphoreGive(s_sensor_lock);
        vTaskDelayUntil(&wake,period);
    }
}
static void task_processing(void *param)
{
    (void)param;
    SamplePacket_t packet;
    TxMessage_t msg;
    for(;;) {
        rtos_heartbeat_current();
        if(xQueueReceive(s_sample_queue,&packet,SERVICE_WAIT)!=pdPASS) continue;
        sensor_lock();
        if(packet.epoch==s_epoch && SENSOR_Run[0]) {
            Sensor_ProcessSample(&packet.value,&packet.timing);
            msg.type=TX_MSG_DATA;
            int len=format_processed_sensor_data(0,msg.text,sizeof(msg.text));
            /* No extra rate gate: each acquired sample is processed once. */
            if(len>0 && xQueueSend(s_tx_queue,&msg,0)!=pdPASS) s_output_drops++;
            AlgoTrace_t trace;
            if(Sensor_TakeTrace(&trace)) xQueueOverwrite(s_trace_queue,&trace);
        } else s_sample_drops++;
        xSemaphoreGive(s_sensor_lock);
    }
}
static void command_response(const char *response)
{
    TxMessage_t msg={.type=TX_MSG_RESPONSE};
    size_t n=strlen(response);
    if(n>=sizeof(msg.text)) n=sizeof(msg.text)-1;
    memcpy(msg.text,response,n); msg.text[n]=0;
    while(xQueueSend(s_tx_queue,&msg,SERVICE_WAIT)!=pdPASS) rtos_heartbeat_current();
}
static void task_command(void *param)
{
    (void)param;
    CommandHandler_SetResponseCallback(command_response);
    for(;;) {
        rtos_heartbeat_current();
        sensor_lock();
        if(CommandHandler_Process()==2) {
            s_epoch++; s_sample_drops+=uxQueueMessagesWaiting(s_sample_queue); xQueueReset(s_sample_queue);
            xQueueReset(s_trace_queue);
        }
        xSemaphoreGive(s_sensor_lock);
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}
static void task_transmit(void *param)
{
    (void)param;
    TxMessage_t msg;
    AlgoTrace_t trace;
    for(;;) {
        rtos_heartbeat_current();
        if(xQueueReceive(s_tx_queue,&msg,pdMS_TO_TICKS(10))==pdPASS) Serial_SendString(msg.text);
        if(xQueueReceive(s_trace_queue,&trace,0)==pdPASS) {
            for(unsigned i=0;i<ALGO_STAGE_COUNT;i++) {
                if(Sensor_FormatTrace(&trace,i,msg.text,sizeof(msg.text))>0) Serial_SendString(msg.text);
            }
        }
        /* Blocking HAL TX can otherwise monopolize CPU under output overload. */
        vTaskDelay(pdMS_TO_TICKS(1));
    }
}
/* 创建任务间通信对象、注册运行期回调，最后启动调度器；正常运行不会返回。 */
void rtos_main(void)
{
    /* 队列按值复制消息：第一个参数是可容纳的消息条数，第二个是每条的字节数。 */
    /* 采集 → 处理：缓存最多 4 组传感器样本及时间信息。 */
    s_sample_queue=xQueueCreate(4,sizeof(SamplePacket_t));
    /* 命令回复、测量结果和日志 → T_TX：统一发送，避免串口消息交叉。 */
    s_tx_queue=xQueueCreate(8,sizeof(TxMessage_t));
    /* 处理 → 发送：仅保留最新一帧算法节点数据，生产方使用覆盖写入。 */
    s_trace_queue=xQueueCreate(1,sizeof(AlgoTrace_t));
    /* 日志生产方 → T_LOG：有界缓冲，满时丢弃并计数，调用方不等待。 */
    s_log_queue=xQueueCreate(LOG_QUEUE_DEPTH,sizeof(LogMessage));
    /* 各工作任务各占一个心跳位，供 T_SUP 定期检查并决定是否喂狗。 */
    s_heartbeats=xEventGroupCreate();
    /* 串行访问传感器总线、配置及算法状态，互斥锁支持优先级继承。 */
    s_sensor_lock=xSemaphoreCreateMutex();
    /* 动态创建失败（例如堆不足）时复位，避免带着无效句柄继续启动。 */
    if(!s_sample_queue || !s_tx_queue || !s_trace_queue || !s_sensor_lock ||
       !s_log_queue || !s_heartbeats) plat_sys_reset();

    /* xTaskCreate 参数：入口、名称、栈深度、入口参数、优先级、输出任务句柄。
     * 栈深度单位为 StackType_t，本平台每单位 4 字节：768=3 KiB，
     * 512=2 KiB，384=1.5 KiB。数字越大优先级越高；NULL 表示无入口参数。
     * T_ACQ 采集(5)，T_PROC 算法处理(4)，T_CMD 命令处理(3)，
     * T_TX 串口发送(4)，T_LOG 日志转发(1)，T_SUP 心跳监督(6)。
     * 此时调度器尚未启动；任一任务创建失败即复位。 */
    if(xTaskCreate(task_acquisition,"T_ACQ",768,NULL,5,&s_acq_task)!=pdPASS ||
       xTaskCreate(task_processing,"T_PROC",768,NULL,4,&s_proc_task)!=pdPASS ||
       xTaskCreate(task_command,"T_CMD",768,NULL,3,&s_cmd_task)!=pdPASS ||
       xTaskCreate(task_transmit,"T_TX",768,NULL,4,&s_tx_task)!=pdPASS ||
       xTaskCreate(task_log,"T_LOG",512,NULL,1,&s_log_task)!=pdPASS ||
       xTaskCreate(task_supervisor,"T_SUP",384,NULL,6,&s_sup_task)!=pdPASS) plat_sys_reset();
    /* 注册标定执行回调：运行期命令请求交由采集任务执行，避免争用传感器。 */
    Sensor_SetCalibrationExecutor(calibration_executor);
    /* 将后续日志从同步串口输出切换为非阻塞入队，由 T_LOG/T_TX 转发。 */
    Log_SetSink(log_enqueue);
    /* 调度前直接喂一次硬件看门狗，给首个 500 ms 监督窗口留出时间；
     * 调度启动后 IWDG_Feed 仅上报当前任务心跳，硬件喂狗由 T_SUP 负责。 */
    IWDG_Feed();
    vTaskStartScheduler(); /* 开始按优先级调度任务，正常情况下不会返回。 */
    plat_sys_reset();      /* 调度器启动失败（如无法分配内核任务内存）时复位。 */
}
void rtos_get_task_stack_watermarks(uint32_t *a,uint32_t *p,uint32_t *c,uint32_t *t)
{
    if(a) *a=uxTaskGetStackHighWaterMark(s_acq_task);
    if(p) *p=uxTaskGetStackHighWaterMark(s_proc_task);
    if(c) *c=uxTaskGetStackHighWaterMark(s_cmd_task);
    if(t) *t=uxTaskGetStackHighWaterMark(s_tx_task);
}
size_t rtos_get_heap_free_minimum(void) { return xPortGetMinimumEverFreeHeapSize(); }
void rtos_get_drop_counts(uint32_t *samples,uint32_t *output)
{
    *samples=s_sample_drops; *output=s_output_drops;
}
