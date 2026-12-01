"""Smoke-test the hardware probe. Runs on any machine."""
from ai_studio.hardware import probe, pretty


def test_probe_returns_a_report():
    rep = probe()
    assert rep.cpu.physical_cores >= 1
    assert rep.ram_total_gb > 0
    assert rep.recommended_main_coder
    assert rep.recommended_helper
    assert rep.tier in {
        "cpu_small", "cpu_24gb_plus",
        "gpu_8gb", "gpu_16gb", "gpu_24gb_plus",
    }
    text = pretty(rep)
    assert "CPU" in text and "RAM" in text
