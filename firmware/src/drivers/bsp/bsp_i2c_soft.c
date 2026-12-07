#include "bsp_i2c_soft.h"
#include "bsp_delay.h"
#include "log_manager.h"
#include "plat.h"
#include "board.h"

/* 软件 I2C 的引脚与时序由板型决定，开漏总线需预留上拉与电平转换的稳定时间。 */
#define IIC_SCL_HIGH(i)  plat_swi2c_scl((i), 1)
#define IIC_SCL_LOW(i)   plat_swi2c_scl((i), 0)
#define IIC_SDA_HIGH(i)  plat_swi2c_sda((i), 1)
#define IIC_SDA_LOW(i)   plat_swi2c_sda((i), 0)
#define IIC_SDA_READ(i)  plat_swi2c_sda_read(i)

#ifndef BOARD_SWI2C_HALF_PERIOD_US
#define BOARD_SWI2C_HALF_PERIOD_US 1U
#endif
#define I2C_HALF_PERIOD_US BOARD_SWI2C_HALF_PERIOD_US

void SoftI2C_Init(void)
{
    uint8_t i;
    for (i = 0; i < plat_swi2c_bus_count(); i++)
        plat_swi2c_init(i);
}

void IIC_Start(uint8_t idx)
{
    IIC_SDA_HIGH(idx);
    Delay_us(I2C_HALF_PERIOD_US);
    IIC_SCL_HIGH(idx);
    Delay_us(I2C_HALF_PERIOD_US);
    IIC_SDA_LOW(idx);
    Delay_us(I2C_HALF_PERIOD_US);
    IIC_SCL_LOW(idx);
}

void IIC_Stop(uint8_t idx)
{
    IIC_SCL_LOW(idx);
    IIC_SDA_LOW(idx);
    Delay_us(I2C_HALF_PERIOD_US);
    IIC_SCL_HIGH(idx);
    Delay_us(I2C_HALF_PERIOD_US);
    IIC_SDA_HIGH(idx);
    Delay_us(I2C_HALF_PERIOD_US);
}

void I2C_WriteByte(uint8_t idx, uint8_t data)
{
    uint8_t i;
    for (i = 0; i < 8; i++)
    {
        IIC_SCL_LOW(idx);
        if (data & 0x80)
            IIC_SDA_HIGH(idx);
        else
            IIC_SDA_LOW(idx);
        data <<= 1;
        Delay_us(I2C_HALF_PERIOD_US);
        IIC_SCL_HIGH(idx);
        Delay_us(I2C_HALF_PERIOD_US);
    }
    IIC_SCL_LOW(idx);
}

uint8_t I2C_ReadByte(uint8_t idx)
{
    uint8_t i, data = 0;
    IIC_SDA_HIGH(idx);
    for (i = 0; i < 8; i++)
    {
        IIC_SCL_LOW(idx);
        Delay_us(I2C_HALF_PERIOD_US);
        IIC_SCL_HIGH(idx);
        /* 等待开漏总线与电平转换器稳定后再采样。 */
        Delay_us(I2C_HALF_PERIOD_US);
        data <<= 1;
        if (IIC_SDA_READ(idx))
            data |= 0x01;
    }
    IIC_SCL_LOW(idx);
    return data;
}

uint8_t I2C_WaitAck(uint8_t idx)
{
    uint8_t timeout = 0;
    IIC_SDA_HIGH(idx);
    /* 从机驱动 ACK 前，先在 SCL 低电平期间释放 SDA。 */
    Delay_us(I2C_HALF_PERIOD_US);
    IIC_SCL_HIGH(idx);
    Delay_us(I2C_HALF_PERIOD_US);
    while (IIC_SDA_READ(idx))
    {
        timeout++;
        if (timeout > 250)
        {
            IIC_Stop(idx);
            return 1;
        }
    }
    IIC_SCL_LOW(idx);
    return 0;
}

void I2C_SendAck(uint8_t idx, uint8_t ack)
{
    IIC_SCL_LOW(idx);
    if (ack == 0)
        IIC_SDA_LOW(idx);
    else
        IIC_SDA_HIGH(idx);
    Delay_us(I2C_HALF_PERIOD_US);
    IIC_SCL_HIGH(idx);
    Delay_us(I2C_HALF_PERIOD_US);
    IIC_SCL_LOW(idx);
    IIC_SDA_HIGH(idx);
}

uint8_t I2C_DevicePresent(uint8_t idx, uint8_t addr)
{
    uint8_t result;

    if (addr >= 0x80)
        return 1;

    IIC_Start(idx);
    I2C_WriteByte(idx, (uint8_t)(addr << 1));
    result = I2C_WaitAck(idx);
    IIC_Stop(idx);
    return result;
}

void I2C_ScanDevices(uint8_t idx)
{
    uint8_t addr, found = 0;
    LOG_I("I2C", "Scanning I2C bus (7-bit 0x08-0x77)...");
    /* 跳过通用呼叫和其他保留地址，只探测普通从机地址。 */
    for (addr = 0x08; addr <= 0x77; addr++)
    {
        if (I2C_DevicePresent(idx, addr) == 0)
        {
            LOG_I("I2C", "Found device at 0x%02X", addr);
            found++;
        }
        Delay_us(10);
    }
    if (found == 0)
        LOG_W("I2C", "No I2C devices found.");
    else
        LOG_I("I2C", "Total %d device(s) found.", found);
}
