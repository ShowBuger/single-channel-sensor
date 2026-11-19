#ifndef RTOS_SERVICES_H
#define RTOS_SERVICES_H

#include <stdint.h>

/* Heartbeat bits reported by ML STATUS: ACQ, PROC, CMD, TX, LOG. */
#define RTOS_HEARTBEAT_ALL 0x1FU

typedef struct {
    uint32_t heartbeats;
    uint32_t watchdog_faults;
    uint32_t watchdog_feeds;
    uint32_t log_drops;
    uint32_t log_queued;
    uint32_t log_high_water;
    uint32_t sup_stack_free;
    uint32_t log_stack_free;
    uint32_t heap_min_free;
} RtosServiceStatus;

/* Task context only. Legacy feed sites become progress reports after startup. */
void rtos_heartbeat_current(void);
void rtos_get_service_status(RtosServiceStatus *status);

#endif
