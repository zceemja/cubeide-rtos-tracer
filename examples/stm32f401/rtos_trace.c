#include "rtos_trace.h"
#include "stm32f4xx_hal.h"

#include <stddef.h>

#define RTOS_TRACE_MAGIC UINT32_C(0x31535452)
#define RTOS_TRACE_CAPACITY UINT32_C(256)
#define RTOS_TRACE_TICK_HZ UINT32_C(1000000)
#define RTOS_TRACE_LABEL_BYTES 16U

typedef struct {
    uint32_t seq;
    uint32_t tick;
    uint32_t task_id;
    uint32_t kind;
    char label[RTOS_TRACE_LABEL_BYTES];
} trace_record_t;

typedef struct {
    uint32_t magic;
    uint32_t capacity;
    uint32_t tick_hz;
    uint32_t published;
    trace_record_t records[RTOS_TRACE_CAPACITY];
} trace_buffer_t;

_Static_assert(__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__, "trace wire byte order");
_Static_assert(RTOS_TRACE_CAPACITY > 0U &&
               (RTOS_TRACE_CAPACITY & (RTOS_TRACE_CAPACITY - 1U)) == 0U,
               "trace capacity must be a power of two");
_Static_assert(offsetof(trace_buffer_t, magic) == 0 &&
               offsetof(trace_buffer_t, capacity) == 4 &&
               offsetof(trace_buffer_t, tick_hz) == 8 &&
               offsetof(trace_buffer_t, published) == 12 &&
               offsetof(trace_buffer_t, records) == 16, "trace header layout");
_Static_assert(offsetof(trace_record_t, seq) == 0 &&
               offsetof(trace_record_t, tick) == 4 &&
               offsetof(trace_record_t, task_id) == 8 &&
               offsetof(trace_record_t, kind) == 12 &&
               offsetof(trace_record_t, label) == 16 &&
               sizeof(trace_record_t) == 32, "trace record layout");

/* Global BSS symbol consumed by the host through the ELF and the debug port. */
volatile trace_buffer_t rtos_trace_buffer;

void rtos_trace_init(void)
{
    /* Workshop clock: HSI 16 MHz / 16 * 336 / 4 = HCLK 84 MHz.
     * APB1 /2 gives PCLK1 42 MHz and TIM5CLK 84 MHz (either TIMPRE setting at /2).
     * TIM5 supplies active-mode ticks, not a deep-sleep timebase. */
    const uint32_t timer_hz = 2U * HAL_RCC_GetPCLK1Freq();
    __HAL_RCC_TIM5_CLK_ENABLE();
    TIM5->CR1 = 0U;
    TIM5->PSC = timer_hz / RTOS_TRACE_TICK_HZ - 1U;
    TIM5->ARR = UINT32_MAX;
    TIM5->EGR = TIM_EGR_UG; /* Load PSC and reset the counter. */
    TIM5->SR = 0U;
    TIM5->CR1 = TIM_CR1_CEN;

    rtos_trace_buffer.capacity = RTOS_TRACE_CAPACITY;
    rtos_trace_buffer.tick_hz = RTOS_TRACE_TICK_HZ;
    rtos_trace_buffer.published = 0U;
    __DMB();
    rtos_trace_buffer.magic = RTOS_TRACE_MAGIC;
}

/* Return the byte length of the UTF-8 prefix that fits before the final NUL. */
static size_t label_length(const char *name)
{
    size_t length = 0;
    while (length < RTOS_TRACE_LABEL_BYTES - 1U && name[length] != '\0') {
        ++length;
    }
    if (length == RTOS_TRACE_LABEL_BYTES - 1U) {
        size_t lead = length - 1U;
        while (lead > 0U && ((unsigned char)name[lead] & 0xc0U) == 0x80U) {
            --lead;
        }
        const unsigned char byte = (unsigned char)name[lead];
        const size_t width = byte < 0x80U ? 1U : byte < 0xe0U ? 2U : byte < 0xf0U ? 3U : 4U;
        if (length - lead < width) {
            length = lead;
        }
    }
    return length;
}

static void trace_write(rtos_trace_kind_t kind, uint32_t task_id, const char *name)
{
    const size_t length = label_length(name);
    /* Serialize markers against PendSV without changing the caller's IRQ mask. */
    const uint32_t primask = __get_PRIMASK();
    __disable_irq();
    const uint32_t tick = TIM5->CNT;
    const uint32_t seq = rtos_trace_buffer.published + 1U;
    volatile trace_record_t *const record =
        &rtos_trace_buffer.records[(seq - 1U) & (RTOS_TRACE_CAPACITY - 1U)];

    /* Invalidate the old slot's sequence before touching its payload. The
     * reader must still guard the oldest slot against an in-flight overwrite. */
    record->seq = seq;
    record->tick = tick;
    record->task_id = task_id;
    record->kind = (uint32_t)kind;
    size_t i = 0;
    for (; i < length; ++i) {
        record->label[i] = name[i];
    }
    for (; i < RTOS_TRACE_LABEL_BYTES; ++i) {
        record->label[i] = '\0';
    }
    __DMB();
    rtos_trace_buffer.published = seq;
    __set_PRIMASK(primask);
}

void rtos_trace_switch(rtos_trace_kind_t kind, uint32_t task_id, const char *name)
{
    trace_write(kind, task_id, name);
}

void rtos_trace_marker(const char *name)
{
    trace_write(RTOS_TRACE_MARKER, 0U, name);
}
