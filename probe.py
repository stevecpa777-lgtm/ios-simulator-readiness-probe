"""Run one generic iOS simulator probe, then clean up the same device."""

import json
import os
import platform
import re
import shlex
import signal
import subprocess
import time
import uuid

OVERALL_SECONDS = 330
TOOLCHAIN_SECONDS = 12
DISCOVERY_SECONDS = 60
CREATE_SECONDS = 15
BOOT_SECONDS = 180
GETENV_SECONDS = 12
LAUNCH_SECONDS = 12
SHUTDOWN_SECONDS = 8
DELETE_SECONDS = 10
REAP_SECONDS = 2
CLEANUP_RESERVE_SECONDS = SHUTDOWN_SECONDS + DELETE_SECONDS + 2 * REAP_SECONDS + 2

RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-26-5"
DEVICE_TYPE = "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro-Max"
SETTINGS = "com.apple.Preferences"
UDID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")


class ProbeError(Exception):
    """A required command or verification failed."""


def log(event, **fields):
    print(json.dumps({"event": event, **fields}), flush=True)


def run(seconds, phase_deadline, *command):
    started = time.monotonic()
    invocation = shlex.join(command)
    log("command_start", command=invocation, deadline_seconds=seconds)
    stdout = stderr = b""
    if phase_deadline - started < seconds + REAP_SECONDS:
        status = 124
        log("command_not_started", command=invocation, reason="insufficient reserved time")
    else:
        try:
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
            )
        except OSError as error:
            status = 125
            stderr = str(error).encode()
        else:
            command_deadline = started + seconds
            try:
                stdout, stderr = process.communicate(
                    timeout=max(0, command_deadline - time.monotonic())
                )
                status = process.returncode if process.returncode >= 0 else 128 - process.returncode
            except subprocess.TimeoutExpired:
                status = 124
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                reap_deadline = min(command_deadline + REAP_SECONDS, phase_deadline)
                try:
                    stdout, stderr = process.communicate(
                        timeout=max(0, reap_deadline - time.monotonic())
                    )
                except subprocess.TimeoutExpired as error:
                    stdout = error.output or b""
                    stderr = error.stderr or b""
                    process.stdout.close()
                    process.stderr.close()
                    log("reap_timeout", command=invocation)

    # Surrogate escape preserves any non-UTF-8 bytes in the JSON record.
    output = stdout.decode("utf-8", errors="surrogateescape")
    error_output = stderr.decode("utf-8", errors="surrogateescape")
    log(
        "command_result", command=invocation, exit_status=status,
        elapsed_seconds=round(time.monotonic() - started, 3), stdout=output, stderr=error_output,
    )
    return status, output, error_output


def simctl(seconds, phase_deadline, *args):
    return run(seconds, phase_deadline, "xcrun", "simctl", *args)


def require_success(stage, result):
    status, stdout, _ = result
    if status:
        raise ProbeError(f"{stage} exited with status {status}")
    return stdout


def verify_runtime(output):
    try:
        runtimes = json.loads(output)["runtimes"]
        matches = [item for item in runtimes if item["identifier"] == RUNTIME]
        if len(matches) != 1 or matches[0].get("version") != "26.5" or matches[0]["isAvailable"] is not True:
            raise ValueError("expected one available iOS 26.5 runtime")
        if not any(item["identifier"] == DEVICE_TYPE for item in matches[0]["supportedDeviceTypes"]):
            raise ValueError("iPhone 17 Pro Max is absent from the runtime's supported device types")
    except (KeyError, TypeError, ValueError) as error:
        raise ProbeError(f"Runtime inventory rejected: {error}") from error
    log("runtime_verified", runtime=RUNTIME, device_type=DEVICE_TYPE)


def cleanup(udid, deadline):
    shutdown_deadline = deadline - DELETE_SECONDS - REAP_SECONDS
    try:
        shutdown_status, output, errors = simctl(SHUTDOWN_SECONDS, shutdown_deadline, "shutdown", udid)
    finally:
        delete_status, _, _ = simctl(DELETE_SECONDS, deadline, "delete", udid)
    already_shutdown = shutdown_status not in (124, 125) and "current state: Shutdown" in output + errors
    complete = delete_status == 0 and (shutdown_status == 0 or already_shutdown)
    log("cleanup_result", udid=udid, complete=complete, already_shutdown=already_shutdown)
    return complete


def main():
    started = time.monotonic()
    deadline = started + OVERALL_SECONDS
    probe_deadline = deadline - CLEANUP_RESERVE_SECONDS
    udid = None
    ready = False
    cleaned = False
    try:
        architecture = platform.machine()
        log("architecture", value=architecture)
        if architecture != "arm64":
            raise ProbeError("Expected an Apple Silicon runner")
        version = require_success(
            "Toolchain identity", run(TOOLCHAIN_SECONDS, probe_deadline, "xcodebuild", "-version")
        )
        if version.splitlines() != ["Xcode 26.6", "Build version 17F113"]:
            raise ProbeError("Expected Xcode 26.6 build 17F113")
        runtime_inventory = require_success(
            "Runtime discovery", simctl(DISCOVERY_SECONDS, probe_deadline, "list", "runtimes", "-j")
        )
        verify_runtime(runtime_inventory)

        name = f"SimulatorProbe-{uuid.uuid4().hex}"
        result = simctl(CREATE_SECONDS, probe_deadline, "create", name, DEVICE_TYPE, RUNTIME)
        candidate = result[1].rstrip("\r\n")
        if UDID.fullmatch(candidate):
            udid = candidate
            log("device_created", udid=udid)
        require_success("Device creation", result)
        if udid is None:
            raise ProbeError("Device creation did not return a valid UDID")

        require_success("Boot readiness", simctl(BOOT_SECONDS, probe_deadline, "bootstatus", udid, "-b"))
        observed = require_success(
            "Device identity", simctl(GETENV_SECONDS, probe_deadline, "getenv", udid, "SIMULATOR_UDID")
        ).rstrip("\r\n")
        if observed != udid:
            raise ProbeError("SIMULATOR_UDID differs from the created device UDID")
        log("device_verified", udid=udid)

        launched = require_success(
            "Settings launch", simctl(LAUNCH_SECONDS, probe_deadline, "launch", udid, SETTINGS)
        ).rstrip("\r\n")
        pid = re.fullmatch(re.escape(SETTINGS) + r":[ \t]+([1-9][0-9]*)", launched)
        if pid is None:
            raise ProbeError("Settings launch did not return a positive PID")
        log("settings_verified", udid=udid, pid=int(pid[1]))
        ready = True
    except ProbeError as error:
        log("probe_error", message=str(error))
    finally:
        if udid is None:
            log("cleanup_skipped", reason="No valid disposable device UDID was returned")
        else:
            cleaned = cleanup(udid, deadline)

    finished = time.monotonic()
    passed = ready and cleaned and finished <= deadline
    log("probe_result", result="PASS" if passed else "FAIL", readiness=ready,
        cleanup=cleaned, elapsed_seconds=round(finished - started, 3))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
