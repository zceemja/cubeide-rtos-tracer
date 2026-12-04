#ifndef RTOS_TRACE_H
#define RTOS_TRACE_H

#include <stdint.h>

typedef enum {
    RTOS_TRACE_SWITCH_IN = 1,
    RTOS_TRACE_SWITCH_OUT = 2,
    RTOS_TRACE_MARKER = 3,
} rtos_trace_kind_t;

/* Initialize after SystemClock_Config, before starting FreeRTOS. */
void rtos_trace_init(void);
void rtos_trace_switch(rtos_trace_kind_t kind, uint32_t task_id, const char *name);
/* Names are NUL-terminated UTF-8; records retain at most 15 bytes. */
void rtos_trace_marker(const char *name);

#endif
