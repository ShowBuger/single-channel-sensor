/* H7 串口：启动期同步发送，调度运行后由 DMA 发送并等待 UART 完成通知。 */
#include "plat.h"
#include "board_pins.h"
#include <string.h>
#ifdef USE_FREERTOS
#include "FreeRTOS.h"
#include "task.h"
static TaskHandle_t volatile s_tx_waiter;
static DMA_HandleTypeDef s_uart_tx_dma;
#define UART_DMA_BUFFER_SIZE 1280U
/* AXI SRAM 中独占完整缓存行，禁止直接将 DTCM 中的任务栈交给 DMA。 */
static uint8_t s_dma_tx[UART_DMA_BUFFER_SIZE] __attribute__((section(".dma_tx"),aligned(32)));
#endif
static uint32_t s_tx_errors;

static UART_HandleTypeDef s_uart;
static plat_uart_rx_cb    s_on_rx;

void plat_uart_init(uint32_t baud, plat_uart_rx_cb on_rx)
{
    GPIO_InitTypeDef gpio = {0};

    s_on_rx = on_rx;
    BOARD_UART_GPIO_CLK_EN();
    BOARD_UART_CLK_EN();

    gpio.Mode      = GPIO_MODE_AF_PP;
    gpio.Pull      = GPIO_NOPULL;
    gpio.Speed     = GPIO_SPEED_FREQ_VERY_HIGH;
    gpio.Alternate = BOARD_UART_AF;           /* H7 needs an explicit AF */
    gpio.Pin       = BOARD_UART_TX_PIN;
    HAL_GPIO_Init(BOARD_UART_TX_PORT, &gpio);
    gpio.Pin       = BOARD_UART_RX_PIN;
    HAL_GPIO_Init(BOARD_UART_RX_PORT, &gpio);

    s_uart.Instance            = BOARD_UART_INSTANCE;
    s_uart.Init.BaudRate       = baud;
    s_uart.Init.WordLength     = UART_WORDLENGTH_8B;
    s_uart.Init.StopBits       = UART_STOPBITS_1;
    s_uart.Init.Parity         = UART_PARITY_NONE;
    s_uart.Init.Mode           = UART_MODE_TX_RX;
    s_uart.Init.HwFlowCtl      = UART_HWCONTROL_NONE;
    s_uart.Init.OverSampling   = UART_OVERSAMPLING_16;
    s_uart.Init.OneBitSampling = UART_ONE_BIT_SAMPLE_DISABLE;
    s_uart.Init.ClockPrescaler = UART_PRESCALER_DIV1;
    s_uart.FifoMode            = UART_FIFOMODE_DISABLE;   /* one RXNE interrupt per byte */
    HAL_UART_Init(&s_uart);

#ifdef USE_FREERTOS
    __HAL_RCC_DMA1_CLK_ENABLE();
    s_uart_tx_dma.Instance=BOARD_UART_TX_DMA;
    s_uart_tx_dma.Init.Request=BOARD_UART_TX_REQUEST;
    s_uart_tx_dma.Init.Direction=DMA_MEMORY_TO_PERIPH;
    s_uart_tx_dma.Init.PeriphInc=DMA_PINC_DISABLE;
    s_uart_tx_dma.Init.MemInc=DMA_MINC_ENABLE;
    s_uart_tx_dma.Init.PeriphDataAlignment=DMA_PDATAALIGN_BYTE;
    s_uart_tx_dma.Init.MemDataAlignment=DMA_MDATAALIGN_BYTE;
    s_uart_tx_dma.Init.Mode=DMA_NORMAL;
    s_uart_tx_dma.Init.Priority=DMA_PRIORITY_LOW;
    s_uart_tx_dma.Init.FIFOMode=DMA_FIFOMODE_DISABLE;
    if(HAL_DMA_Init(&s_uart_tx_dma)!=HAL_OK) plat_sys_reset();
    __HAL_LINKDMA(&s_uart,hdmatx,s_uart_tx_dma);
    HAL_NVIC_SetPriority(BOARD_UART_TX_DMA_IRQn,5,0);
    HAL_NVIC_EnableIRQ(BOARD_UART_TX_DMA_IRQn);
#endif

    __HAL_UART_ENABLE_IT(&s_uart, UART_IT_RXNE);
    /* TX 完成回调使用 FreeRTOS FromISR，优先级必须允许系统调用。 */
    HAL_NVIC_SetPriority(BOARD_UART_IRQn, 5, 0);
    HAL_NVIC_EnableIRQ(BOARD_UART_IRQn);
}

void plat_uart_write(const uint8_t *data, uint16_t len)
{
    if(!len) return;
#ifdef USE_FREERTOS
    if(xTaskGetSchedulerState()==taskSCHEDULER_RUNNING) {
        /* 运行期由 T_TX 单写，逐块复制后清理 D-Cache，再交给 DMA。
         * 同一次调用的多块数据连续发送，不在块间插入其他队列消息。 */
        while(len) {
            uint16_t chunk=len>sizeof(s_dma_tx) ? sizeof(s_dma_tx) : len;
            memcpy(s_dma_tx,data,chunk);
            SCB_CleanDCache_by_Addr((uint32_t *)s_dma_tx,(int32_t)((chunk+31U)&~31U));
            ulTaskNotifyTake(pdTRUE,0);
            taskENTER_CRITICAL();
            s_tx_waiter=xTaskGetCurrentTaskHandle();
            HAL_StatusTypeDef result=HAL_UART_Transmit_DMA(&s_uart,s_dma_tx,chunk);
            /* 只需整块完成中断，关闭无用的半传输中断。 */
            if(result==HAL_OK) __HAL_DMA_DISABLE_IT(&s_uart_tx_dma,DMA_IT_HT);
            taskEXIT_CRITICAL();
            if(result==HAL_OK && ulTaskNotifyTake(pdTRUE,pdMS_TO_TICKS(100))) {
                data+=chunk; len-=chunk;
                continue;
            }
            /* 取消通知目标后在临界区外终止 DMA，保留 HAL 超时时基。
             * 若无法确认 DMA 已停止则复位，避免下次复制破坏在途数据。 */
            taskENTER_CRITICAL(); s_tx_waiter=NULL; taskEXIT_CRITICAL();
            if(HAL_UART_AbortTransmit(&s_uart)!=HAL_OK) plat_sys_reset();
            s_tx_errors++;
            return;
        }
        return;
    }
#endif
    if(HAL_UART_Transmit(&s_uart, (uint8_t *)data, len, 100)!=HAL_OK) s_tx_errors++;
}

uint32_t plat_uart_tx_errors(void) { return s_tx_errors; }

#ifdef USE_FREERTOS
void BOARD_UART_TX_DMA_IRQHandler(void)
{
    HAL_DMA_IRQHandler(&s_uart_tx_dma);
}

void HAL_UART_TxCpltCallback(UART_HandleTypeDef *uart)
{
    if(uart==&s_uart && s_tx_waiter) {
        BaseType_t wake=pdFALSE;
        TaskHandle_t waiter=s_tx_waiter;
        s_tx_waiter=NULL;
        vTaskNotifyGiveFromISR(waiter,&wake);
        portYIELD_FROM_ISR(wake);
    }
}
#endif

void BOARD_UART_IRQHandler(void)
{
    if (__HAL_UART_GET_FLAG(&s_uart, UART_FLAG_RXNE)) {
        uint8_t b = (uint8_t)(s_uart.Instance->RDR & 0xFFU);   /* reading RDR clears RXNE */
        if (s_on_rx) s_on_rx(b);
    }
    HAL_UART_IRQHandler(&s_uart);
}
