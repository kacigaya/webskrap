"""GPU backend selection for Chromium launches."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from webskrap.config.models import GpuBackend
from webskrap.errors import (
    ErrorCode,
    WebSkrapError,
)

#: Where the Vulkan loader looks for driver manifests on Linux.
VULKAN_ICD_DIRS = (
    Path("/usr/share/vulkan/icd.d"),
    Path("/usr/local/share/vulkan/icd.d"),
    Path("/etc/vulkan/icd.d"),
)


def lavapipe_available() -> bool:
    """True when Mesa's software Vulkan driver (lavapipe) is installed."""
    if not sys.platform.startswith("linux"):
        return False
    if os.environ.get("VK_DRIVER_FILES") or os.environ.get("VK_ICD_FILENAMES"):
        # An explicit driver list is the caller's choice; trust it.
        return True
    return any(
        any(directory.glob("lvp_icd*.json")) for directory in VULKAN_ICD_DIRS if directory.is_dir()
    )


DRM_CLASS_DIR = Path("/sys/class/drm")
DRI_DEVICE_DIR = Path("/dev/dri")
NVIDIA_DEVICE = Path("/dev/nvidia0")
#: Kernel drivers whose render node is a virtual machine's or a test device.
VIRTUAL_GPU_DRIVERS = frozenset(
    {"virtio-pci", "virtio_gpu", "vmwgfx", "vboxvideo", "qxl", "vgem", "faux_driver"}
)


def hardware_gpu_available() -> bool:
    """True when this process can use a GPU: PCI, or part of an ARM chip.

    Judged by the driver of each render node, since the GPU of an ARM chip
    has no PCI vendor to read. A container sees the host's nodes in sysfs, so
    the device must also be there and open to this user.
    """
    if NVIDIA_DEVICE.exists():
        return True
    for node in DRM_CLASS_DIR.glob("renderD*"):
        driver = node / "device" / "driver"
        if (
            driver.exists()
            and driver.resolve().name not in VIRTUAL_GPU_DRIVERS
            and os.access(DRI_DEVICE_DIR / node.name, os.R_OK | os.W_OK)
        ):
            return True
    return False


def effective_gpu(gpu: GpuBackend, *, virtual_display: bool) -> GpuBackend:
    """Return the GL backend a launch uses for the requested ``gpu``.

    Headed Chrome on a GPU-less Linux host has no WebGL, but its error names
    the software renderer, so ``auto`` under a virtual display becomes
    ``off`` there.
    """
    if (
        gpu is GpuBackend.AUTO
        and virtual_display
        and sys.platform.startswith("linux")
        and not hardware_gpu_available()
    ):
        return GpuBackend.OFF
    return gpu


def require_lavapipe() -> None:
    """Raise ``browser_launch`` unless Mesa's lavapipe driver is installed.

    Without the driver Chromium does not fall back: WebGL just disappears,
    which is not what a caller asking for Mesa wanted.
    """
    if not lavapipe_available():
        msg = (
            "gpu='mesa' needs Linux with Mesa's lavapipe Vulkan driver. "
            "Install it (Debian/Ubuntu: apt install mesa-vulkan-drivers)"
        )
        raise WebSkrapError(msg, code=ErrorCode.BROWSER_LAUNCH)
