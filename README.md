# STM32 RTOS Trace

Record FreeRTOS task switches, sensor values, and application timings on an STM32 over ST-LINK. Start tracing from STM32CubeIDE and inspect the recording in a browser with [Perfetto](https://ui.perfetto.dev/).

- [Setup and usage](INSTRUCTIONS.md)
- [Implementation and limits](IMPLEMENTATION.md)

## Log values and time a function

After [adding the firmware recorder](INSTRUCTIONS.md#1-add-the-recorder-to-your-firmware), declare channels once at file scope (for example, in the `USER CODE BEGIN 0` block in `main.c`):

```c
#include "rtos_trace.h"

#define APP_TRACE_CHANNELS(COUNTER, SPAN)                       \
    COUNTER(TRACE_JOYSTICK_X, "Joystick X", "ADC counts")       \
    COUNTER(TRACE_JOYSTICK_Y, "Joystick Y", "ADC counts")       \
    SPAN(TRACE_DISPLAY_UPDATE, "Display update")

RTOS_TRACE_DEFINE_CHANNELS(APP_TRACE_CHANNELS);
```

Add one entry per channel:

| Entry | Arguments |
| --- | --- |
| `COUNTER(id, title, unit)` | Plot a numeric value. `id` is the C identifier you pass to `rtos_trace_sample_data()`. `title` is the Perfetto track name. `unit` is the label for the values (for example, `"ADC counts"`); use `""` for no unit. |
| `SPAN(id, title)` | Time a block of work. Pass the same `id` to `rtos_trace_span_begin()` and `rtos_trace_span_end()`. `title` labels the span in Perfetto. There is no unit argument; Perfetto displays the elapsed time. |

Choose a unique C identifier for each `id` and leave it unquoted. Use quoted strings for titles (up to 47 UTF-8 bytes) and units (up to 15). End each continued line with `\`, with no trailing spaces.

`COUNTER` and `SPAN` are parameters of the list macro; you don't define them yourself. Call `RTOS_TRACE_DEFINE_CHANNELS(APP_TRACE_CHANNELS)` once with the name of your list. It assigns the numeric IDs and records the track names and units in the ELF.

Log the values **after** your joystick task has read a valid X/Y pair:

```c
rtos_trace_sample_data(TRACE_JOYSTICK_X, x);
rtos_trace_sample_data(TRACE_JOYSTICK_Y, y);
```

In the display task, wrap the call you want to time:

```c
rtos_trace_span_begin(TRACE_DISPLAY_UPDATE);
ssd1306_UpdateScreen();
rtos_trace_span_end(TRACE_DISPLAY_UPDATE);
```

The samples appear as counter plots. The display span measures elapsed time, including any preemption. Begin and end a span in the same task. Rebuild and flash the firmware, then record using its matching ELF so Perfetto gets the channel names and units.
