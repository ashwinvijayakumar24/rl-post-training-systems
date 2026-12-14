"""Per-step GPU clocks, temperature and throttle reasons, so a slow node cannot pass for
a slow method.

On 2026-12-14 one M3 run trained at a third of the speed of its siblings: one of its
H200s sat at 86-89 C with the SM clock at 345-405 MHz (max 1980) and the throttle
reason "SW thermal slowdown". Nothing in the trace showed it. Every step now records,
for each GPU of the job, the SM clock, its maximum, the temperature and the throttle
reasons; ``thermal_frac`` in the analysis is the share of steps with a thermal or
hardware slowdown on any GPU.

Never raises: without NVML (laptop, CPU tests) ``sample()`` returns None.
"""
from __future__ import annotations

import os

# nvmlClocksEventReasons bits that mean the hardware is being held back
SW_THERMAL, HW_SLOWDOWN, HW_THERMAL, HW_POWER_BRAKE = 0x20, 0x08, 0x40, 0x80
SLOWDOWN_MASK = SW_THERMAL | HW_SLOWDOWN | HW_THERMAL | HW_POWER_BRAKE


def job_gpu_ids() -> list[str] | None:
    """The job's GPUs as CUDA_VISIBLE_DEVICES names them (indices or UUIDs)."""
    v = os.environ.get("CUDA_VISIBLE_DEVICES")
    return [x.strip() for x in v.split(",") if x.strip()] if v else None


class GPUTelemetry:
    def __init__(self):
        self.handles: list = []
        try:
            import pynvml

            pynvml.nvmlInit()
            self._nv = pynvml
            ids = job_gpu_ids()
            if ids is None:
                ids = [str(i) for i in range(pynvml.nvmlDeviceGetCount())]
            for x in ids:
                if x.startswith(("GPU-", "MIG-")):
                    self.handles.append(pynvml.nvmlDeviceGetHandleByUUID(x))
                else:
                    self.handles.append(pynvml.nvmlDeviceGetHandleByIndex(int(x)))
        except Exception:
            self.handles = []

    def sample(self) -> list[dict] | None:
        if not self.handles:
            return None
        nv, out = self._nv, []
        try:
            for i, h in enumerate(self.handles):
                get = (getattr(nv, "nvmlDeviceGetCurrentClocksEventReasons", None)
                       or nv.nvmlDeviceGetCurrentClocksThrottleReasons)  # renamed in newer NVML
                reasons = int(get(h))
                out.append({"gpu": i,
                            "sm_mhz": int(nv.nvmlDeviceGetClockInfo(h, nv.NVML_CLOCK_SM)),
                            "sm_max_mhz": int(nv.nvmlDeviceGetMaxClockInfo(h, nv.NVML_CLOCK_SM)),
                            "temp_c": int(nv.nvmlDeviceGetTemperature(h, nv.NVML_TEMPERATURE_GPU)),
                            "reasons": reasons, "slowdown": bool(reasons & SLOWDOWN_MASK)})
        except Exception:
            return None
        return out


def thermal_frac(step_samples: list[list[dict] | None]) -> float | None:
    """Share of steps where any GPU reported a thermal or hardware slowdown."""
    seen = [s for s in step_samples if s]
    if not seen:
        return None
    return sum(any(g.get("slowdown") for g in s) for s in seen) / len(seen)
