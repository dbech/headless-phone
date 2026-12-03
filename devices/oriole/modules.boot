# Essential first-stage modules for Google Pixel 6 (oriole / GS101).
# Shares the exact GS101 raviole first-stage module set with raven.
# initramfs/build.sh resolves full transitive dependency closure from modules.dep.
#
# Includes full SoC clocks/PMIC/IOMMU/ACPM/UFS + complete USB-C/TCPCI/charger
# stack (including max20339 OVP, google-cpm, pca9468, max77729/max77759 so
# tcpci_max77759 never stalls in -EPROBE_DEFER).
#
# Excludes display/DRM/panels, modem (cpif), AoC audio/sensors, touch/fingerprint,
# NFC/GPS, debug-test traps, and watchdogs (loaded by Debian in Stage 2).

# Core SoC clocks, pinctrl, PMU, ACPM, power domains, DMA, IOMMU, S2MPU, SLC
gs-chipid.ko
ect_parser.ko
cmupmucal.ko
clk_exynos_gs.ko
pinctrl-exynos-gs.ko
exynos-pmu-if.ko
exynos-pd_el3.ko
exynos-pd_hsi0.ko
gs_acpm.ko
exynos_mct.ko
exynos-pm.ko
exynos-cpupm.ko
exynos-cpuhp.ko
exynos-pd.ko
exynos_pm_qos.ko
exynos-dm.ko
exynos_devfreq.ko
exynos-acme.ko
bts.ko
slc_pt.ko
slc_dummy.ko
slc_acpm.ko
slc_pmon.ko
itmon.ko
eh.ko
pl330.ko
samsung-dma.ko
s2mpu.ko
samsung_iommu.ko
samsung-iommu-group.ko
samsung-secure-iova.ko
samsung_dma_heap.ko
gsa.ko
exyswd-rng.ko

# Buses & PMICs (I2C/SPI regulators, GPIOs, RTC)
i2c-exynos5.ko
i2c-acpm.ko
spi-s3c64xx.ko
pmic_class.ko
s2mpg10-mfd.ko
s2mpg11-mfd.ko
s2mpg10-regulator.ko
s2mpg11-regulator.ko
s2mpg1x-gpio.ko
rtc-s2mpg10.ko
max77826-gs-regulator.ko

# UFS storage (14700000.ufs)
ufs-pixel-fips140.ko
ufs-exynos-gs.ko

# Complete USB-C / Type-C / OVP / Charger / DWC3 (11110000.dwc3) / PHY stack
gvotable.ko
logbuffer.ko
phy-exynos-usbdrd-super.ko
max20339.ko
max77729-pmic.ko
max77729_uic.ko
max77729_charger.ko
max1720x-battery.ko
google-bms.ko
google-battery.ko
max77759-charger.ko
google_tcpci_shim.ko
usb_psy.ko
max77759_helper.ko
bc_max77759.ko
max77759_contaminant.ko
max77779_contaminant.ko
max777x9_contaminant.ko
usbc_cooling_dev.ko
tcpci_max77759.ko
google-charger.ko
google-cpm.ko
pca9468.ko
p9221.ko
dwc3-exynos-usb.ko
xhci-exynos.ko

# Thermal, hardware watchdog, reboot, button combos, and serial console.
# NOTE: s3c2410_wdt.ko MUST load in Stage 1 — GS101 ABL starts the hardware watchdog
# (~180s) before jumping to Linux; loading s3c2410_wdt lets CONFIG_WATCHDOG_HANDLE_BOOT_ENABLED
# pet it automatically until systemd takes over in Stage 2.
s3c2410_wdt.ko
gs_thermal.ko
gs101_spmic_thermal.ko
pixel-reboot.ko
keycombo.ko
exynos_tty.ko
