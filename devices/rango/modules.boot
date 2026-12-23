# Essential first-stage modules for Google Pixel 10 Pro Fold (rango / Tensor G5 lga).
# initramfs/build.sh resolves full transitive dependency closure from modules.dep.
#
# Derived from stock GrapheneOS 6.18 vendor_kernel_boot.modules.load for rango.
# Includes core Tensor G5 (rdo) IRQ/mailbox/clocks/resets/pinctrl/SMMUv3/PMIC/SPMI/UFS,
# complete USB-C/TCPCI/BMS/dual-battery/DWC3 stack, hardware watchdog (google_wdt),
# thermal/cpufreq, and reboot/keycombo drivers.
#
# Excludes display/DRM/panels (loaded in Stage 2 so display-off shuts off panels cleanly),
# modem (cpif), AoC DSP/audio/sensors, Wi-Fi 7 (bcmdhd4390), touch/fingerprint, and
# accelerators (buenos/gxp/pvrsrvkm/vpu/lwis) — all loaded in Stage 2 after /vendor mounts.

# CRITICAL: Load hardware watchdog + crash diagnostics FIRST before bus/storage/USB
# drivers so google_wdt immediately takes over DBL's 60s boot watchdog (only depends
# on fixed-clock oscillator + google_gtc + google_timestamp_sync).
google_gtc.ko
google_timestamp_sync.ko
google_wdt.ko
gcdd.ko
pixel-debug-kinfo.ko

# Core Tensor G5 (rdo) chip info, IRQ controllers, CPM/GDMC mailboxes, clocks, resets, power domains
goog-chip-info.ko
irq-gia-lib.ko
irq-gia-google.ko
irq-google-cpm.ko
goog-mba-ctrl.ko
goog-mba-aggr.ko
goog-mba-cpm-iface.ko
goog-mba-gdmc-iface.ko
clk-cpm.ko
rst-cpm.ko
power_controller.ko
pf_state_cpm.ko
pinctrl.ko
google_sst.ko
google_icc.ko
google_irm.ko
google_ip_idle_notifier.ko
google-mem-qos.ko
google_pm_qos.ko
google_vote_manager.ko
apc_irm.ko

# IOMMU (ARM SMMUv3), DMA, Trusty, GSA
# NOTE:
#   - Omit arm_smmu_v3_kvm.ko (pKVM EL2 hypervisor module): loading it via userspace
#     modprobe triggers an EL1 Data Abort in kvm_patch_physvirt_offset() during __apply_alternatives.
#   - Omit samsung_dma_heap.ko (and vh_sched.ko): samsung_dma_heap pulls in vh_sched, whose
#     scheduler vendor hooks trigger BUG_ON(td->cpu != smp_processor_id()) in smpboot_thread_fn
#     during early initramfs boot before full CPU/cpufreq/pixel_em init.
io-pgtable-pixel.ko
arm_smmu_v3.ko
dma-iommu-vendor-hooks.ko
samsung-secure-iova.ko
page_pool.ko
deferred-free-helper.ko
google-gpdma.ko
pl330.ko
eh.ko
iif.ko
trusty-core.ko
trusty-ipc.ko
trusty-log.ko
trusty-virtio.ko
gsa.ko
gsa_gsc.ko
tzprot.ko

# Fabric/DSU devfreq providers required by ufs.ko read-boost-devfreq-handles BEFORE ufs.ko probes
# (without these, ufs_google_setup_devfreqs() returns -EPROBE_DEFER and hits an upstream NULL-deref
# in ufs_google_detach_power_domains() on stock kernels).
dvfs_helper.ko
mbfs.ko
mbfs_cpm_backend.ko
google_devfreq.ko
google_irm_devfreq.ko
google_ccf_devfreq.ko
google_dsufreq.ko

# Buses & PMICs (SPMI, DA9188 AP-PMIC, MAX77779 SPMI PMIC, I2C/I3C/SPI, regulators, NVMEM)
spmi-smartdv.ko
regmap-goog-spmi.ko
i2c-designware-core.ko
i2c-designware-platform.ko
dw-i3c-master.ko
spi-dw.ko
spi-dw-mmio.ko
da9188-core.ko
da9188-regulator.ko
da9188-gpio.ko
da9188-vgpio.ko
da9188-rtc.ko
max77779_pmic.ko
max77779_pmic_spmi.ko
max77779_pmic_irq.ko
max77779_pmic_pinctrl.ko
max77779_pmic_sgpio.ko
max77779_i2cm.ko
max77779_i2cm_spmi.ko
rt6160-regulator.ko
s2dos07x02-regulator.ko
at24.ko
nvmem-rmem.ko

# UFS 4.0 storage (3c400000.ufs)
ufs.ko

# Complete USB-C / Type-C / BMS / Dual Battery / Charger / DWC3 (c400000.dwc3) / PHY stack
gvotable.ko
logbuffer.ko
google-usb-phy.ko
google-eusb2-repeater.ko
google-role-sw.ko
max77779-fg.ko
max77779-fg-spmi.ko
max77779-charger.ko
max77779-charger-spmi.ko
max77779-sp.ko
max77779-sp-spmi.ko
max77779-usecase.ko
max77779-vimon.ko
max77779-vimon-spmi.ko
google-bms.ko
google_dual_batt_gauge.ko
google-battery.ko
google-charger.ko
google-cpm.ko
google-wlc.ko
pca9468.ko
max1720x-battery.ko
max77729-pmic.ko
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
tcpci_max777x9_spmi.ko
dwc3-google.ko

# Thermal, BCL, ODPM, reboot, buttons, and serial console
# (google_wdt.ko is loaded at the very top of this list to pet DBL's 60s watchdog immediately;
# google_dsufreq.ko is loaded ahead of ufs.ko above.)
google_thermal_cpm_mbox.ko
google_bcl.ko
max77779-bcl-irq.ko
google_odpm.ko
pixel-reboot.ko
debug-reboot.ko
keycombo.ko
google_8250_base.ko
google_8250.ko
google_8250_dw.ko
