#include "bsp_uart.h"
#include "plat.h"
#include "board.h"
#include <stdio.h>
#include <stdarg.h>
#include <string.h>

uint8_t Serial_RxData;
uint8_t Serial_RxFlag;

#define CMD_BUFFER_SIZE 64
#ifdef USE_FREERTOS
#define RX_RING_SIZE 1024U
#else
#define RX_RING_SIZE 128U
#endif
static char cmdBuffer[CMD_BUFFER_SIZE];
static uint16_t s_rx_ring[RX_RING_SIZE];
static uint32_t s_rx_write,s_rx_read,s_rx_drops,s_line_drops;
static uint8_t s_rx_gap,s_discard_line;
static unsigned s_cmd_index;

/* ISR 只写入字节；附加的 bit8 表示前面有丢字节，接收方须丢弃残行。 */
static void on_rx_byte(uint8_t b)
{
    Serial_RxData = b;
    Serial_RxFlag = 1;
    uint32_t read=__atomic_load_n(&s_rx_read,__ATOMIC_ACQUIRE);
    if(s_rx_write-read>=RX_RING_SIZE) { s_rx_drops++; s_rx_gap=1; return; }
    s_rx_ring[s_rx_write & (RX_RING_SIZE-1U)]=(uint16_t)b | (s_rx_gap ? 0x100U : 0U);
    s_rx_gap=0;
    __atomic_store_n(&s_rx_write,s_rx_write+1U,__ATOMIC_RELEASE);
}

void Serial_Init(void)
{
    plat_uart_init(BOARD_UART_BAUD, on_rx_byte);
}

void Serial_SendByte(uint8_t byte)
{
    plat_uart_write(&byte, 1);
}

void Serial_SendArray(uint8_t *arr, uint16_t len)
{
    plat_uart_write(arr, len);
}

void Serial_SendString(char *str)
{
    plat_uart_write((const uint8_t *)str, (uint16_t)strlen(str));
}

void Serial_SendNumber(uint32_t num, uint8_t len)
{
    uint8_t i;
    uint32_t pow10 = 1;
    for (i = 1; i < len; i++) pow10 *= 10;
    for (i = 0; i < len; i++)
    {
        Serial_SendByte((uint8_t)(num / pow10 % 10 + '0'));
        pow10 /= 10;
    }
}

void Serial_SendFloat(float val)
{
    char buf[32];
    snprintf(buf, sizeof(buf), "%.4f", val);
    Serial_SendString(buf);
}

void Serial_Printf(char *fmt, ...)
{
    char buf[100];
    va_list args;
    va_start(args, fmt);
    vsnprintf(buf, sizeof(buf), fmt, args);
    va_end(args);
    Serial_SendString(buf);
}

/* Redirect printf to USART1 */
int fputc(int ch, FILE *f)
{
    (void)f;
    Serial_SendByte((uint8_t)ch);
    return ch;
}

uint8_t Serial_GetRxFlag(void)
{
    if (Serial_RxFlag)
    {
        Serial_RxFlag = 0;
        return 1;
    }
    return 0;
}

uint8_t Serial_GetRxData(void)
{
    return Serial_RxData;
}

uint8_t Serial_GetCommandFlag(void)
{
    /* 单消费者在任务上下文切行；ISR 不再覆盖正在执行的命令。 */
    while(s_rx_read!=__atomic_load_n(&s_rx_write,__ATOMIC_ACQUIRE)) {
        uint16_t item=s_rx_ring[s_rx_read & (RX_RING_SIZE-1U)];
        __atomic_store_n(&s_rx_read,s_rx_read+1U,__ATOMIC_RELEASE);
        uint8_t b=(uint8_t)item;
        if(item&0x100U) { s_cmd_index=0; s_discard_line=1; s_line_drops++; }
        if(b=='\r' || b=='\n') {
            if(s_discard_line) { s_discard_line=0; s_cmd_index=0; continue; }
            if(s_cmd_index) { cmdBuffer[s_cmd_index]=0; s_cmd_index=0; return 1; }
        } else if(!s_discard_line) {
            if(!b || s_cmd_index>=sizeof(cmdBuffer)-1U) {
                s_cmd_index=0; s_discard_line=1; s_line_drops++;
            } else cmdBuffer[s_cmd_index++]=(char)b;
        }
    }
    return 0;
}

void Serial_GetRxStats(uint32_t *bytes,uint32_t *lines)
{
    *bytes=s_rx_drops; *lines=s_line_drops;
}

char *Serial_GetCommandBuffer(void)
{
    return cmdBuffer;
}

void Serial_ProcessCommand(void)
{
    /* Command processing delegated to main.c */
}
