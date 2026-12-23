# Stage 1 boot modules for Google Pixel 4 (flame / SM8150 mainline).
# All Stage 1 core SoC, PMIC, UFS, USB DWC3, PHY, and configfs ACM drivers are
# compiled built-in (=y) via devices/flame/kernel.fragment, so no out-of-tree
# ramdisk .ko modules are required before switch_root.
