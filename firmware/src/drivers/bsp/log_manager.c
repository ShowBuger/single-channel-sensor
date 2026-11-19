#include "log_manager.h"
#include "bsp_uart.h"
#include <stdarg.h>
#include <stdio.h>
#include <string.h>

static LogLevel_t g_log_level = LOG_INFO;
static LogSink_t s_sink;

void Log_SetSink(LogSink_t sink) { s_sink=sink; }

void Log_Init(LogLevel_t level)
{
    g_log_level = level;
}

void Log_SetLevel(LogLevel_t level)
{
    g_log_level = level;
}

LogLevel_t Log_GetLevel(void)
{
    return g_log_level;
}

void Log_Print(LogLevel_t level, const char *tag, const char *fmt, ...)
{
    char buf[LOG_LINE_MAX];
    va_list args;
    const char *prefix;

    if (level > g_log_level) return;

    switch (level) {
        case LOG_ERROR: prefix = "E"; break;
        case LOG_WARN:  prefix = "W"; break;
        case LOG_INFO:  prefix = "I"; break;
        case LOG_DEBUG: prefix = "D"; break;
        default: return;
    }

    int prefix_len=snprintf(buf,sizeof(buf)-2U,"[%s][%s] ",prefix,tag ? tag : "?");
    if(prefix_len<0) return;
    size_t used=(size_t)prefix_len;
    if(used>sizeof(buf)-3U) used=sizeof(buf)-3U;
    va_start(args, fmt);
    vsnprintf(buf+used, sizeof(buf)-used-2U, fmt, args);
    va_end(args);

    used=strlen(buf);
    buf[used++]='\r'; buf[used++]='\n'; buf[used]=0;
    if(s_sink) s_sink(buf);
    else Serial_SendString(buf);
}
