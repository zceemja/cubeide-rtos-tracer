import argparse
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import socket
import sys
from time import monotonic, sleep
import webbrowser

from elftools.common.exceptions import ELFError
from fastapi import FastAPI, HTTPException, Request as HTTPRequest
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
import uvicorn

from .capture import Controller, Request
from .probe import ProbeError, Ring, connect, project_image, trace_image

ASSETS = Path(__file__).with_name("static")


def create_app(controller: Controller) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app):
        controller.thread.start()
        try:
            yield
        finally:
            await asyncio.to_thread(controller.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def protect_controls(request: HTTPRequest, call_next):
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin and origin != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail": "Cross-origin recording control denied"}, status_code=403)
        return await call_next(request)

    @app.get("/")
    def index():
        return FileResponse(ASSETS / "index.html")

    @app.get("/static/{filename}")
    def asset(filename: str):
        if filename not in ("capture.css", "capture.js"):
            raise HTTPException(404)
        return FileResponse(ASSETS / filename)

    @app.get("/api/status")
    def status():
        return controller.status()

    @app.post("/api/start")
    def start(request: Request):
        try:
            controller.start(request)
        except ValueError as ex:
            raise HTTPException(409, str(ex)) from ex
        return controller.status()

    def finish(cancel: bool):
        try:
            controller.stop(cancel=cancel)
        except ValueError as ex:
            raise HTTPException(409, str(ex)) from ex
        return controller.status()

    @app.post("/api/stop")
    def stop():
        return finish(False)

    @app.post("/api/cancel")
    def cancel():
        return finish(True)

    @app.get("/api/trace")
    def trace():
        path = controller.completed_path()
        if path is None:
            raise HTTPException(404, "No completed capture")
        return FileResponse(path, filename=path.name, media_type="application/octet-stream",
                            headers={"Cache-Control": "no-store"})

    return app


async def serve(controller: Controller, port: int, open_browser: bool) -> None:
    app = create_app(controller)
    with socket.create_server(("127.0.0.1", port)) as listener:
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
        announcement = f"RTOS Trace web UI: {url}"
        # Publish to the debugger console while we still own the Tcl socket.
        # Uvicorn starts the capture thread in the app lifespan.
        await asyncio.to_thread(controller.tcl.command, f"echo {{{announcement}}}")
        server = uvicorn.Server(uvicorn.Config(app, access_log=False))

        async def monitor():
            while not server.started and not server.should_exit:
                await asyncio.sleep(0.02)
            if not server.started:
                return
            print(announcement, flush=True)
            if open_browser:
                try:
                    if not await asyncio.to_thread(webbrowser.open, url):
                        print("Could not open a browser; use the URL above", file=sys.stderr)
                except (OSError, webbrowser.Error) as ex:
                    print(f"Could not open a browser: {ex}", file=sys.stderr)
            while not server.should_exit and not controller.disconnected.is_set():
                await asyncio.sleep(0.1)
            if controller.disconnected.is_set():
                print("OpenOCD session ended; stopping RTOS Trace", file=sys.stderr, flush=True)
                server.should_exit = True

        task = asyncio.create_task(monitor())
        try:
            await server.serve(sockets=[listener])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def endpoint(value: str) -> tuple[str, int]:
    host, separator, port = value.rpartition(":")
    if separator and host in ("127.0.0.1", "localhost") and port.isdecimal() and 0 < int(port) <= 65535:
        return host, int(port)
    raise argparse.ArgumentTypeError("expected a loopback HOST:PORT")


def main() -> int:
    parser = argparse.ArgumentParser(description="Record FreeRTOS task switches via CubeIDE's OpenOCD session")
    parser.add_argument("--project", type=Path, help="override the CubeIDE project directory (OpenOCD or cwd by default)")
    image = parser.add_mutually_exclusive_group()
    image.add_argument("--elf", type=Path, help="ELF path, absolute or relative to the project")
    image.add_argument("--build-config", help="CubeIDE output directory, e.g. Debug")
    parser.add_argument("--openocd-tcl", type=endpoint, default="127.0.0.1:6666")
    parser.add_argument("--wait-ready", action="store_true", help="wait for the CubeIDE post-download signal")
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--port", type=int, default=0, help="local web port (default: automatic)")
    parser.add_argument("--output-dir", type=Path, help="capture directory (default: .rtos-trace under the CubeIDE project)")
    options = parser.parse_args()
    client = None
    try:
        deadline = monotonic() + 45
        client = connect(options.openocd_tcl, wait_ready=options.wait_ready, timeout=45)
        directory = options.project
        if directory is None and options.wait_ready:
            project_path = client.query("set rtos_trace_project").rstrip("\r\n")
            directory = Path(project_path)
            if not directory.is_absolute():
                raise ProbeError("The OpenOCD config did not publish an absolute rtos_trace_project path")
        directory = directory or Path.cwd()
        project, elf = project_image(directory, options.elf, options.build_config)
        address, size, channels = trace_image(elf)
        while True:
            try:
                Ring(client, address, size, channels)
                break
            except ProbeError:
                if not options.wait_ready or monotonic() >= deadline:
                    raise
                sleep(0.1)
        output = options.output_dir or directory / ".rtos-trace"
        controller = Controller(client, address, size, project, elf, output, channels)
        asyncio.run(serve(controller, options.port, options.open_browser))
    except (OSError, ValueError, SyntaxError, ELFError, ProbeError) as ex:
        print(f"rtos-trace: {ex}", file=sys.stderr)
        return 1
    finally:
        if client is not None:
            client.close()
    return 0
