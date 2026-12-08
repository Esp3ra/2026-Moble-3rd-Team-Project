"""Run the live UNO sketch against inert Arduino I/O and a test-only profile."""

from pathlib import Path
import shutil
import subprocess
import tempfile

TESTS = Path(__file__).resolve().parent
SKETCH = TESTS.parent / "RobotWorkSimulation"
SCENARIOS = ("late-heartbeat", "late-sync", "expired-dispense", "timely-heartbeat",
             "clamp-cycle", "pause-close", "pause-open", "watchdog-close", "watchdog-open")


def main():
    compiler = shutil.which("g++") or shutil.which("clang++") or shutil.which("cl")
    if not compiler:
        raise SystemExit("A C++17 compiler (g++, clang++, or cl) is required.")
    with tempfile.TemporaryDirectory(prefix="line-firmware-test-") as temporary:
        folder = Path(temporary)
        shutil.copyfile(SKETCH / "RobotWorkSimulation.ino", folder / "RobotWorkSimulation.ino")
        profile = (SKETCH / "hardware_profile.h").read_text(encoding="utf-8-sig")
        settings = dict(PUSH_MS=10, RETRACT_MS=10, REVERSAL_MS=10, TRAVEL_LIMIT_MS=10000,
                        HEARTBEAT_LIMIT_MS=2000, SENSOR_FILTER_MS=20, STEP_HALF_PERIOD_US=80)
        profile = profile.replace("TIMING_PROFILE_APPROVED = false", "TIMING_PROFILE_APPROVED = true")
        for name, value in settings.items():
            profile = profile.replace(f"constexpr unsigned long {name} = 0;",
                                      f"constexpr unsigned long {name} = {value};")
        (folder / "hardware_profile.h").write_text(profile, encoding="utf-8")
        test = TESTS / "pallet_transfer_test.cpp"
        executable = folder / "pallet_transfer_test.exe"
        if Path(compiler).stem.lower() == "cl":
            arguments = ["/nologo", "/EHsc", "/std:c++17", "/I" + str(TESTS), "/I" + str(folder),
                         str(test), "/Fe" + str(executable), "/Fo" + str(folder / "pallet_transfer_test.obj")]
        else:
            arguments = ["-std=c++17", "-I", str(TESTS), "-I", str(folder), str(test), "-o", str(executable)]
        subprocess.run([compiler, *arguments], check=True, cwd=folder)
        for scenario in SCENARIOS:
            subprocess.run([str(executable), scenario], check=True)
            print(f"PASS: {scenario}", flush=True)


if __name__ == "__main__":
    main()
