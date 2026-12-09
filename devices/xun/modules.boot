# Xiaomi Redmi Pad SE (xun / SM6225) Stage 1 initramfs boot modules.
# All Stage 1 SM6225 clocks, SPMI PMIC, eMMC (sdhci-msm), USB-C DWC3, and
# configfs CDC ACM drivers are compiled built-in (=y) via devices/xun/kernel.fragment,
# so no kernel modules are required in the vendor_boot ramdisk.
