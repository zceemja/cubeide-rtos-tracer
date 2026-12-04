# Set up STM32 RTOS Trace

Start with a CubeIDE project that already builds and runs FreeRTOS tasks on a **NUCLEO-F401RE**. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and connect the board using a USB data cable. Reserve **TIM5** for tracing; if your project already uses it or has a different clock setup, see [Timer and board requirements](IMPLEMENTATION.md#timer-and-board-requirements) before continuing.

## 1. Add the recorder to your firmware

Copy the three files into your CubeIDE project and refresh it:

| File | Destination |
| --- | --- |
| [`rtos_trace.c`](examples/stm32f401/rtos_trace.c) | `Core/Src/rtos_trace.c` |
| [`rtos_trace.h`](examples/stm32f401/rtos_trace.h) | `Core/Inc/rtos_trace.h` |
| [`rtos_trace_openocd.cfg`](examples/stm32f401/rtos_trace_openocd.cfg) | Project root, next to `.ioc` |

In `FreeRTOSConfig.h`, make sure `configUSE_TRACE_FACILITY` is `1`. Set it in the `.ioc` FreeRTOS settings if you regenerate code. Paste these snippets **inside** the existing user-code blocks:

**`USER CODE BEGIN Includes`**

```c
#ifndef __ASSEMBLER__
#include "rtos_trace.h"
#endif
```

**`USER CODE BEGIN Defines`**

```c
#define traceTASK_SWITCHED_IN() \
    rtos_trace_switch(RTOS_TRACE_SWITCH_IN, pxCurrentTCB->uxTCBNumber, pxCurrentTCB->pcTaskName)
#define traceTASK_SWITCHED_OUT() \
    rtos_trace_switch(RTOS_TRACE_SWITCH_OUT, pxCurrentTCB->uxTCBNumber, pxCurrentTCB->pcTaskName)
```

In `main.c`, add `#include "rtos_trace.h"` to the user includes. Add `rtos_trace_init();` just after `SystemClock_Config()` and before creating tasks, in the `SysInit` user block. To trigger on a named point in your code, optionally add `rtos_trace_marker("display_cycle");` to a task. Build with **Debug** selected.

## 2. Create the debugger launch

Open **Run → Debug Configurations… → STM32 C/C++ Application** and create `RTOS Trace - OpenOCD`.

- **Main:** Select your project and `Debug/<project-name>.elf`. Enable auto build and leave **Build (if required) before launching** enabled in **Preferences → Run/Debug → Launching**.
- **Debugger:** Select **ST-LINK (OpenOCD)** and **Autostart local GDB server**, port `3333`. Under **Configuration Script**, select **User Defined** and enter `${ProjDirPath}/rtos_trace_openocd.cfg`. Leave SWV off.

![CubeIDE Debugger tab with the User Defined script selected](images/cubeide-openocd.png)

In **Startup**, set these fields and click **Apply**:

| Setting | Value |
| --- | --- |
| Initialization Commands | `monitor reset halt` |
| Load Image and Symbols | Select your ELF; enable **Download** and **Load symbols** |
| Runtime Options | Uncheck **Set breakpoint at**; check **Resume** |
| Run Commands | `monitor set rtos_trace_ready 1` |

If separate built-in **Reset** and **Halt** checkboxes are shown, leave them off.

![CubeIDE Startup tab with the commands, ELF and Resume setting](images/cubeide-startup.png)

## 3. Add the recorder program

Open **Run → External Tools → External Tools Configurations… → Program** and create `RTOS Trace - Recorder`.

| Field | Value |
| --- | --- |
| Location | Browse to `uvx.exe` on **Windows** (`where.exe uvx`), or `uvx` on **Linux/macOS** (`command -v uvx`) |
| Working Directory | Leave blank |
| Arguments | Paste the line below, replacing `OWNER/REPO` with this project's GitHub owner and repository name |

```text
--from git+https://github.com/OWNER/REPO.git rtos-trace --build-config Debug --wait-ready --open-browser
```

In **Build**, turn off **Build before launch** for the recorder. In **Common**, enable **Allocate console** and **Launch in background**, then click **Apply**.

## 4. Create the one-click launch group

Open **Run → Debug Configurations… → Launch Group** and create `RTOS Trace`. Add these entries in order:

| Launch | Mode | Post-launch action |
| --- | --- | --- |
| `RTOS Trace - OpenOCD` | **Debug** | **None** |
| `RTOS Trace - Recorder` | **Run** | **None** |

Leave **Adopt launch if already running** off. In **Common → Display in favorites menu**, check **Debug**, then click **Apply**.

![CubeIDE Launch Group with the debugger first and recorder second](images/cubeide-launch-group.png)

## 5. Record a trace

1. Choose **RTOS Trace** from the Debug toolbar dropdown. If the browser doesn't open, use the URL printed in the recorder console.
2. Select **Timed**, enter `5` seconds, and click **Start capture**. The finished trace opens in Perfetto. Use **Download .pftrace** to save a copy; captures are also stored in the project's `.rtos-trace/` folder.
3. Use **Manual** to stop when you choose, or enter a time limit to stop automatically. Use **Triggered** to capture around a task switch-in or a named marker.
4. In the **Debug** view, select the **parent Launch Group** and click **Terminate**.

![A finished FreeRTOS capture in the browser's Perfetto timeline](images/trace-page.png)

If the launch fails, check the recorder console and ensure no other debug session owns ST-LINK. On Linux, install the ST-LINK udev rules if the probe is inaccessible. See [Implementation and limits](IMPLEMENTATION.md) for the tested setup and capture limits.
