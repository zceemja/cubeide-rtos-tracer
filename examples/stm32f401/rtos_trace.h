#ifndef RTOS_TRACE_H
#define RTOS_TRACE_H

#include <stddef.h>
#include <stdint.h>

typedef enum {
    RTOS_TRACE_SWITCH_IN = 1,
    RTOS_TRACE_SWITCH_OUT = 2,
    RTOS_TRACE_MARKER = 3,
    RTOS_TRACE_SAMPLE = 4,
    RTOS_TRACE_SPAN_BEGIN = 5,
    RTOS_TRACE_SPAN_END = 6,
} rtos_trace_kind_t;

typedef struct {
    uint32_t kind;
    char title[48];
    char unit[16];
} rtos_trace_channel_t;

_Static_assert(offsetof(rtos_trace_channel_t, kind) == 0 &&
               offsetof(rtos_trace_channel_t, title) == 4 &&
               offsetof(rtos_trace_channel_t, unit) == 52 &&
               sizeof(rtos_trace_channel_t) == 68, "trace channel layout");

#define RTOS_TRACE_CHANNEL_COUNTER_ID(id, title, unit) id,
#define RTOS_TRACE_CHANNEL_SPAN_ID(id, title) id,
#define RTOS_TRACE_CHANNEL_CHECK_TITLE(id, title) \
    _Static_assert(sizeof(u8"" title) <= 48, #id " title exceeds 47 UTF-8 bytes");
#define RTOS_TRACE_CHANNEL_CHECK_COUNTER(id, title, unit) \
    RTOS_TRACE_CHANNEL_CHECK_TITLE(id, title) \
    _Static_assert(sizeof(u8"" unit) <= 16, #id " unit exceeds 15 UTF-8 bytes");
#define RTOS_TRACE_CHANNEL_COUNTER_ROW(id, title, unit) \
    [id] = { RTOS_TRACE_SAMPLE, u8"" title, u8"" unit },
#define RTOS_TRACE_CHANNEL_SPAN_ROW(id, title) \
    [id] = { RTOS_TRACE_SPAN_BEGIN, u8"" title, "" },

/* Define once at file scope. LIST(COUNTER, SPAN) supplies COUNTER(id, title, unit)
 * and SPAN(id, title) entries; titles and units are string literals.
 * GNU Arm assembly flag R retains this ELF-only (non-allocated) section.
 * The @ comments out GCC's trailing section flags. */
#define RTOS_TRACE_DEFINE_CHANNELS(LIST) \
    enum { LIST(RTOS_TRACE_CHANNEL_COUNTER_ID, RTOS_TRACE_CHANNEL_SPAN_ID) }; \
    LIST(RTOS_TRACE_CHANNEL_CHECK_COUNTER, RTOS_TRACE_CHANNEL_CHECK_TITLE) \
    const rtos_trace_channel_t rtos_trace_channels[] \
        __attribute__((used, section(".rtos_trace_channels,\"R\",%progbits @"))) = { \
        LIST(RTOS_TRACE_CHANNEL_COUNTER_ROW, RTOS_TRACE_CHANNEL_SPAN_ROW) \
    }

/* Initialize after SystemClock_Config, before starting FreeRTOS. */
void rtos_trace_init(void);
void rtos_trace_switch(rtos_trace_kind_t kind, uint32_t task_id, const char *name);
/* Names are NUL-terminated UTF-8; records retain at most 15 bytes. */
void rtos_trace_marker(const char *name);
/* Typed records use the task ID from the latest switch-in (0 before one). */
void rtos_trace_sample_data(uint32_t channel, int32_t value);
/* Emit begin/end from task context; span nesting is tracked by the host. */
void rtos_trace_span_begin(uint32_t channel);
void rtos_trace_span_end(uint32_t channel);

#endif
