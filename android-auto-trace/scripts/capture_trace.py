#!/usr/bin/env python3
"""Capture Android Perfetto trace via adb."""

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

# Get the directory where this script is located
SCRIPT_DIR = Path(__file__).parent
CONFIG_DIR = SCRIPT_DIR.parent / "configs"
DEFAULT_CONFIG = CONFIG_DIR / "default_config.txt"


def load_config(config_path=None):
    """Load perfetto config template from file."""
    if config_path is None:
        config_path = DEFAULT_CONFIG

    if not os.path.exists(config_path):
        print(f"Config file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    with open(config_path, 'r') as f:
        return f.read()


def add_atrace_categories(config, categories):
    """Add additional atrace categories to the config."""
    if not categories:
        return config

    lines = [f'      atrace_categories: "{cat}"' for cat in categories]
    insert = '\n'.join(lines)
    new_config = config.replace(
        '      atrace_apps: "*"',
        insert + '\n      atrace_apps: "*"'
    )
    if new_config == config:
        print("Warning: atrace_apps not found in config, categories not injected", file=sys.stderr)
    return new_config



def run_adb(args, check=True):
    cmd = ["adb"] + args
    result = subprocess.run(cmd, capture_output=True, text=True)
    if check and result.returncode != 0:
        print(f"adb error: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)
    return result


def calculate_buffer_size(duration_secs):
    """Calculate appropriate buffer size based on capture duration.
    
    Rule of thumb:
    - ~5-10 MB per second for comprehensive tracing
    - Minimum 64 MB, maximum 512 MB
    """
    # Estimate ~8MB per second for comprehensive tracing
    estimated_mb = duration_secs * 8
    
    # Clamp between 64MB and 512MB
    buffer_mb = max(64, min(512, estimated_mb))
    
    # Convert to KB (perfetto uses KB)
    buffer_kb = buffer_mb * 1024
    
    return buffer_kb


def check_environment(output_file):
    """Check if the environment is ready for trace capture."""
    # Check if adb is available
    try:
        result = subprocess.run(["adb", "version"], capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            print("Error: adb is not installed or not in PATH", file=sys.stderr)
            sys.exit(1)
    except FileNotFoundError:
        print("Error: adb command not found. Please install Android SDK Platform Tools.", file=sys.stderr)
        sys.exit(1)
    except subprocess.TimeoutExpired:
        print("Error: adb command timed out", file=sys.stderr)
        sys.exit(1)
    
    # Check if device is connected
    result = run_adb(["devices"], check=False)
    devices = [line for line in result.stdout.splitlines() if '\tdevice' in line]
    if not devices:
        print("Error: No Android device connected. Please connect a device via USB or use 'adb connect'.", file=sys.stderr)
        sys.exit(1)
    
    print(f"✓ Device connected: {devices[0].split()[0]}")
    
    # Check for stale perfetto/simpleperf processes
    try:
        stale_check = subprocess.run(
            ["adb", "shell", "ps -A | grep -E '(perfetto|simpleperf|traced)' | grep -v grep"],
            capture_output=True,
            text=True,
            timeout=5
        )
        if stale_check.stdout.strip():
            print("⚠ Stale tracing processes detected. If capture fails, run:")
            print("  adb shell pkill -9 simpleperf")
            print("  adb shell pkill -9 perfetto")
            print("  adb shell pkill -9 traced")
            print("  adb shell pkill -9 traced_probes")
            print("  sleep 2")
    except Exception:
        pass  # Process check is optional, don't fail if it doesn't work
    
    # Check SELinux status and warn if enforcing
    try:
        selinux_result = subprocess.run(
            ["adb", "shell", "getenforce"],
            capture_output=True,
            text=True,
            timeout=5
        )
        selinux_status = selinux_result.stdout.strip()
        if selinux_status == "Enforcing":
            print("⚠ SELinux is Enforcing. If trace capture fails, run:")
            print("  adb root")
            print("  adb shell setenforce 0")
    except Exception:
        pass  # SELinux check is optional, don't fail if it doesn't work
    
    # Check if output directory exists and is writable
    output_dir = os.path.dirname(os.path.abspath(output_file))
    if not os.path.exists(output_dir):
        print(f"Error: Output directory does not exist: {output_dir}", file=sys.stderr)
        sys.exit(1)
    if not os.access(output_dir, os.W_OK):
        print(f"Error: Output directory is not writable: {output_dir}", file=sys.stderr)
        sys.exit(1)
    
    return True


def capture_trace(duration_secs, output_file, config_path=None, categories=None):
    # Check environment before starting
    print("Checking environment...")
    check_environment(output_file)

    # Ensure trace directory exists on device
    print("Ensuring trace directory exists on device...")
    run_adb(["shell", "mkdir -p /data/misc/perfetto-traces"], check=False)
    run_adb(["shell", "rm -f /data/misc/perfetto-traces/trace"], check=False)

    config_template = load_config(config_path)
    
    # Calculate buffer size based on duration
    buffer_size_kb = calculate_buffer_size(duration_secs)
    print(f"Buffer size: {buffer_size_kb // 1024} MB (for {duration_secs}s capture)")
    
    config = config_template.replace("{duration_ms}", str(duration_secs * 1000))
    config = config.replace("{buffer_size_kb}", str(buffer_size_kb))

    if categories:
        print(f"Adding custom atrace categories: {', '.join(categories)}")
        config = add_atrace_categories(config, categories)

    local_config = "/tmp/perfetto_config.txt"
    with open(local_config, 'w') as f:
        f.write(config)

    print("Pushing config to device...")
    run_adb(["push", local_config, "/data/local/tmp/perfetto_config.txt"])
    device_config = "/data/local/tmp/perfetto_config.txt"

    print(f"Starting perfetto capture for {duration_secs}s...")
    print(f"Capturing... (wait ~{duration_secs}s)")
    proc = subprocess.run(
        ["adb", "shell", "perfetto", "--txt", "-c", device_config],
        capture_output=True,
        text=True,
        timeout=duration_secs + 30
    )

    if proc.returncode != 0:
        print(f"perfetto failed: {proc.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    print(f"Pulling trace to {output_file}...")
    run_adb(["pull", "/data/misc/perfetto-traces/trace", output_file])

    size = os.path.getsize(output_file)
    if size > 0:
        output_path = os.path.abspath(output_file)
        print(f"\n✓ Trace captured successfully!")
        print(f"  Location: {output_path}")
        print(f"  Size: {size / 1024 / 1024:.2f} MB")
    else:
        print("Trace file is empty.", file=sys.stderr)
        sys.exit(1)


def get_temp_trace_path():
    """Get a temporary path for storing trace files."""
    import tempfile
    temp_dir = tempfile.gettempdir()
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    return os.path.join(temp_dir, f"trace_{timestamp}.perfetto-trace")


def main():
    parser = argparse.ArgumentParser(description="Capture Android Perfetto trace")
    parser.add_argument("-d", "--duration", type=int, default=10, help="Duration in seconds")
    parser.add_argument("-o", "--output", default=None, help="Output file (default: temp directory with timestamp)")
    parser.add_argument("-c", "--config", default=None, help="Path to perfetto config template")
    parser.add_argument(
        "--categories",
        nargs='+',
        default=None,
        help="Additional atrace categories to capture (e.g., --categories dalvikviktime my_custom_tag)"
    )
    args = parser.parse_args()
    
    # Use temp directory if no output specified
    if args.output is None:
        args.output = get_temp_trace_path()
        print(f"No output file specified, using temp directory: {args.output}\n")
    
    capture_trace(args.duration, args.output, args.config, args.categories)


if __name__ == "__main__":
    main()
