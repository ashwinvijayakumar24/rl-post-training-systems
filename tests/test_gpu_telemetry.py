from pts.obs.gpu_telemetry import SW_THERMAL, GPUTelemetry, thermal_frac


def test_sample_without_nvml_is_none_or_list():
    s = GPUTelemetry().sample()  # a laptop has no NVML; a GPU node returns one dict per GPU
    assert s is None or (isinstance(s, list) and all("sm_mhz" in g for g in s))


def test_thermal_frac_counts_steps_with_any_slowed_gpu():
    ok = [{"gpu": 0, "slowdown": False}, {"gpu": 1, "slowdown": False}]
    hot = [{"gpu": 0, "slowdown": False}, {"gpu": 1, "slowdown": True, "reasons": SW_THERMAL}]
    assert thermal_frac([ok, hot, None, hot, ok]) == 0.5
    assert thermal_frac([None, None]) is None
