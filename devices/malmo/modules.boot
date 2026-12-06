# Stage 1 boot modules for Motorola Moto G85 5G (malmo / SM6375 / blair)
# Verified against MotorolaMobilityLLC/kernel-msm blair.bzl (MMI-W1UOS36H.35-39-7).
# initramfs/build.sh resolves transitive dependencies via depmod and packs the
# complete closure into vendor_boot.img.
# Note: qcom-dload-mode.ko is intentionally omitted so an early kernel panic
# reboots cleanly instead of entering Qualcomm EDL (9008) download mode.

# Core firmware, IPC, RPM/SMEM, and IRQ plumbing
qcom-scm.ko
qcom_ipc_logging.ko
cmd-db.ko
qcom_rpmh.ko
rpmhpd.ko
smem.ko
socinfo.ko
rpm-smd.ko
qcom_glink.ko
qcom_glink_rpm.ko
qcom_glink_smem.ko
smp2p.ko
qcom-ipcc.ko
msm_qmp.ko
irq-qcom-mpm.ko
qcom-mpm.ko
qcom_hwspinlock.ko
nvmem_qfprom.ko
nvmem_qcom-spmi-sdam.ko

# SPMI bus, PMIC (PM6125 + PM7250B), clocks, pinctrl, regulators, interconnects, IOMMU
spmi-pmic-arb.ko
qcom-spmi-pmic.ko
clk-dummy.ko
clk-qcom.ko
clk-smd-rpm.ko
clk-rpmh.ko
clk-spmi-pmic-div.ko
gdsc-regulator.ko
gcc-blair.ko
pinctrl-msm.ko
pinctrl-blair.ko
pinctrl-spmi-gpio.ko
pinctrl-spmi-mpp.ko
rpm-smd-regulator.ko
qti-fixed-regulator.ko
stub-regulator.ko
proxy-consumer.ko
refgen.ko
icc-rpm.ko
qnoc-qos-rpm.ko
qnoc-blair.ko
arm_smmu.ko
msm_dma_iommu_mapping.ko
qcom_iommu_util.ko

# UFS 2.2 internal storage (4804000.ufshc) and microSD slot (4784000.sdhci)
phy-qcom-ufs.ko
phy-qcom-ufs-qmp-v4.ko
phy-qcom-ufs-qmp-v4-blair.ko
crypto-qti.ko
ufshcd-crypto-qti.ko
ufs_qcom.ko
cqhci.ko
sdhci-msm.ko

# PMIC RTC, ADC, charger/fuel gauge, Type-C PD, and EUD (all required before dwc3-msm probes;
# qpnp-smb5-main defers until rtc-pm8xxx registers an RTC, and ssusb@4e00000 references
# extcon = <&usbpd &smb5 &eud> in malmo's DTB)
rtc-pm8xxx.ko
qcom-spmi-adc5.ko
qcom-spmi-adc-tm5.ko
qcom-vadc-common.ko
qpnp-smb5-main.ko
qcom-qpnp-qg.ko
qpnp-pdphy.ko
usbpd.ko
eud.ko

# USB-C controller (4e00000.dwc3) and USB PHYs (for ttyGS0 shell & USB Ethernet)
phy-generic.ko
phy-msm-qusb.ko
phy-msm-qusb-v2.ko
phy-msm-snps-hs.ko
phy-msm-ssusb-qmp.ko
dwc3-msm.ko

# Power keys, reboot reason, watchdog, thermal, GENI I2C/UART, CPUFreq, QRTR
qpnp-power-on.ko
pm8941-pwrkey.ko
qcom-pon.ko
reboot-mode.ko
qcom-reboot-reason.ko
msm-poweroff.ko
qcom_wdt_core.ko
qcom_soc_wdt.ko
msm-tsens-driver.ko
qcom-spmi-temp-alarm.ko
bcl_pmic5.ko
msm_gpi.ko
i2c-msm-geni.ko
msm_geni_serial.ko
qcom-cpufreq-hw.ko
qrtr.ko
qrtr-smd.ko
