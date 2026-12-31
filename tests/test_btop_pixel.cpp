// Standalone C++23 unit tests for packages/btop/src/btop_pixel.hpp.
// Exercises ODPM power rails (GS101 & Tensor G5 cpm:ODPM), Mali-G78 & PowerVR DXT
// GPUs, Tensor Edge TPU (Abrolhos / Buenos), cluster thermals (incl. BIG_MID),
// SoC detection, and USB-PD status against synthetic temporary sysfs/proc trees.

#include "../packages/btop/src/btop_pixel.hpp"

#include <cmath>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <unistd.h>

namespace fs = std::filesystem;

namespace {

int g_failures = 0;

void check_impl(bool cond, const char* expr, int line) {
	if (not cond) {
		std::cerr << "FAIL [line " << line << "]: " << expr << "\n";
		++g_failures;
	}
}

void check_near_impl(double actual, double expected, double tol, const char* expr, int line) {
	if (std::fabs(actual - expected) > tol) {
		std::cerr << "FAIL [line " << line << "]: " << expr
				  << " (actual=" << actual << ", expected=" << expected << ", tol=" << tol << ")\n";
		++g_failures;
	}
}

#define CHECK(expr) check_impl(static_cast<bool>(expr), #expr, __LINE__)
#define CHECK_NEAR(actual, expected, tol) check_near_impl((actual), (expected), (tol), #actual " ~= " #expected, __LINE__)

struct TempDir {
	fs::path path;
	explicit TempDir(const std::string& tag) {
		const auto base = fs::temp_directory_path() / ("headless-btop-test-" + tag + "-" + std::to_string(getpid()));
		std::error_code ec;
		fs::remove_all(base, ec);
		fs::create_directories(base);
		path = base;
	}
	~TempDir() {
		std::error_code ec;
		fs::remove_all(path, ec);
	}
};

void write_file(const fs::path& p, const std::string& content) {
	fs::create_directories(p.parent_path());
	std::ofstream f(p, std::ios::out | std::ios::binary | std::ios::trunc);
	if (not f.is_open()) throw std::runtime_error("failed to write " + p.string());
	f.write(content.data(), static_cast<std::streamsize>(content.size()));
}

void test_odpm_reader() {
	TempDir tmp("odpm");
	const fs::path sys = tmp.path / "sys";

	// Non-ODPM IIO device must be ignored
	write_file(sys / "bus/iio/devices/iio:device9/name", "lsm6dsr_accel\n");

	// s2mpg10-odpm (CPU, TPU, MIF, INT, Modem, Cellular)
	const fs::path d10 = sys / "bus/iio/devices/iio:device1";
	write_file(d10 / "name", "s2mpg10-odpm\n");
	write_file(d10 / "enabled_rails",
		"CH0[S10M_VDD_TPU]:TPU\n"
		"CH1[VSYS_PWR_MODEM]:Modem\n"
		"CH3[S2M_VDD_CPUCL2]:CPU(BIG)\n"
		"CH4[S3M_VDD_CPUCL1]:CPU(MID)\n"
		"CH5[S4M_VDD_CPUCL0]:CPU(LITTLE)\n"
		"CH7[S1M_VDD_MIF]:MIF\n"
		"malformed_line_ignored\n");
	write_file(d10 / "energy_value",
		"t=1000\n"
		"CH0(T=1000)[S10M_VDD_TPU], 100000\n"
		"CH1(T=1000)[VSYS_PWR_MODEM], 50000\n"
		"CH3(T=1000)[S2M_VDD_CPUCL2], 300000\n"
		"CH4(T=1000)[S3M_VDD_CPUCL1], 200000\n"
		"CH5(T=1000)[S4M_VDD_CPUCL0], 500000\n"
		"CH7(T=1000)[S1M_VDD_MIF], 150000\n");

	// s2mpg11-odpm (GPU, DDR, Display)
	const fs::path d11 = sys / "bus/iio/devices/iio:device0";
	write_file(d11 / "name", "s2mpg11-odpm\n");
	write_file(d11 / "enabled_rails",
		"CH5[S4S_VDD2H_MEM]:DDR\n"
		"CH6[S2S_VDD_G3D]:GPU\n"
		"CH7[VSYS_PWR_DISPLAY]:Display\n");
	write_file(d11 / "energy_value",
		"t=1000\n"
		"CH5(T=1000)[S4S_VDD2H_MEM], 250000\n"
		"CH6(T=1000)[S2S_VDD_G3D], 400000\n"
		"CH7(T=1000)[VSYS_PWR_DISPLAY], 10000\n");

	Pixel::OdpmReader odpm;
	CHECK(odpm.init(sys));
	CHECK(odpm.available());
	CHECK(odpm.has_cpu());
	CHECK(odpm.has_gpu());
	CHECK(odpm.has_tpu());
	CHECK(odpm.has_ddr());
	CHECK(odpm.rail_count() == 9);
	CHECK(not odpm.has_valid_total());

	// Advance +1000 ms: delta_uJ / 1000 ms == mW
	write_file(d10 / "energy_value",
		"t=2000\n"
		"CH0(T=2000)[S10M_VDD_TPU], 250000\n"     // 150 mW
		"CH1(T=2000)[VSYS_PWR_MODEM], 80000\n"    //  30 mW
		"CH3(T=2000)[S2M_VDD_CPUCL2], 800000\n"   // 500 mW
		"CH4(T=2000)[S3M_VDD_CPUCL1], 450000\n"   // 250 mW
		"CH5(T=2000)[S4M_VDD_CPUCL0], 1000000\n"  // 500 mW  -> CPU = 1250 mW
		"CH7(T=2000)[S1M_VDD_MIF], 450000\n");    // 300 mW
	write_file(d11 / "energy_value",
		"t=2000\n"
		"CH5(T=2000)[S4S_VDD2H_MEM], 450000\n"    // 200 mW  -> DDR+MIF = 500 mW
		"CH6(T=2000)[S2S_VDD_G3D], 1200000\n"     // 800 mW  -> GPU = 800 mW
		"CH7(T=2000)[VSYS_PWR_DISPLAY], 15000\n"); //  5 mW  -> Total = 2735 mW

	CHECK(odpm.sample(/*force=*/true));
	CHECK(odpm.has_valid_total());
	CHECK_NEAR(odpm.cpu_mw(), 1250.0, 0.01);
	CHECK_NEAR(odpm.gpu_mw(), 800.0, 0.01);
	CHECK_NEAR(odpm.tpu_mw(), 150.0, 0.01);
	CHECK_NEAR(odpm.ddr_mw(), 500.0, 0.01);
	CHECK_NEAR(odpm.total_mw(), 2735.0, 0.01);

	// Zero dt must preserve previous valid mW instead of emitting 0 or NaN
	CHECK(odpm.sample(/*force=*/true));
	CHECK_NEAR(odpm.cpu_mw(), 1250.0, 0.01);
	CHECK_NEAR(odpm.gpu_mw(), 800.0, 0.01);

	// Counter reset (energy decreases) must re-baseline cleanly without emitting stale power or a wrapped spike
	write_file(d11 / "energy_value",
		"t=3000\n"
		"CH5(T=3000)[S4S_VDD2H_MEM], 650000\n"    // 200 mW
		"CH6(T=3000)[S2S_VDD_G3D], 1000\n"        // reset -> invalid until next advancing tick
		"CH7(T=3000)[VSYS_PWR_DISPLAY], 20000\n"); // 5 mW
	CHECK(not odpm.sample(/*force=*/true));
	CHECK(not odpm.has_valid_gpu());
	CHECK(not odpm.has_valid_total());
	CHECK(odpm.has_valid_cpu());
	CHECK(odpm.has_valid_ddr());

	// Next advancing tick after counter reset recovers GPU and total cleanly from the new baseline
	write_file(d11 / "energy_value",
		"t=4000\n"
		"CH5(T=4000)[S4S_VDD2H_MEM], 850000\n"     // 200 mW
		"CH6(T=4000)[S2S_VDD_G3D], 301000\n"       // 300 mW from 1000 uJ baseline
		"CH7(T=4000)[VSYS_PWR_DISPLAY], 25000\n"); // 5 mW
	CHECK(odpm.sample(/*force=*/true));
	CHECK(odpm.has_valid_gpu());
	CHECK(odpm.has_valid_total());
	CHECK_NEAR(odpm.gpu_mw(), 300.0, 0.01);

	// Single-meter failure (s2mpg11 removed/corrupted): total and GPU/DDR become invalid,
	// while healthy s2mpg10 domains (CPU, TPU) remain valid (never emitting partial total!).
	fs::remove(d11 / "energy_value");
	write_file(d10 / "energy_value",
		"t=3000\n"
		"CH0(T=3000)[S10M_VDD_TPU], 400000\n"     // 150 mW
		"CH1(T=3000)[VSYS_PWR_MODEM], 110000\n"   //  30 mW
		"CH3(T=3000)[S2M_VDD_CPUCL2], 1300000\n"  // 500 mW
		"CH4(T=3000)[S3M_VDD_CPUCL1], 700000\n"   // 250 mW
		"CH5(T=3000)[S4M_VDD_CPUCL0], 1500000\n"  // 500 mW
		"CH7(T=3000)[S1M_VDD_MIF], 750000\n");    // 300 mW
	CHECK(not odpm.sample(/*force=*/true));
	CHECK(not odpm.has_valid_total());
	CHECK(not odpm.has_valid_gpu());
	CHECK(not odpm.has_valid_ddr()); // DDR spans both meters (MIF on s2mpg10, DDR on s2mpg11)
	CHECK(odpm.has_valid_cpu());
	CHECK(odpm.has_valid_tpu());
	CHECK_NEAR(odpm.cpu_mw(), 1250.0, 0.01);
	CHECK_NEAR(odpm.tpu_mw(), 150.0, 0.01);
	CHECK_NEAR(odpm.total_mw(), 0.0, 0.01);

	// All-meter failure must suppress all stale domain readings
	fs::remove(d10 / "energy_value");
	CHECK(not odpm.sample(/*force=*/true));
	CHECK(not odpm.has_valid_total());
	CHECK(not odpm.has_valid_cpu());
	CHECK(not odpm.has_valid_gpu());
	CHECK(not odpm.has_valid_tpu());
	CHECK(not odpm.has_valid_ddr());

	// Recovery when both meters become readable again
	write_file(d10 / "energy_value",
		"t=4000\n"
		"CH0(T=4000)[S10M_VDD_TPU], 550000\n"
		"CH1(T=4000)[VSYS_PWR_MODEM], 140000\n"
		"CH3(T=4000)[S2M_VDD_CPUCL2], 1800000\n"
		"CH4(T=4000)[S3M_VDD_CPUCL1], 950000\n"
		"CH5(T=4000)[S4M_VDD_CPUCL0], 2000000\n"
		"CH7(T=4000)[S1M_VDD_MIF], 1050000\n");
	write_file(d11 / "energy_value",
		"t=5000\n"
		"CH5(T=5000)[S4S_VDD2H_MEM], 1050000\n"
		"CH6(T=5000)[S2S_VDD_G3D], 1101000\n"
		"CH7(T=5000)[VSYS_PWR_DISPLAY], 30000\n");
	CHECK(odpm.sample(/*force=*/true));
	CHECK(odpm.has_valid_total());
	CHECK(odpm.has_valid_cpu());
	CHECK(odpm.has_valid_gpu());
	CHECK(odpm.has_valid_tpu());
	CHECK(odpm.has_valid_ddr());
	CHECK_NEAR(odpm.gpu_mw(), 800.0, 0.01);
	CHECK_NEAR(odpm.total_mw(), 2735.0, 0.01);

	// Empty sysfs must gracefully report unavailable
	Pixel::OdpmReader empty_odpm;
	CHECK(not empty_odpm.init(tmp.path / "nonexistent"));
	CHECK(not empty_odpm.available());
}

void test_mali_reader() {
	CHECK(Pixel::MaliReader::parse_gpu_name("Mali-G78 20 cores r0p1 0x09020002") == "Mali-G78 MP20");
	CHECK(Pixel::MaliReader::parse_gpu_name("Mali-G710 10 cores r0p0\n") == "Mali-G710 MP10");
	CHECK(Pixel::MaliReader::parse_gpu_name("   ") == "ARM Mali GPU");

	TempDir tmp("mali");
	const fs::path sys = tmp.path / "sys";
	const fs::path mali = sys / "devices/platform/1c500000.mali";
	write_file(mali / "gpuinfo", "Mali-G78 20 cores r0p1 0x09020002\n");
	write_file(mali / "utilization", "64\n");
	write_file(mali / "cur_freq", "762000\n");
	write_file(mali / "total_gpu_mem", "15417344\n");

	write_file(sys / "class/devfreq/17000010.devfreq_mif/cur_freq", "1716000\n");

	const fs::path tz3 = sys / "class/thermal/thermal_zone3";
	write_file(tz3 / "type", "G3D\n");
	write_file(tz3 / "temp", "71000\n");
	write_file(tz3 / "trip_point_0_type", "passive\n");
	write_file(tz3 / "trip_point_0_temp", "90000\n");
	write_file(tz3 / "trip_point_1_type", "hot\n");
	write_file(tz3 / "trip_point_1_temp", "115000\n");

	Pixel::MaliReader reader;
	CHECK(reader.init(sys));
	CHECK(reader.available());
	CHECK(reader.name() == "Mali-G78 MP20");
	CHECK(reader.has_util());
	CHECK(reader.has_freq());
	CHECK(reader.has_mem());
	CHECK(reader.has_mif_freq());
	CHECK(reader.has_temp());
	CHECK(reader.read_util_percent() == 64);
	CHECK(reader.read_clock_mhz() == 762);
	CHECK(reader.read_mem_used_bytes() == 15417344);
	CHECK(reader.read_mem_clock_mhz() == 1716);
	CHECK(reader.read_temp_c().value_or(-1) == 71);
	CHECK(reader.temp_max_c() == 115);

	// Hz normalization & utilization clamping
	write_file(mali / "cur_freq", "848000000\n");
	write_file(mali / "utilization", "140\n");
	CHECK(reader.read_clock_mhz() == 848);
	CHECK(reader.read_util_percent() == 100);

	// Non-Pixel sysfs returns false
	Pixel::MaliReader absent;
	CHECK(not absent.init(tmp.path / "empty"));
}

void test_edgetpu_reader() {
	TempDir tmp("tpu");
	const fs::path sys = tmp.path / "sys";
	const fs::path tpu = sys / "devices/platform/1ce00000.abrolhos";
	write_file(tpu / "tpu_utilization", "37\n");
	write_file(tpu / "device_utilization", "60\n");
	write_file(tpu / "tpu_usage",
		"uid: 226000 1180000 1024000 836000 627000\n"
		"0: 0 0 19810978 0 0\n");
	write_file(tpu / "groups",
		"group 0 context mbox 1 vcid 1\n"
		"client abrolhos 2464:2464\n"
		"mappings 7 6275072B\n"
		"group 1 context detached\n"
		"mappings 2 1048576B\n");
	write_file(tpu / "power/runtime_status", "active\n");

	// Duplicate class symlinks pointing to same platform device must deduplicate
	fs::create_directories(sys / "class/edgetpu/abrolhos");
	fs::create_directories(sys / "class/edgetpu/edgetpu-soc");
	fs::create_directory_symlink(tpu, sys / "class/edgetpu/abrolhos/device");
	fs::create_directory_symlink(tpu, sys / "class/edgetpu/edgetpu-soc/device");

	const fs::path tz5 = sys / "class/thermal/thermal_zone5";
	write_file(tz5 / "type", "TPU\n");
	write_file(tz5 / "temp", "72000\n");
	write_file(tz5 / "trip_point_0_type", "hot\n");
	write_file(tz5 / "trip_point_0_temp", "115000\n");

	Pixel::EdgeTpuReader reader;
	CHECK(reader.init(sys));
	CHECK(reader.available());
	CHECK(reader.name() == "Tensor Edge TPU");
	CHECK(reader.read_util_percent() == 37);
	CHECK(reader.read_mem_used_bytes() == 7323648);
	CHECK(reader.read_temp_c().value_or(-1) == 72);
	CHECK(reader.temp_max_c() == 115);

	// Initial sample has no delta yet, so dominant cumulative OPP (1024 MHz) is reported
	CHECK(reader.read_clock_mhz(37) == 1024);

	// Next sample with delta on 1180000 column switches active clock to 1180 MHz
	write_file(tpu / "tpu_usage",
		"uid: 226000 1180000 1024000 836000 627000\n"
		"0: 0 50000 19810978 0 0\n"
		"1000: 0 10000 0 0 0\n");
	CHECK(reader.read_clock_mhz(50) == 1180);

	// When suspended with zero delta, clock reports 0 MHz
	write_file(tpu / "power/runtime_status", "suspended\n");
	CHECK(reader.read_clock_mhz(0) == 0);

	// Tensor G5 (rango / lga): /sys/class/edgetpu/edgetpu-soc -> .buenos + TPU thermal + device_utilization fallback
	TempDir tmp_g5_class("tpu_g5_class");
	const fs::path g5c_sys = tmp_g5_class.path / "sys";
	const fs::path buenos_c = g5c_sys / "devices/platform/3f000000.buenos";
	write_file(buenos_c / "device_utilization", "58\n");
	write_file(buenos_c / "tpu_usage",
		"uid: 300000 1200000\n"
		"0: 500 9000\n");
	write_file(buenos_c / "groups", "group 0\nmappings 4 8388608B\n");
	write_file(buenos_c / "power/runtime_status", "active\n");
	fs::create_directories(g5c_sys / "class/edgetpu/edgetpu-soc");
	fs::create_directory_symlink(buenos_c, g5c_sys / "class/edgetpu/edgetpu-soc/device");
	write_file(g5c_sys / "class/thermal/thermal_zone5/type", "TPU\n");
	write_file(g5c_sys / "class/thermal/thermal_zone5/temp", "67000\n");
	write_file(g5c_sys / "class/thermal/thermal_zone5/trip_point_0_type", "critical\n");
	write_file(g5c_sys / "class/thermal/thermal_zone5/trip_point_0_temp", "110000\n");

	Pixel::EdgeTpuReader buenos_class_reader;
	CHECK(buenos_class_reader.init(g5c_sys));
	CHECK(buenos_class_reader.available());
	CHECK(buenos_class_reader.name() == "Tensor Edge TPU");
	CHECK(buenos_class_reader.read_util_percent() == 58);
	CHECK(buenos_class_reader.read_mem_used_bytes() == 8388608);
	CHECK(buenos_class_reader.read_clock_mhz(58) == 1200);
	CHECK(buenos_class_reader.read_temp_c().value_or(-1) == 67);
	CHECK(buenos_class_reader.temp_max_c() == 110);

	// Tensor G5 (rango / lga): .buenos platform fallback (no /sys/class/edgetpu) + multi-tier tpu_utilization + absent Mali (PowerVR)
	CHECK(Pixel::EdgeTpuReader::parse_util_percent("37\n").value_or(-1) == 37);
	CHECK(Pixel::EdgeTpuReader::parse_util_percent("0 40 0\n").value_or(-1) == 40);
	CHECK(Pixel::EdgeTpuReader::parse_util_percent("57 0 0\n").value_or(-1) == 57);
	CHECK(Pixel::EdgeTpuReader::parse_util_percent("-5 25 0\n").value_or(-1) == 25);
	CHECK(not Pixel::EdgeTpuReader::parse_util_percent("").has_value());
	CHECK(not Pixel::EdgeTpuReader::parse_util_percent("0 invalid 40\n").has_value());

	TempDir tmp_g5("tpu_g5_buenos");
	const fs::path g5_sys = tmp_g5.path / "sys";
	const fs::path buenos = g5_sys / "devices/platform/3f000000.buenos";
	write_file(buenos / "tpu_utilization", "0 42 0\n");
	write_file(buenos / "tpu_usage",
		"uid: 300000 1200000\n"
		"0: 100 5000\n");
	write_file(buenos / "groups", "group 0\nmappings 3 4194304B\n");
	write_file(buenos / "power/runtime_status", "active\n");
	// PowerVR platform node must NOT match MaliReader (absent Mali hides gracefully on Tensor G5)
	write_file(g5_sys / "devices/platform/3a000000.pvrsrvkm/cur_freq", "1100000\n");

	Pixel::EdgeTpuReader buenos_reader;
	CHECK(buenos_reader.init(g5_sys));
	CHECK(buenos_reader.available());
	CHECK(buenos_reader.name() == "Tensor Edge TPU");
	CHECK(buenos_reader.read_util_percent() == 42);
	write_file(buenos / "tpu_utilization", "57 0 0\n");
	CHECK(buenos_reader.read_util_percent() == 57);
	write_file(buenos / "tpu_utilization", "0 0 125\n");
	CHECK(buenos_reader.read_util_percent() == 100);
	write_file(buenos / "tpu_utilization", "0 0 0\n");
	CHECK(buenos_reader.read_util_percent() == 0);
	CHECK(buenos_reader.read_mem_used_bytes() == 4194304);
	CHECK(buenos_reader.read_clock_mhz(42) == 1200);

	Pixel::MaliReader g5_mali;
	CHECK(not g5_mali.init(g5_sys));
	CHECK(not g5_mali.available());
}

void test_powervr_reader() {
	// Static power-state & /proc/meminfo parser checks
	CHECK(Pixel::PowerVrReader::is_active_power_state("ON"));
	CHECK(Pixel::PowerVrReader::is_active_power_state("active"));
	CHECK(Pixel::PowerVrReader::is_active_power_state("POWER_ON"));
	CHECK(Pixel::PowerVrReader::is_active_power_state("1"));
	CHECK(not Pixel::PowerVrReader::is_active_power_state("OFF"));
	CHECK(not Pixel::PowerVrReader::is_active_power_state("IDLE"));
	CHECK(not Pixel::PowerVrReader::is_active_power_state("SLEEP"));
	CHECK(not Pixel::PowerVrReader::is_active_power_state("RETENTION"));
	CHECK(not Pixel::PowerVrReader::is_active_power_state("POWER_OFF"));
	CHECK(not Pixel::PowerVrReader::is_active_power_state("INACTIVE"));
	CHECK(not Pixel::PowerVrReader::is_active_power_state("non_active"));
	CHECK(not Pixel::PowerVrReader::is_active_power_state("0"));

	{
		auto s1 = Pixel::PowerVrReader::parse_power_state_times("1000 500\n", "OFF ON\n");
		CHECK(s1.has_value());
		CHECK(s1->active_ms == 500);
		CHECK(s1->total_ms == 1500);

		auto s2 = Pixel::PowerVrReader::parse_power_state_times("OFF: 9000\nON: 1000\n");
		CHECK(s2.has_value());
		CHECK(s2->active_ms == 1000);
		CHECK(s2->total_ms == 10000);

		auto s3 = Pixel::PowerVrReader::parse_power_state_times("5000 3000 2000\n", "0: OFF\n1: SLEEP\n2: ON\n");
		CHECK(s3.has_value());
		CHECK(s3->active_ms == 2000);
		CHECK(s3->total_ms == 10000);

		auto mi = Pixel::PowerVrReader::parse_meminfo_gpu_bytes(
			"MemTotal:       15648212 kB\n"
			"GpuOther:            999 kB\n"
			"Gpu:              131072 kB\n");
		CHECK(mi.has_value());
		CHECK(*mi == 131072LL * 1024LL);
		CHECK(not Pixel::PowerVrReader::parse_meminfo_gpu_bytes("MemTotal: 15648212 kB\n").has_value());
	}

	// 1. Full Tensor G5 (rango / lga) PowerVR DXT GPU tree
	{
		TempDir tmp("pvr_g5");
		const fs::path sys = tmp.path / "sys";
		const fs::path proc = tmp.path / "proc";

		std::string compat_lga("google,rango\0google,lga\0", 24);
		write_file(proc / "device-tree/compatible", compat_lga);
		write_file(proc / "meminfo", "MemTotal: 16000000 kB\nGpu: 65536 kB\n");

		const fs::path gpu_plat = sys / "devices/platform/34800000.gpu0";
		std::string gpu_compat("google,lga-gpu\0img,gpu\0", 23);
		write_file(gpu_plat / "of_node/compatible", gpu_compat);
		write_file(gpu_plat / "power_state/states", "OFF ON\n");
		write_file(gpu_plat / "power_state/time_in_state_ms", "1000 500\n");
		write_file(gpu_plat / "power_state/current", "OFF\n");
		write_file(gpu_plat / "gpu_mem/total_page_count", "16384\n"); // 16384 * 4096 = 64 MiB

		const fs::path gpu_df = sys / "class/devfreq/34800000.gpu0";
		write_file(gpu_df / "cur_freq", "850000000\n");  // Hz -> 850 MHz
		write_file(gpu_df / "min_freq", "396000000\n");  // Hz -> 396 MHz
		write_file(gpu_df / "max_freq", "1100000000\n"); // Hz -> 1100 MHz

		// Memory devfreq: gmc_freq must be preferred over memss_freq (both Hz -> MHz)
		write_file(sys / "class/devfreq/gmc_freq/cur_freq", "3172000000\n");
		write_file(sys / "class/devfreq/memss_freq/cur_freq", "1500000000\n");

		// Thermal zone: Tensor G5 uses uppercase "GPU" (not "G3D")
		const fs::path tz_gpu = sys / "class/thermal/thermal_zone4";
		write_file(tz_gpu / "type", "GPU\n");
		write_file(tz_gpu / "temp", "68000\n");
		write_file(tz_gpu / "trip_point_0_type", "critical\n");
		write_file(tz_gpu / "trip_point_0_temp", "105000\n");

		Pixel::PowerVrReader pvr;
		CHECK(pvr.init(sys, proc));
		CHECK(pvr.available());
		CHECK(pvr.name() == "PowerVR DXT GPU");
		CHECK(pvr.has_freq());
		CHECK(pvr.has_util());
		CHECK(pvr.has_mem());
		CHECK(pvr.has_mem_freq());
		CHECK(pvr.has_temp());
		CHECK(pvr.read_clock_mhz() == 850);
		CHECK(pvr.read_mem_used_bytes() == 16384LL * 4096LL);
		CHECK(pvr.read_mem_clock_mhz() == 3172);
		CHECK(pvr.read_temp_c().value_or(-1) == 68);
		CHECK(pvr.temp_max_c() == 105);

		// Initial read with zero delta and current=OFF -> 0%
		CHECK(pvr.read_util_percent() == 0);

		// Delta: OFF +600 ms, ON +400 ms -> 40%
		write_file(gpu_plat / "power_state/time_in_state_ms", "1600 900\n");
		write_file(gpu_plat / "power_state/current", "ON\n");
		CHECK(pvr.read_util_percent() == 40);

		// Zero-dt read while ON preserves last delta (40%), while OFF reports 0%
		CHECK(pvr.read_util_percent() == 40);
		write_file(gpu_plat / "power_state/current", "OFF\n");
		CHECK(pvr.read_util_percent() == 0);

		// Counter reset re-baselines cleanly without underflow, then recovers
		write_file(gpu_plat / "power_state/time_in_state_ms", "200 100\n");
		CHECK(pvr.read_util_percent() == 0);
		write_file(gpu_plat / "power_state/time_in_state_ms", "700 600\n");
		write_file(gpu_plat / "power_state/current", "ON\n");
		CHECK(pvr.read_util_percent() == 50);

		// MaliReader must NOT bind to Tensor G5 PowerVR GPU
		Pixel::MaliReader mali;
		CHECK(not mali.init(sys));
	}

	// 2. Fallbacks: /proc/meminfo Gpu:, memss_freq, current-only utilization, direct utilization, 10 MHz Hz boundary
	{
		TempDir tmp("pvr_fallbacks");
		const fs::path sys = tmp.path / "sys";
		const fs::path proc = tmp.path / "proc";

		write_file(proc / "meminfo", "MemTotal: 16000000 kB\nGpu: 262144 kB\n");
		const fs::path gpu_plat = sys / "devices/platform/34800000.gpu0";
		write_file(gpu_plat / "power_state/current", "ON\n");
		write_file(sys / "class/devfreq/34800000.gpu0/cur_freq", "10000000\n"); // 10 MHz in Hz
		write_file(sys / "class/devfreq/memss_freq/cur_freq", "1500000000\n");  // fallback when gmc_freq absent

		Pixel::PowerVrReader pvr;
		CHECK(pvr.init(sys, proc));
		CHECK(pvr.available());
		CHECK(pvr.read_clock_mhz() == 10);
		CHECK(pvr.read_mem_used_bytes() == 262144LL * 1024LL);
		CHECK(pvr.read_mem_clock_mhz() == 1500);
		CHECK(pvr.read_util_percent() == 100);
		write_file(gpu_plat / "power_state/current", "OFF\n");
		CHECK(pvr.read_util_percent() == 0);

		// Direct utilization attribute takes precedence when present
		write_file(gpu_plat / "utilization", "73\n");
		Pixel::PowerVrReader pvr_direct;
		CHECK(pvr_direct.init(sys, proc));
		CHECK(pvr_direct.read_util_percent() == 73);
	}

	// 3. Negative / isolation checks: unloaded pvrsrvkm, GS101 Mali, Qualcomm Adreno (Xperia 1 IV)
	{
		// Unloaded pvrsrvkm: static DT node + thermal zone + global /proc/meminfo Gpu: 0 kB -> must NOT claim available (BUG075)
		TempDir tmp_unloaded("pvr_unloaded");
		const fs::path u_sys = tmp_unloaded.path / "sys";
		std::string gpu_compat("google,lga-gpu\0img,gpu\0", 23);
		write_file(u_sys / "devices/platform/34800000.gpu0/of_node/compatible", gpu_compat);
		write_file(u_sys / "class/thermal/thermal_zone0/type", "GPU\n");
		write_file(u_sys / "class/thermal/thermal_zone0/temp", "45000\n");
		write_file(tmp_unloaded.path / "proc/meminfo", "MemTotal: 16000000 kB\nGpu: 0 kB\n");
		Pixel::PowerVrReader unloaded;
		CHECK(not unloaded.init(u_sys, tmp_unloaded.path / "proc"));

		// Qualcomm Adreno (Xperia 1 IV / pdx223 SM8450): must NOT match PowerVrReader
		TempDir tmp_qcom("pvr_reject_qcom");
		const fs::path q_sys = tmp_qcom.path / "sys";
		std::string adreno_compat("qcom,adreno-730.0\0qcom,adreno\0", 30);
		write_file(q_sys / "devices/platform/3d00000.gpu/of_node/compatible", adreno_compat);
		write_file(q_sys / "devices/platform/3d00000.gpu/uevent", "DRIVER=msm\n");
		write_file(q_sys / "class/devfreq/3d00000.gpu/cur_freq", "818000000\n");
		write_file(q_sys / "class/devfreq/3d00000.gpu/uevent", "DRIVER=kgsl-3d\n");
		Pixel::PowerVrReader qcom_pvr;
		CHECK(not qcom_pvr.init(q_sys, tmp_qcom.path / "proc"));

		// GS101 Mali: must NOT match PowerVrReader
		TempDir tmp_mali("pvr_reject_mali");
		const fs::path m_sys = tmp_mali.path / "sys";
		write_file(m_sys / "devices/platform/1c500000.mali/cur_freq", "762000\n");
		write_file(m_sys / "devices/platform/1c500000.mali/utilization", "20\n");
		Pixel::PowerVrReader mali_pvr;
		CHECK(not mali_pvr.init(m_sys, tmp_mali.path / "proc"));
	}
}

void test_odpm_tensor_g5_cpm() {
	// Verify classify_rail() for both subsystem-labeled and rail-name-only Tensor G5 rails
	using Domain = Pixel::OdpmReader::Domain;
	CHECK(Pixel::OdpmReader::classify_rail("S2S_VDD_GPU", "GPU") == Domain::Gpu);
	CHECK(Pixel::OdpmReader::classify_rail("S2S_VDD_GPU", "") == Domain::Gpu);
	CHECK(Pixel::OdpmReader::classify_rail("S7M_VDD_TPU", "TPU") == Domain::Tpu);
	CHECK(Pixel::OdpmReader::classify_rail("S7M_VDD_TPU", "") == Domain::Tpu);
	CHECK(Pixel::OdpmReader::classify_rail("S4S_VDD2H_MEM", "DDR") == Domain::Ddr);
	CHECK(Pixel::OdpmReader::classify_rail("S4S_VDD2H_MEM", "") == Domain::Ddr);
	CHECK(Pixel::OdpmReader::classify_rail("S2M_VDD_CPUCL2", "CPU(BIG)") == Domain::Cpu);
	CHECK(Pixel::OdpmReader::classify_rail("S3M_VDD_CPUCL1", "CPU(MID)") == Domain::Cpu);
	CHECK(Pixel::OdpmReader::classify_rail("S4M_VDD_CPUCL0", "CPU(LITTLE)") == Domain::Cpu);
	CHECK(Pixel::OdpmReader::classify_rail("S1M_VDD_CPU_BIG", "") == Domain::Cpu);
	CHECK(Pixel::OdpmReader::classify_rail("VSYS_PWR_WLAN_BT", "WLAN_BT") == Domain::Other);
	CHECK(Pixel::OdpmReader::classify_rail("VSYS_PWR_DISP_IN", "Display_Inner") == Domain::Other);
	CHECK(Pixel::OdpmReader::classify_rail("VSYS_PWR_DISP_OUT", "Display_Outer") == Domain::Other);
	CHECK(Pixel::OdpmReader::classify_rail("VSYS_PWR_UFS", "UFS") == Domain::Other);
	CHECK(Pixel::OdpmReader::classify_rail("VSYS_PWR_MODEM", "Modem") == Domain::Other);
	CHECK(Pixel::OdpmReader::classify_rail("VSYS_PWR_CAM", "Camera") == Domain::Other);
	CHECK(Pixel::OdpmReader::classify_rail("S8M_VDD_AOC", "AOC") == Domain::Other);

	// Live Pixel 10 Pro Fold (rango) single-device cpm:ODPM layout
	TempDir tmp("odpm_g5_cpm");
	const fs::path sys = tmp.path / "sys";
	const fs::path d0 = sys / "bus/iio/devices/iio:device0";
	write_file(d0 / "name", "cpm:ODPM\n");
	write_file(d0 / "enabled_rails",
		"CH0[S2M_VDD_CPUCL2]:CPU(BIG)\n"
		"CH1[S3M_VDD_CPUCL1A]:CPU(MID)\n"
		"CH2[S3M_VDD_CPUCL1B]:CPU(MID)\n"
		"CH3[S4M_VDD_CPUCL0A]:CPU(LITTLE)\n"
		"CH4[S4M_VDD_CPUCL0B]:CPU(LITTLE)\n"
		"CH5[S7M_VDD_TPU]:TPU\n"
		"CH6[S2S_VDD_GPU]:GPU\n"
		"CH7[S4S_VDD2H_MEM]:DDR\n"
		"CH8[VSYS_PWR_WLAN_BT]:WLAN_BT\n"
		"CH9[VSYS_PWR_DISP_IN]:Display_Inner\n"
		"CH10[VSYS_PWR_DISP_OUT]:Display_Outer\n"
		"CH11[VSYS_PWR_UFS]:UFS\n"
		"CH12[VSYS_PWR_MODEM]:Modem\n"
		"CH13[VSYS_PWR_CAM]:Camera\n"
		"CH14[S8M_VDD_AOC]:AOC\n");
	write_file(d0 / "energy_value",
		"t=10000\n"
		"CH0(T=10000)[S2M_VDD_CPUCL2], 100000\n"
		"CH1(T=10000)[S3M_VDD_CPUCL1A], 100000\n"
		"CH2(T=10000)[S3M_VDD_CPUCL1B], 100000\n"
		"CH3(T=10000)[S4M_VDD_CPUCL0A], 100000\n"
		"CH4(T=10000)[S4M_VDD_CPUCL0B], 100000\n"
		"CH5(T=10000)[S7M_VDD_TPU], 100000\n"
		"CH6(T=10000)[S2S_VDD_GPU], 100000\n"
		"CH7(T=10000)[S4S_VDD2H_MEM], 100000\n"
		"CH8(T=10000)[VSYS_PWR_WLAN_BT], 100000\n"
		"CH9(T=10000)[VSYS_PWR_DISP_IN], 100000\n"
		"CH10(T=10000)[VSYS_PWR_DISP_OUT], 100000\n"
		"CH11(T=10000)[VSYS_PWR_UFS], 100000\n"
		"CH12(T=10000)[VSYS_PWR_MODEM], 100000\n"
		"CH13(T=10000)[VSYS_PWR_CAM], 100000\n"
		"CH14(T=10000)[S8M_VDD_AOC], 100000\n");

	Pixel::OdpmReader odpm;
	CHECK(odpm.init(sys));
	CHECK(odpm.available());
	CHECK(odpm.has_cpu());
	CHECK(odpm.has_gpu());
	CHECK(odpm.has_tpu());
	CHECK(odpm.has_ddr());
	CHECK(odpm.rail_count() == 15);

	// Advance +1000 ms
	write_file(d0 / "energy_value",
		"t=11000\n"
		"CH0(T=11000)[S2M_VDD_CPUCL2], 700000\n"     // 600 mW
		"CH1(T=11000)[S3M_VDD_CPUCL1A], 350000\n"    // 250 mW
		"CH2(T=11000)[S3M_VDD_CPUCL1B], 300000\n"    // 200 mW
		"CH3(T=11000)[S4M_VDD_CPUCL0A], 200000\n"    // 100 mW
		"CH4(T=11000)[S4M_VDD_CPUCL0B], 150000\n"    //  50 mW -> CPU = 1200 mW
		"CH5(T=11000)[S7M_VDD_TPU], 320000\n"        // 220 mW -> TPU = 220 mW
		"CH6(T=11000)[S2S_VDD_GPU], 1000000\n"       // 900 mW -> GPU = 900 mW
		"CH7(T=11000)[S4S_VDD2H_MEM], 450000\n"      // 350 mW -> DDR = 350 mW
		"CH8(T=11000)[VSYS_PWR_WLAN_BT], 140000\n"   //  40 mW
		"CH9(T=11000)[VSYS_PWR_DISP_IN], 100000\n"   //   0 mW
		"CH10(T=11000)[VSYS_PWR_DISP_OUT], 100000\n" //   0 mW
		"CH11(T=11000)[VSYS_PWR_UFS], 125000\n"      //  25 mW
		"CH12(T=11000)[VSYS_PWR_MODEM], 115000\n"    //  15 mW
		"CH13(T=11000)[VSYS_PWR_CAM], 100000\n"      //   0 mW
		"CH14(T=11000)[S8M_VDD_AOC], 150000\n");     //  50 mW -> Other = 130 mW -> Total = 2800 mW

	CHECK(odpm.sample(/*force=*/true));
	CHECK(odpm.has_valid_total());
	CHECK_NEAR(odpm.cpu_mw(), 1200.0, 0.01);
	CHECK_NEAR(odpm.gpu_mw(), 900.0, 0.01);
	CHECK_NEAR(odpm.tpu_mw(), 220.0, 0.01);
	CHECK_NEAR(odpm.ddr_mw(), 350.0, 0.01);
	CHECK_NEAR(odpm.total_mw(), 2800.0, 0.01);
}

void test_thermal_and_clusters() {
	CHECK(Pixel::is_non_temperature_zone("soc"));
	CHECK(Pixel::is_non_temperature_zone("battery_cycle"));
	CHECK(Pixel::is_non_temperature_zone("usbc-therm-adc"));
	CHECK(not Pixel::is_non_temperature_zone("BIG"));
	CHECK(not Pixel::is_valid_temp_mc(30));
	CHECK(not Pixel::is_valid_temp_mc(905));
	CHECK(Pixel::is_valid_temp_mc(79000));

	TempDir tmp("clusters");
	const fs::path sys = tmp.path / "sys";
	write_file(sys / "devices/system/cpu/cpufreq/policy0/related_cpus", "0 1 2 3\n");
	write_file(sys / "devices/system/cpu/cpufreq/policy0/cpuinfo_max_freq", "1803000\n");
	write_file(sys / "devices/system/cpu/cpufreq/policy4/related_cpus", "4 5\n");
	write_file(sys / "devices/system/cpu/cpufreq/policy4/cpuinfo_max_freq", "2253000\n");
	write_file(sys / "devices/system/cpu/cpufreq/policy6/related_cpus", "6 7\n");
	write_file(sys / "devices/system/cpu/cpufreq/policy6/cpuinfo_max_freq", "2802000\n");

	auto cmap = Pixel::map_cpu_cluster_thermals(sys, "thermal2/LITTLE", "thermal1/MID", "thermal0/BIG");
	CHECK(cmap.cluster_sensor_keys.size() == 3);
	CHECK(cmap.cluster_sensor_keys[0] == "thermal2/LITTLE");
	CHECK(cmap.cluster_sensor_keys[1] == "thermal1/MID");
	CHECK(cmap.cluster_sensor_keys[2] == "thermal0/BIG");
	CHECK(cmap.core_to_cluster.size() == 8);
	CHECK(cmap.core_to_cluster[0] == 0);
	CHECK(cmap.core_to_cluster[3] == 0);
	CHECK(cmap.core_to_cluster[4] == 1);
	CHECK(cmap.core_to_cluster[5] == 1);
	CHECK(cmap.core_to_cluster[6] == 2);
	CHECK(cmap.core_to_cluster[7] == 2);

	// Tensor G5 (lga-thermal.dtsi): 4 thermal zones (LITTLE, MID, BIG_MID, BIG) with 4 policies
	{
		TempDir tmp_g5_4p("clusters_g5_4p");
		const fs::path g5_sys = tmp_g5_4p.path / "sys";
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy0/related_cpus", "0 1\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy0/cpuinfo_max_freq", "1950000\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy2/related_cpus", "2 3 4\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy2/cpuinfo_max_freq", "2850000\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy5/related_cpus", "5 6\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy5/cpuinfo_max_freq", "3050000\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy7/related_cpus", "7\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy7/cpuinfo_max_freq", "3780000\n");

		auto g5_map = Pixel::map_cpu_cluster_thermals(
			g5_sys, "thermal3/LITTLE", "thermal2/MID", "thermal0/BIG", "thermal1/BIG_MID");
		CHECK(g5_map.cluster_sensor_keys.size() == 4);
		CHECK(g5_map.cluster_sensor_keys[0] == "thermal3/LITTLE");
		CHECK(g5_map.cluster_sensor_keys[1] == "thermal2/MID");
		CHECK(g5_map.cluster_sensor_keys[2] == "thermal1/BIG_MID");
		CHECK(g5_map.cluster_sensor_keys[3] == "thermal0/BIG");
		CHECK(g5_map.core_to_cluster.size() == 8);
		CHECK(g5_map.core_to_cluster[0] == 0);
		CHECK(g5_map.core_to_cluster[1] == 0);
		CHECK(g5_map.core_to_cluster[2] == 1);
		CHECK(g5_map.core_to_cluster[4] == 1);
		CHECK(g5_map.core_to_cluster[5] == 2);
		CHECK(g5_map.core_to_cluster[6] == 2);
		CHECK(g5_map.core_to_cluster[7] == 3);
	}

	// Tensor G5: 3 cpufreq policies (2x A520 + 5x A725 + 1x X4) with 4 zones (LITTLE/MID/BIG_MID/BIG)
	{
		TempDir tmp_g5_3p("clusters_g5_3p");
		const fs::path g5_sys = tmp_g5_3p.path / "sys";
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy0/related_cpus", "0 1\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy0/cpuinfo_max_freq", "1950000\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy2/related_cpus", "2 3 4 5 6\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy2/cpuinfo_max_freq", "3050000\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy7/related_cpus", "7\n");
		write_file(g5_sys / "devices/system/cpu/cpufreq/policy7/cpuinfo_max_freq", "3780000\n");

		auto g5_map = Pixel::map_cpu_cluster_thermals(
			g5_sys, "thermal3/LITTLE", "thermal2/MID", "thermal0/BIG", "thermal1/BIG_MID");
		CHECK(g5_map.cluster_sensor_keys.size() == 4);
		CHECK(g5_map.cluster_sensor_keys[2] == "thermal1/BIG_MID");
		CHECK(g5_map.core_to_cluster[0] == 0);
		CHECK(g5_map.core_to_cluster[2] == 1);
		CHECK(g5_map.core_to_cluster[6] == 1);
		CHECK(g5_map.core_to_cluster[7] == 3);

		// When only BIG_MID is present as middle thermal zone (MID empty)
		auto bm_only = Pixel::map_cpu_cluster_thermals(
			g5_sys, "thermal3/LITTLE", "", "thermal0/BIG", "thermal1/BIG_MID");
		CHECK(bm_only.cluster_sensor_keys.size() == 3);
		CHECK(bm_only.cluster_sensor_keys[1] == "thermal1/BIG_MID");
		CHECK(bm_only.core_to_cluster[2] == 1);
		CHECK(bm_only.core_to_cluster[7] == 2);
	}
}

void test_soc_name_and_usb_pd() {
	TempDir tmp("dev");
	const fs::path proc = tmp.path / "proc";
	const fs::path sys = tmp.path / "sys";

	std::string compat_gs101("google,GS101 Raven\0google,GS101\0", 32);
	write_file(proc / "device-tree/compatible", compat_gs101);
	write_file(proc / "device-tree/model", "Raven DVT\0");
	CHECK(Pixel::is_tensor_soc(proc));
	CHECK(Pixel::detect_soc_name(proc) == "Google Tensor GS101");

	std::string compat_zuma("google,zuma\0", 12);
	write_file(proc / "device-tree/compatible", compat_zuma);
	CHECK(Pixel::is_tensor_soc(proc));
	CHECK(Pixel::detect_soc_name(proc) == "Google Tensor G3");

	std::string compat_laguna("google,laguna\0", 14);
	write_file(proc / "device-tree/compatible", compat_laguna);
	CHECK(Pixel::is_tensor_soc(proc));
	CHECK(Pixel::detect_soc_name(proc) == "Google Tensor G5");

	std::string compat_lga("google,lga-rango\0google,lga\0", 28);
	write_file(proc / "device-tree/compatible", compat_lga);
	CHECK(Pixel::is_tensor_soc(proc));
	CHECK(Pixel::detect_soc_name(proc) == "Google Tensor G5");

	std::string compat_rango("google,rango\0", 13);
	write_file(proc / "device-tree/compatible", compat_rango);
	CHECK(Pixel::is_tensor_soc(proc));
	CHECK(Pixel::detect_soc_name(proc) == "Google Tensor G5");

	std::string compat_other("raspberrypi,5-model-b\0", 22);
	write_file(proc / "device-tree/compatible", compat_other);
	write_file(proc / "device-tree/model", "Raspberry Pi 5 Model B");
	CHECK(not Pixel::is_tensor_soc(proc));
	CHECK(Pixel::detect_soc_name(proc) == "Raspberry Pi 5 Model B");

	std::string compat_sm8150("google,flame\0qcom,sm8150\0", 25);
	write_file(proc / "device-tree/compatible", compat_sm8150);
	write_file(proc / "device-tree/model", "Google Pixel 4\0");
	CHECK(not Pixel::is_tensor_soc(proc));
	CHECK(Pixel::detect_soc_name(proc) == "Qualcomm Snapdragon 855");

	std::string compat_sm8450("sony,pdx223\0qcom,sm8450\0", 24);
	write_file(proc / "device-tree/compatible", compat_sm8450);
	write_file(proc / "device-tree/model", "Sony Xperia 1 IV\0");
	CHECK(not Pixel::is_tensor_soc(proc));
	CHECK(Pixel::detect_soc_name(proc) == "Qualcomm Snapdragon 8 Gen 1");

	std::string compat_sm6225("xiaomi,xun\0qcom,sm6225\0", 23);
	write_file(proc / "device-tree/compatible", compat_sm6225);
	write_file(proc / "device-tree/model", "Xiaomi Redmi Pad SE\0");
	CHECK(not Pixel::is_tensor_soc(proc));
	CHECK(Pixel::detect_soc_name(proc) == "Qualcomm Snapdragon 680");

	// USB-PD online via tcpm-source-psy
	const fs::path tcpm = sys / "class/power_supply/tcpm-source-psy-i2c-max77759tcpc";
	write_file(tcpm / "type", "USB\n");
	write_file(tcpm / "online", "1\n");
	write_file(tcpm / "voltage_now", "9000000\n");
	write_file(tcpm / "current_now", "2200000\n");
	write_file(tcpm / "usb_type", "C [PD] PD_PPS\n");

	const fs::path usb = sys / "class/power_supply/usb";
	write_file(usb / "type", "USB\n");
	write_file(usb / "online", "1\n");
	write_file(usb / "voltage_now", "5000000\n");
	write_file(usb / "usb_type", "Unknown SDP CDP [DCP]\n");

	auto pd = Pixel::read_usb_pd_status(sys);
	CHECK(pd.ac_online);
	CHECK(pd.is_pd);
	CHECK(pd.voltage_mv == 9000);
	CHECK(pd.current_ma == 2200);
	CHECK(pd.label == "PD 9V");

	// USB-PD PPS active: Linux TCPM reports online=2
	write_file(tcpm / "online", "2\n");
	write_file(tcpm / "voltage_now", "9000000\n");
	write_file(tcpm / "current_now", "2200000\n");
	write_file(tcpm / "usb_type", "C PD [PD_PPS]\n");
	auto pps = Pixel::read_usb_pd_status(sys);
	CHECK(pps.ac_online);
	CHECK(pps.is_pd);
	CHECK(pps.voltage_mv == 9000);
	CHECK(pps.label == "PD 9V");

	// Out-of-range corrupted USB-PD voltage must not overflow narrowing cast
	write_file(tcpm / "voltage_now", "999999999999999999\n");
	write_file(tcpm / "current_now", "999999999999999999\n");
	auto bad_pd = Pixel::read_usb_pd_status(sys);
	CHECK(bad_pd.ac_online);
	CHECK(bad_pd.voltage_mv == 0);
	CHECK(bad_pd.current_ma == 0);
	CHECK(bad_pd.label == "AC");

	// Offline state
	write_file(tcpm / "online", "0\n");
	write_file(usb / "online", "0\n");
	auto off = Pixel::read_usb_pd_status(sys);
	CHECK(not off.ac_online);
	CHECK(off.label.empty());

	// The Redmi Pad SE charger measures battery voltage, even when listed as USB.
	const auto bq = sys / "class/power_supply/bq25890-charger-0";
	write_file(bq / "type", "USB\n");
	write_file(bq / "online", "1\n");
	write_file(bq / "voltage_now", "4200000\n");
	write_file(bq / "current_now", "150000\n");
	auto xun = Pixel::read_usb_pd_status(sys);
	CHECK(xun.ac_online and xun.label == "AC");
	CHECK(xun.voltage_mv == 0 and xun.current_ma == 0);
	write_file(usb / "online", "1\n");
	CHECK(Pixel::read_usb_pd_status(sys).label == "USB 5V");
	fs::create_directories(usb / "device");
	fs::create_symlink("../../../bus/i2c/drivers/bq25890-charger", usb / "device/driver");
	CHECK(Pixel::read_usb_pd_status(sys).voltage_mv == 0);

	// Qualcomm SM8450 qcom-battmgr-usb (USB_PD_DRP, USB_PD_PPS, [PD_DRP], and -usb fallback)
	TempDir tmp_qcom("qcom_usb");
	const fs::path qsys = tmp_qcom.path / "sys";
	const fs::path qusb = qsys / "class/power_supply/qcom-battmgr-usb";
	write_file(qusb / "type", "USB_PD_DRP\n");
	write_file(qusb / "online", "1\n");
	write_file(qusb / "voltage_now", "9000000\n");
	write_file(qusb / "current_now", "2000000\n");
	auto qpd = Pixel::read_usb_pd_status(qsys);
	CHECK(qpd.ac_online);
	CHECK(qpd.is_pd);
	CHECK(qpd.voltage_mv == 9000);
	CHECK(qpd.current_ma == 2000);
	CHECK(qpd.label == "PD 9V");

	// [PD_DRP] in usb_type with generic USB type
	write_file(qusb / "type", "USB\n");
	write_file(qusb / "usb_type", "C SDP DCP [PD_DRP]\n");
	auto qdrp = Pixel::read_usb_pd_status(qsys);
	CHECK(qdrp.ac_online);
	CHECK(qdrp.is_pd);
	CHECK(qdrp.label == "PD 9V");

	// Missing type file falls back to -usb filename suffix
	fs::remove(qusb / "type");
	write_file(qusb / "usb_type", "C [SDP] DCP\n");
	write_file(qusb / "voltage_now", "5000000\n");
	auto qfallback = Pixel::read_usb_pd_status(qsys);
	CHECK(qfallback.ac_online);
	CHECK(not qfallback.is_pd);
	CHECK(qfallback.voltage_mv == 5000);
	CHECK(qfallback.label == "USB 5V");
}

void test_odpm_startup_unreadable_and_per_rail_staleness() {
	// 1. Meter unreadable at startup must be retained, suppress partial totals, and recover once readable.
	{
		TempDir tmp("odpm_startup_unreadable");
		const fs::path sys = tmp.path / "sys";
		const fs::path d0 = sys / "bus/iio/devices/iio:device0";
		const fs::path d1 = sys / "bus/iio/devices/iio:device1";

		write_file(d0 / "name", "s2mpg10-odpm\n");
		write_file(d0 / "enabled_rails", "CH0[S2M_VDD_CPUCL2]:CPU(BIG)\n");
		write_file(d0 / "energy_value",
			"t=1000\n"
			"CH0(T=1000)[S2M_VDD_CPUCL2], 100000\n");

		// Second meter is discovered by name, but energy_value and enabled_rails do not exist yet at init().
		write_file(d1 / "name", "s2mpg11-odpm\n");

		Pixel::OdpmReader odpm;
		CHECK(odpm.init(sys));
		CHECK(odpm.has_unknown_devices());

		// Advance d0 while d1 is still unreadable: MUST NOT report partial total or valid CPU (unknown domains on d1).
		write_file(d0 / "energy_value",
			"t=2000\n"
			"CH0(T=2000)[S2M_VDD_CPUCL2], 600000\n");
		CHECK(not odpm.sample(true, 0));
		CHECK(not odpm.has_valid_total());
		CHECK(not odpm.has_valid_cpu());

		// BUG073: enabled_rails becomes readable BEFORE energy_value: domains_known flips true and global domains recompute!
		write_file(d1 / "enabled_rails", "CH0[S2S_VDD_G3D]:GPU\n");
		CHECK(not odpm.sample(true, 0));
		CHECK(not odpm.has_unknown_devices());
		CHECK(odpm.has_gpu());
		CHECK(not odpm.has_valid_gpu());
		CHECK(odpm.has_valid_cpu()); // d1's domains are now known (GPU only), so d0's CPU reading is valid

		// Now d1 energy_value becomes readable: first sample loads d1 baseline (still no delta on d1 -> total still invalid).
		write_file(d1 / "energy_value",
			"t=2000\n"
			"CH0(T=2000)[S2S_VDD_G3D], 50000\n");
		write_file(d0 / "energy_value",
			"t=3000\n"
			"CH0(T=3000)[S2M_VDD_CPUCL2], 1100000\n");
		CHECK(not odpm.sample(true, 0));
		CHECK(not odpm.has_unknown_devices());
		CHECK(not odpm.has_valid_total());
		CHECK(not odpm.has_valid_gpu());
		CHECK(odpm.has_valid_cpu());

		// Next tick advances both meters: full combined total and GPU recover!
		write_file(d0 / "energy_value",
			"t=4000\n"
			"CH0(T=4000)[S2M_VDD_CPUCL2], 1600000\n");
		write_file(d1 / "energy_value",
			"t=4000\n"
			"CH0(T=4000)[S2S_VDD_G3D], 450000\n");
		CHECK(odpm.sample(true, 0));
		CHECK(odpm.has_valid_total());
		CHECK(odpm.has_valid_cpu());
		CHECK(odpm.has_valid_gpu());
		CHECK_NEAR(odpm.cpu_mw(), 500.0, 1e-6);
		CHECK_NEAR(odpm.gpu_mw(), 200.0, 1e-6);
		CHECK_NEAR(odpm.total_mw(), 700.0, 1e-6);
	}

	// 2. Single stalled rail on the SAME meter as an advancing CPU rail must expire per-rail!
	{
		TempDir tmp("odpm_per_rail_stale");
		const fs::path sys = tmp.path / "sys";
		const fs::path d0 = sys / "bus/iio/devices/iio:device0";

		write_file(d0 / "name", "s2mpg10-odpm\n");
		write_file(d0 / "enabled_rails",
			"CH0[S2M_VDD_CPUCL2]:CPU(BIG)\n"
			"CH1[S2S_VDD_G3D]:GPU\n");
		write_file(d0 / "energy_value",
			"t=1000\n"
			"CH0(T=1000)[S2M_VDD_CPUCL2], 100000\n"
			"CH1(T=1000)[S2S_VDD_G3D], 200000\n");

		Pixel::OdpmReader odpm;
		CHECK(odpm.init(sys));

		// Both rails advance -> both valid (CPU 500 mW, GPU 200 mW, total 700 mW)
		write_file(d0 / "energy_value",
			"t=2000\n"
			"CH0(T=2000)[S2M_VDD_CPUCL2], 600000\n"
			"CH1(T=2000)[S2S_VDD_G3D], 400000\n");
		CHECK(odpm.sample(true, 0, 15));
		CHECK(odpm.has_valid_cpu());
		CHECK(odpm.has_valid_gpu());
		CHECK(odpm.has_valid_total());
		CHECK_NEAR(odpm.gpu_mw(), 200.0, 1e-6);

		// Sleep past max_stale_ms (15 ms), then advance ONLY CPU rail while GPU rail stays frozen at T=2000!
		std::this_thread::sleep_for(std::chrono::milliseconds(30));
		write_file(d0 / "energy_value",
			"t=3000\n"
			"CH0(T=3000)[S2M_VDD_CPUCL2], 1100000\n"
			"CH1(T=2000)[S2S_VDD_G3D], 400000\n");
		CHECK(not odpm.sample(true, 0, 15));
		CHECK(odpm.has_valid_cpu());
		CHECK_NEAR(odpm.cpu_mw(), 500.0, 1e-6);
		CHECK(not odpm.has_valid_gpu());
		CHECK_NEAR(odpm.gpu_mw(), 0.0, 1e-6);
		CHECK(not odpm.has_valid_total());
		CHECK_NEAR(odpm.total_mw(), 0.0, 1e-6);

		// When GPU rail resumes advancing, GPU and total recover cleanly
		write_file(d0 / "energy_value",
			"t=4000\n"
			"CH0(T=4000)[S2M_VDD_CPUCL2], 1600000\n"
			"CH1(T=4000)[S2S_VDD_G3D], 700000\n");
		CHECK(odpm.sample(true, 0, 15));
		CHECK(odpm.has_valid_gpu());
		CHECK(odpm.has_valid_total());
		CHECK_NEAR(odpm.gpu_mw(), 150.0, 1e-6);
		CHECK_NEAR(odpm.total_mw(), 650.0, 1e-6);
	}
}

} // namespace

int main() {
	test_odpm_reader();
	test_odpm_tensor_g5_cpm();
	test_mali_reader();
	test_powervr_reader();
	test_edgetpu_reader();
	test_thermal_and_clusters();
	test_soc_name_and_usb_pd();
	test_odpm_startup_unreadable_and_per_rail_staleness();

	if (g_failures > 0) {
		std::cerr << g_failures << " test check(s) FAILED.\n";
		return 1;
	}
	std::cout << "All Pixel btop telemetry C++ unit tests PASSED.\n";
	return 0;
}
