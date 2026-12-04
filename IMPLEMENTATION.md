# Implementation and limits

For setup and day-to-day use, see [INSTRUCTIONS.md](INSTRUCTIONS.md).

## Tested configuration

The hardware workflow was verified on Linux with STM32CubeIDE 1.19, its bundled GDB and OpenOCD, and a NUCLEO-F401RE with the onboard ST-LINK/V2.1. The workshop project used FreeRTOS V10.3.1, the single-core GCC Cortex-M4F port, and the CubeMX CMSIS-RTOS v2 wrapper. The setup guide gives the corresponding launch fields for Windows and macOS; the complete launch-group workflow has not been hardware-tested on those hosts.

## Timer and board requirements

- The [firmware example](examples/stm32f401/rtos_trace.c) owns **TIM5**. Leave it unconfigured in CubeMX and unused by HAL, PWM, or any other peripheral. In the workshop, TIM9 is the HAL time base and SysTick is the FreeRTOS tick. FreeRTOS software timers are independent of TIM5.
- The workshop runs HCLK at 84 MHz and divides APB1 by two. PCLK1 is 42 MHz; TIM5 gets 84 MHz, so a prescaler of 83 makes its 32-bit counter run at 1 MHz. The example assumes twice PCLK1. For a different clock tree, verify the actual timer multiplier and change the calculation if needed. The timer input must divide exactly to 1 MHz with a valid prescaler. This clock does not account for deep-sleep time or clock changes.
- The 256-record ring uses 8,208 bytes of static RAM, outside the FreeRTOS heap. Task and marker labels have 15 bytes of UTF-8 payload. Check SRAM headroom before increasing the ring capacity.
- The macros use `pxCurrentTCB->uxTCBNumber` and `pxCurrentTCB->pcTaskName` at FreeRTOS's existing switch call sites. Verify the hook context and TCB fields when adapting to another kernel version. The recorder assumes a single core and must not share the switch macros with another trace provider. Other boards need their own timer setup, OpenOCD target config, and debugger access to RAM without halting the CPU.

## Data path

```mermaid
flowchart LR
    RTOS[FreeRTOS switch hooks] --> RAM[Target RAM trace ring]
    RAM -->|ST-LINK over SWD| OCD[CubeIDE's OpenOCD]
    OCD -->|Loopback Tcl RPC| Host[Python recorder]
    Host -->|Completed .pftrace| UI[Embedded Perfetto]
```

The firmware writes little-endian records to `rtos_trace_buffer`. A 16-byte header holds a magic value, capacity, tick frequency, and the latest published sequence number. Each 32-byte record holds a sequence number, target tick, task ID, event kind, and 16-byte payload. Task switches and markers use a label; samples and span edges use a numeric channel ID, with an additional signed 32-bit value for samples. The writer preserves the interrupt mask and publishes the sequence only after the record is written and a memory barrier has run. It never waits for the host.

`RTOS_TRACE_DEFINE_CHANNELS` generates channel IDs and the `rtos_trace_channels` table in a non-allocated ELF section that survives GNU Arm `--gc-sections`. The host reads the table once; channel names and units do not occupy target memory or travel over SWD. Task-only firmware without a table still works.

OpenOCD publishes `rtos_trace_project` from the project-local config path. The debugger's post-download command sets `rtos_trace_ready`. The host waits for that flag and the initialized trace header, reads the project name from `.project`, and resolves `Debug/<project-name>.elf`. If the artifact is named differently, use `--elf` instead of `--build-config`. The ELF symbol table supplies the RAM address and buffer size; keep it in the ELF used for capture.

The recorder shares the IDE's OpenOCD instance. GDB uses port `3333`; the recorder uses Tcl RPC on loopback port `6666`. The reader batches RAM reads, checks publication again after each batch to detect overwritten records, and marks gaps rather than drawing task slices across them. Stop the parent launch group to close the debug connection and recorder. Do not start a second OpenOCD for the same probe.

Idle checks return an empty Tcl result. Data queries bypass OpenOCD's console echo without changing the global log level. At startup the recorder writes the bound web URL to both the OpenOCD and recorder consoles.

## Capture and visualization

[`capture.py`](src/rtos_trace/capture.py) implements manual, timed, and triggered recording. It caps retained records at 200,000 per capture. The trigger matches an exact switch-in or marker name, and the selected window uses the event's target timestamp with a rolling pre-trigger buffer. Time limits are checked on the host between polls, so the capture can extend slightly beyond the requested duration. A finite target ring can overrun if events are generated faster than OpenOCD drains them.

[`trace.py`](src/rtos_trace/trace.py) exports matched switch-in/out pairs as Perfetto `TrackEvent` slices, samples as counters, and matched application span edges on per-task tracks. An application span measures elapsed time, including any time its task was preempted. Task slices show **scheduled intervals**, not interrupt-adjusted execution time or the reason a task blocked. Neither kind of slice is drawn across a capture boundary or a dropped-event gap if its edges cannot be paired.

FastAPI serves the browser page and finished trace files on loopback. The page passes a finished `.pftrace` to the hosted Perfetto iframe; it does not stream the timeline live or upload the trace. The embedded viewer needs network access; the file remains downloadable if it cannot load.

## Local development launch

To run from a local checkout instead of GitHub, use `uv` as the External Tools program and set its arguments to `run --project "/absolute/path/to/checkout" rtos-trace --build-config Debug --wait-ready --open-browser`. The example below shows the same Program dialog with a Linux `env` launcher and `RTOS_TRACE_HOME` pointing at the checkout.

When testing uncommitted firmware or recorder changes together, use this editable launch, not `uvx --from <local checkout>` (which can reuse an installed build) or the GitHub `uvx` command (which only sees published commits). Restart the launch and use the newly printed URL; refreshing an old page does not restart the recorder.

![CubeIDE External Tools Program dialog showing a local-checkout launch](images/cubeide-recorder.png)
