/* Copyright 2026 headless-phone contributors

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
*/

#pragma once

#include <algorithm>
#include <cctype>
#include <charconv>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <limits>
#include <optional>
#include <string>
#include <string_view>
#include <system_error>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

namespace Pixel {

namespace detail {

inline std::string trim_copy(std::string_view sv) {
	while (not sv.empty() and (sv.front() == ' ' or sv.front() == '\t' or sv.front() == '\r' or sv.front() == '\n' or sv.front() == '\0'))
		sv.remove_prefix(1);
	while (not sv.empty() and (sv.back() == ' ' or sv.back() == '\t' or sv.back() == '\r' or sv.back() == '\n' or sv.back() == '\0'))
		sv.remove_suffix(1);
	return std::string(sv);
}

inline std::string to_lower_ascii(std::string_view sv) {
	std::string out;
	out.reserve(sv.size());
	for (unsigned char c : sv)
		out.push_back(static_cast<char>(std::tolower(c)));
	return out;
}

inline std::optional<std::string> read_text_file(const std::filesystem::path& path, size_t max_bytes = 65536) {
	std::ifstream f(path, std::ios::in | std::ios::binary);
	if (not f.is_open()) return std::nullopt;
	std::string buf;
	buf.resize(max_bytes);
	f.read(buf.data(), static_cast<std::streamsize>(max_bytes));
	if (f.bad()) return std::nullopt;
	const auto n = f.gcount();
	if (n < 0) return std::nullopt;
	buf.resize(static_cast<size_t>(n));
	return buf;
}

template <typename IntT>
inline std::optional<IntT> parse_int_sv(std::string_view sv) {
	while (not sv.empty() and (sv.front() == ' ' or sv.front() == '\t' or sv.front() == '\r' or sv.front() == '\n'))
		sv.remove_prefix(1);
	while (not sv.empty() and (sv.back() == ' ' or sv.back() == '\t' or sv.back() == '\r' or sv.back() == '\n'))
		sv.remove_suffix(1);
	if (sv.empty()) return std::nullopt;
	IntT value{};
	const auto* first = sv.data();
	const auto* last = sv.data() + sv.size();
	auto [ptr, ec] = std::from_chars(first, last, value);
	if (ec != std::errc{} or ptr != last) return std::nullopt;
	return value;
}

template <typename IntT>
inline std::optional<IntT> read_int_file(const std::filesystem::path& path) {
	auto raw = read_text_file(path, 256);
	if (not raw) return std::nullopt;
	std::string_view sv(*raw);
	while (not sv.empty() and (sv.front() == ' ' or sv.front() == '\t' or sv.front() == '\r' or sv.front() == '\n'))
		sv.remove_prefix(1);
	size_t end = 0;
	while (end < sv.size() and sv[end] != ' ' and sv[end] != '\t' and sv[end] != '\r' and sv[end] != '\n')
		++end;
	return parse_int_sv<IntT>(sv.substr(0, end));
}

inline unsigned int normalize_freq_mhz(uint64_t raw) {
	if (raw >= 10'000'000ULL) return static_cast<unsigned int>((raw + 500'000ULL) / 1'000'000ULL);
	if (raw > 10'000ULL) return static_cast<unsigned int>((raw + 500ULL) / 1'000ULL);
	return static_cast<unsigned int>(raw);
}

inline std::vector<std::filesystem::path> sorted_dir_entries(const std::filesystem::path& dir) {
	std::vector<std::filesystem::path> out;
	std::error_code ec;
	if (not std::filesystem::is_directory(dir, ec)) return out;
	for (const auto& entry : std::filesystem::directory_iterator(dir, ec)) {
		if (ec) break;
		out.push_back(entry.path());
	}
	std::sort(out.begin(), out.end());
	return out;
}

inline std::optional<std::filesystem::path> find_mem_devfreq_path(const std::filesystem::path& sysfs_root) {
	const auto devfreq_root = sysfs_root / "class" / "devfreq";
	std::optional<std::filesystem::path> fallback;
	for (const auto& df : sorted_dir_entries(devfreq_root)) {
		const auto df_lc = to_lower_ascii(df.filename().string());
		const bool is_primary =
			df_lc == "gmc_freq"
			or df_lc.ends_with(".gmc_freq")
			or df_lc.find("devfreq_mif") != std::string::npos
			or df_lc.ends_with(".mif");
		const bool is_secondary =
			df_lc == "memss_freq"
			or df_lc.ends_with(".memss_freq");
		if (not is_primary and not is_secondary) continue;
		if (read_int_file<uint64_t>(df / "cur_freq").has_value()) {
			if (is_primary) return df / "cur_freq";
			if (not fallback) fallback = df / "cur_freq";
		}
	}
	return fallback;
}

} // namespace detail

// ---------------------------------------------------------------------------
// Google Tensor ODPM IIO power-rail reader (s2mpg10-odpm / s2mpg11-odpm / cpm:ODPM)
// Units verified on GS101 & Tensor G5: T in milliseconds, energy in microjoules
// (uW*s), so delta_energy_uJ / delta_time_ms == milliwatts (mW).
// Tracks per-device and per-domain health/freshness so partial meter failures
// or stalled counters never masquerade as valid total/domain power readings.
// ---------------------------------------------------------------------------

class OdpmReader {
public:
	enum class Domain : uint8_t {
		Other = 0,
		Cpu,
		Gpu,
		Tpu,
		Ddr,
	};

	struct RailState {
		std::string subsystem;
		Domain domain = Domain::Other;
		uint64_t prev_t_ms = 0;
		uint64_t prev_e_uj = 0;
		double last_mw = 0.0;
		bool has_baseline = false;
		bool has_sample = false;
		bool has_tick = false;
		bool valid = false;
		std::chrono::steady_clock::time_point last_tick_tp{};
	};

	struct DeviceInfo {
		std::string chip;
		std::filesystem::path dev_dir;
		std::filesystem::path energy_path;
		std::unordered_map<std::string, RailState> rails;
		bool baseline_loaded = false;
		bool domains_known = false;
		bool read_ok = false;
		bool owns_cpu = false;
		bool owns_gpu = false;
		bool owns_tpu = false;
		bool owns_ddr = false;
	};

	static Domain classify_rail(std::string_view rail_name, std::string_view subsystem) {
		const std::string sub_lc = detail::to_lower_ascii(subsystem);
		const std::string rail_lc = detail::to_lower_ascii(rail_name);
		if (sub_lc.starts_with("cpu")
			or rail_lc.find("cpucl") != std::string::npos
			or rail_lc.find("vdd_cpu") != std::string::npos)
			return Domain::Cpu;
		if (sub_lc == "gpu"
			or sub_lc.starts_with("gpu(")
			or rail_lc.find("g3d") != std::string::npos
			or rail_lc.find("vdd_gpu") != std::string::npos
			or rail_lc.find("_gpu") != std::string::npos)
			return Domain::Gpu;
		if (sub_lc == "tpu"
			or sub_lc.starts_with("tpu(")
			or rail_lc.find("tpu") != std::string::npos)
			return Domain::Tpu;
		if (sub_lc == "ddr"
			or sub_lc.starts_with("ddr(")
			or sub_lc == "mif"
			or sub_lc == "mem"
			or sub_lc == "memory"
			or sub_lc == "gmc"
			or rail_lc.find("vddq_mem") != std::string::npos
			or rail_lc.find("vdd2h_mem") != std::string::npos
			or rail_lc.find("vdd2l") != std::string::npos
			or rail_lc.find("vdd_mif") != std::string::npos
			or rail_lc.find("vdd_mem") != std::string::npos
			or rail_lc.find("vdd_ddr") != std::string::npos
			or rail_lc.find("vdd_gmc") != std::string::npos)
			return Domain::Ddr;
		return Domain::Other;
	}

	static std::unordered_map<std::string, std::string> parse_enabled_rails(std::string_view text) {
		std::unordered_map<std::string, std::string> out;
		size_t pos = 0;
		while (pos < text.size()) {
			size_t nl = text.find('\n', pos);
			if (nl == std::string_view::npos) nl = text.size();
			std::string line = detail::trim_copy(text.substr(pos, nl - pos));
			pos = (nl < text.size()) ? (nl + 1) : text.size();
			if (line.size() < 6 or not line.starts_with("CH")) continue;
			const size_t lb = line.find('[');
			const size_t rb = (lb != std::string::npos) ? line.find(']', lb + 1) : std::string::npos;
			if (lb == std::string::npos or rb == std::string::npos or rb + 1 >= line.size() or line[rb + 1] != ':')
				continue;
			std::string rail = detail::trim_copy(std::string_view(line).substr(lb + 1, rb - lb - 1));
			std::string sub = detail::trim_copy(std::string_view(line).substr(rb + 2));
			if (not rail.empty())
				out[std::move(rail)] = std::move(sub);
		}
		return out;
	}

	struct EnergyReading {
		std::string rail;
		uint64_t timestamp_ms = 0;
		uint64_t energy_uj = 0;
	};

	static std::vector<EnergyReading> parse_energy_value(std::string_view text) {
		std::vector<EnergyReading> out;
		size_t pos = 0;
		while (pos < text.size()) {
			size_t nl = text.find('\n', pos);
			if (nl == std::string_view::npos) nl = text.size();
			std::string line = detail::trim_copy(text.substr(pos, nl - pos));
			pos = (nl < text.size()) ? (nl + 1) : text.size();
			if (line.size() < 10 or not line.starts_with("CH")) continue;
			const size_t t_pos = line.find("(T=");
			const size_t rp = (t_pos != std::string::npos) ? line.find(")[", t_pos + 3) : std::string::npos;
			const size_t rb = (rp != std::string::npos) ? line.find("],", rp + 2) : std::string::npos;
			if (t_pos == std::string::npos or rp == std::string::npos or rb == std::string::npos)
				continue;
			auto ts = detail::parse_int_sv<uint64_t>(std::string_view(line).substr(t_pos + 3, rp - (t_pos + 3)));
			std::string rail = detail::trim_copy(std::string_view(line).substr(rp + 2, rb - (rp + 2)));
			auto uj = detail::parse_int_sv<uint64_t>(std::string_view(line).substr(rb + 2));
			if (ts and uj and not rail.empty()) {
				out.push_back(EnergyReading{std::move(rail), *ts, *uj});
			}
		}
		return out;
	}

	bool init(const std::filesystem::path& sysfs_root = "/sys") {
		reset();
		const auto iio_root = sysfs_root / "bus" / "iio" / "devices";
		for (const auto& dev_dir : detail::sorted_dir_entries(iio_root)) {
			const auto fname = dev_dir.filename().string();
			if (not fname.starts_with("iio:device")) continue;
			auto name_raw = detail::read_text_file(dev_dir / "name", 256);
			if (not name_raw) continue;
			const std::string chip = detail::trim_copy(*name_raw);
			if (detail::to_lower_ascii(chip).find("odpm") == std::string::npos) continue;

			// Always retain every discovered ODPM meter even if energy_value is
			// temporarily unreadable at startup, so totals never silently omit a meter
			// and subsequent sample() calls can retry loading its baseline.
			DeviceInfo info;
			info.chip = chip;
			info.dev_dir = dev_dir;
			info.energy_path = dev_dir / "energy_value";
			try_load_device_baseline(info);
			devices_.push_back(std::move(info));
		}
		recompute_global_domains();
		last_poll_ = std::chrono::steady_clock::now();
		initialized_ = not devices_.empty();
		return initialized_;
	}

	void reset() {
		devices_.clear();
		initialized_ = false;
		has_cpu_ = false;
		has_gpu_ = false;
		has_tpu_ = false;
		has_ddr_ = false;
		cpu_valid_ = false;
		gpu_valid_ = false;
		tpu_valid_ = false;
		ddr_valid_ = false;
		total_valid_ = false;
		rail_count_ = 0;
		cpu_mw_ = 0.0;
		gpu_mw_ = 0.0;
		tpu_mw_ = 0.0;
		ddr_mw_ = 0.0;
		total_mw_ = 0.0;
	}

	bool sample(bool force = false, int min_interval_ms = 40, int max_stale_ms = 10000) {
		if (not initialized_) return false;
		const auto now = std::chrono::steady_clock::now();
		if (not force and has_any_valid()) {
			const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(now - last_poll_).count();
			if (elapsed < min_interval_ms) return total_valid_;
		}
		last_poll_ = now;

		bool domains_changed = false;
		for (auto& dev : devices_) {
			if (not dev.baseline_loaded) {
				if (try_load_device_baseline(dev)) {
					domains_changed = true;
				}
				dev.read_ok = dev.baseline_loaded;
				continue;
			}

			auto energy_raw = detail::read_text_file(dev.energy_path);
			if (not energy_raw) {
				dev.read_ok = false;
				for (auto& [_, st] : dev.rails) st.valid = false;
				continue;
			}
			auto readings = parse_energy_value(*energy_raw);
			if (readings.empty()) {
				dev.read_ok = false;
				for (auto& [_, st] : dev.rails) st.valid = false;
				continue;
			}

			dev.read_ok = true;
			std::unordered_set<std::string_view> seen_rails;

			for (const auto& r : readings) {
				auto it = dev.rails.find(r.rail);
				if (it == dev.rails.end()) continue;
				if (not seen_rails.insert(it->first).second) continue;
				auto& st = it->second;
				if (not st.has_baseline) {
					st.prev_t_ms = r.timestamp_ms;
					st.prev_e_uj = r.energy_uj;
					st.has_baseline = true;
					st.valid = false;
					continue;
				}
				if (r.timestamp_ms > st.prev_t_ms and r.energy_uj >= st.prev_e_uj) {
					const uint64_t dt = r.timestamp_ms - st.prev_t_ms;
					const uint64_t de = r.energy_uj - st.prev_e_uj;
					const double mw = static_cast<double>(de) / static_cast<double>(dt);
					st.prev_t_ms = r.timestamp_ms;
					st.prev_e_uj = r.energy_uj;
					// Reject implausible corrupted readings (> 200 W on a single mobile PMIC rail)
					if (std::isfinite(mw) and mw >= 0.0 and mw <= 200'000.0) {
						st.last_mw = mw;
						st.has_sample = true;
						st.has_tick = true;
						st.last_tick_tp = now;
						st.valid = true;
					} else {
						st.has_sample = false;
						st.has_tick = false;
						st.valid = false;
					}
				} else if (r.timestamp_ms < st.prev_t_ms or r.energy_uj < st.prev_e_uj) {
					// Hardware counter reset or wraparound: re-baseline and invalidate until next advancing tick
					st.prev_t_ms = r.timestamp_ms;
					st.prev_e_uj = r.energy_uj;
					st.has_sample = false;
					st.has_tick = false;
					st.valid = false;
				} else {
					// This individual rail's timestamp did not advance: enforce per-rail staleness limit
					if (st.has_sample and st.has_tick) {
						const auto stale_ms = std::chrono::duration_cast<std::chrono::milliseconds>(now - st.last_tick_tp).count();
						st.valid = (stale_ms <= max_stale_ms);
					} else {
						st.valid = false;
					}
				}
			}

			// Any known rail missing from this energy_value snapshot becomes invalid
			for (auto& [rail_name, st] : dev.rails) {
				if (seen_rails.find(rail_name) == seen_rails.end()) {
					st.valid = false;
				}
			}
		}

		if (domains_changed) {
			recompute_global_domains();
		}

		const bool any_unknown = has_unknown_devices();
		bool all_valid = not devices_.empty() and not any_unknown;
		bool cpu_ok = has_cpu_ and not any_unknown;
		bool gpu_ok = has_gpu_ and not any_unknown;
		bool tpu_ok = has_tpu_ and not any_unknown;
		bool ddr_ok = has_ddr_ and not any_unknown;
		double cpu_sum = 0.0, gpu_sum = 0.0, tpu_sum = 0.0, ddr_sum = 0.0, total_sum = 0.0;

		for (const auto& dev : devices_) {
			if (not dev.baseline_loaded or not dev.read_ok or dev.rails.empty()) {
				all_valid = false;
				if (dev.owns_cpu) cpu_ok = false;
				if (dev.owns_gpu) gpu_ok = false;
				if (dev.owns_tpu) tpu_ok = false;
				if (dev.owns_ddr) ddr_ok = false;
				continue;
			}
			for (const auto& [_, st] : dev.rails) {
				if (not st.valid) {
					all_valid = false;
					switch (st.domain) {
						case Domain::Cpu: cpu_ok = false; break;
						case Domain::Gpu: gpu_ok = false; break;
						case Domain::Tpu: tpu_ok = false; break;
						case Domain::Ddr: ddr_ok = false; break;
						case Domain::Other: break;
					}
					continue;
				}
				total_sum += st.last_mw;
				switch (st.domain) {
					case Domain::Cpu: cpu_sum += st.last_mw; break;
					case Domain::Gpu: gpu_sum += st.last_mw; break;
					case Domain::Tpu: tpu_sum += st.last_mw; break;
					case Domain::Ddr: ddr_sum += st.last_mw; break;
					case Domain::Other: break;
				}
			}
		}

		cpu_valid_ = cpu_ok;
		gpu_valid_ = gpu_ok;
		tpu_valid_ = tpu_ok;
		ddr_valid_ = ddr_ok;
		total_valid_ = all_valid;

		cpu_mw_ = cpu_valid_ ? cpu_sum : 0.0;
		gpu_mw_ = gpu_valid_ ? gpu_sum : 0.0;
		tpu_mw_ = tpu_valid_ ? tpu_sum : 0.0;
		ddr_mw_ = ddr_valid_ ? ddr_sum : 0.0;
		total_mw_ = total_valid_ ? total_sum : 0.0;

		return total_valid_;
	}

	bool available() const { return initialized_; }
	bool has_sample() const { return total_valid_; }
	bool has_any_valid() const { return cpu_valid_ or gpu_valid_ or tpu_valid_ or ddr_valid_ or total_valid_; }
	bool has_unknown_devices() const {
		for (const auto& dev : devices_) {
			if (not dev.domains_known) return true;
		}
		return false;
	}
	bool has_cpu() const { return initialized_ and has_cpu_; }
	bool has_gpu() const { return initialized_ and has_gpu_; }
	bool has_tpu() const { return initialized_ and has_tpu_; }
	bool has_ddr() const { return initialized_ and has_ddr_; }
	bool has_valid_cpu() const { return cpu_valid_; }
	bool has_valid_gpu() const { return gpu_valid_; }
	bool has_valid_tpu() const { return tpu_valid_; }
	bool has_valid_ddr() const { return ddr_valid_; }
	bool has_valid_total() const { return total_valid_; }
	size_t rail_count() const { return rail_count_; }

	double cpu_mw() const { return cpu_mw_; }
	double gpu_mw() const { return gpu_mw_; }
	double tpu_mw() const { return tpu_mw_; }
	double ddr_mw() const { return ddr_mw_; }
	double total_mw() const { return total_mw_; }

private:
	bool try_load_device_baseline(DeviceInfo& info) {
		std::unordered_map<std::string, std::string> meta;
		if (auto meta_raw = detail::read_text_file(info.dev_dir / "enabled_rails")) {
			meta = parse_enabled_rails(*meta_raw);
		}
		auto energy_raw = detail::read_text_file(info.energy_path);
		if (energy_raw) {
			auto readings = parse_energy_value(*energy_raw);
			if (not readings.empty()) {
				info.rails.clear();
				info.owns_cpu = info.owns_gpu = info.owns_tpu = info.owns_ddr = false;
				for (const auto& r : readings) {
					RailState st;
					if (auto it = meta.find(r.rail); it != meta.end()) {
						st.subsystem = it->second;
					}
					st.domain = classify_rail(r.rail, st.subsystem);
					st.prev_t_ms = r.timestamp_ms;
					st.prev_e_uj = r.energy_uj;
					st.has_baseline = true;
					st.valid = false;
					if (st.domain == Domain::Cpu) info.owns_cpu = true;
					else if (st.domain == Domain::Gpu) info.owns_gpu = true;
					else if (st.domain == Domain::Tpu) info.owns_tpu = true;
					else if (st.domain == Domain::Ddr) info.owns_ddr = true;
					info.rails.emplace(r.rail, std::move(st));
				}
				info.baseline_loaded = true;
				info.domains_known = true;
				info.read_ok = true;
				return true;
			}
		}
		// energy_value unavailable/empty: learn domain ownership from enabled_rails if readable
		if (not meta.empty()) {
			info.owns_cpu = info.owns_gpu = info.owns_tpu = info.owns_ddr = false;
			for (const auto& [rail_name, sub] : meta) {
				const Domain d = classify_rail(rail_name, sub);
				if (d == Domain::Cpu) info.owns_cpu = true;
				else if (d == Domain::Gpu) info.owns_gpu = true;
				else if (d == Domain::Tpu) info.owns_tpu = true;
				else if (d == Domain::Ddr) info.owns_ddr = true;
			}
			info.domains_known = true;
		}
		info.baseline_loaded = false;
		info.read_ok = false;
		return false;
	}

	void recompute_global_domains() {
		has_cpu_ = has_gpu_ = has_tpu_ = has_ddr_ = false;
		rail_count_ = 0;
		for (const auto& dev : devices_) {
			if (dev.owns_cpu) has_cpu_ = true;
			if (dev.owns_gpu) has_gpu_ = true;
			if (dev.owns_tpu) has_tpu_ = true;
			if (dev.owns_ddr) has_ddr_ = true;
			rail_count_ += dev.rails.size();
		}
	}
	std::vector<DeviceInfo> devices_;
	std::chrono::steady_clock::time_point last_poll_{};
	bool initialized_ = false;
	bool has_cpu_ = false;
	bool has_gpu_ = false;
	bool has_tpu_ = false;
	bool has_ddr_ = false;
	bool cpu_valid_ = false;
	bool gpu_valid_ = false;
	bool tpu_valid_ = false;
	bool ddr_valid_ = false;
	bool total_valid_ = false;
	size_t rail_count_ = 0;
	double cpu_mw_ = 0.0;
	double gpu_mw_ = 0.0;
	double tpu_mw_ = 0.0;
	double ddr_mw_ = 0.0;
	double total_mw_ = 0.0;
};

// ---------------------------------------------------------------------------
// Device-Tree SoC identification & USB-PD / AC power supply helpers
// ---------------------------------------------------------------------------

inline bool is_tensor_soc(const std::filesystem::path& proc_root = "/proc") {
	auto compat = detail::read_text_file(proc_root / "device-tree" / "compatible", 4096);
	if (not compat) return false;
	const std::string lc = detail::to_lower_ascii(*compat);
	return lc.find("google,gs101") != std::string::npos
		or lc.find("google,gs201") != std::string::npos
		or lc.find("google,zumapro") != std::string::npos
		or lc.find("google,zuma") != std::string::npos
		or lc.find("google,laguna") != std::string::npos
		or lc.find("google,lga") != std::string::npos
		or lc.find("google,rango") != std::string::npos;
}

inline std::string detect_soc_name(const std::filesystem::path& proc_root = "/proc") {
	if (auto compat = detail::read_text_file(proc_root / "device-tree" / "compatible", 4096)) {
		const std::string lc = detail::to_lower_ascii(*compat);
		if (lc.find("google,gs101") != std::string::npos) return "Google Tensor GS101";
		if (lc.find("google,gs201") != std::string::npos) return "Google Tensor G2";
		if (lc.find("google,zumapro") != std::string::npos) return "Google Tensor G4";
		if (lc.find("google,zuma") != std::string::npos) return "Google Tensor G3";
		if (lc.find("google,laguna") != std::string::npos
			or lc.find("google,lga") != std::string::npos
			or lc.find("google,rango") != std::string::npos) return "Google Tensor G5";
		if (lc.find("qcom,sm8150") != std::string::npos) return "Qualcomm Snapdragon 855";
		if (lc.find("qcom,sm8450") != std::string::npos) return "Qualcomm Snapdragon 8 Gen 1";
		if (lc.find("qcom,sm6225") != std::string::npos) return "Qualcomm Snapdragon 680";
	}
	if (auto model = detail::read_text_file(proc_root / "device-tree" / "model", 256)) {
		std::string cleaned = detail::trim_copy(*model);
		if (not cleaned.empty()) return cleaned;
	}
	return {};
}

struct UsbPdStatus {
	bool ac_online = false;
	bool is_pd = false;
	int voltage_mv = 0;
	int current_ma = 0;
	std::string label;
};

inline UsbPdStatus read_usb_pd_status(const std::filesystem::path& sysfs_root = "/sys") {
	UsbPdStatus out;
	const auto ps_root = sysfs_root / "class" / "power_supply";
	int best_score = 0;

	for (const auto& entry : detail::sorted_dir_entries(ps_root)) {
		const auto fname = detail::to_lower_ascii(entry.filename().string());
		auto online = detail::read_int_file<int>(entry / "online");
		if (not online or *online < 1) continue;

		auto type_raw = detail::read_text_file(entry / "type", 64);
		const std::string ptype = type_raw ? detail::to_lower_ascii(detail::trim_copy(*type_raw)) : "";
		const bool is_tcpm = fname.starts_with("tcpm-source-psy");
		const bool is_ext = is_tcpm
			or ptype.starts_with("usb")
			or ptype == "mains"
			or fname == "usb"
			or fname == "main-charger"
			or fname.ends_with("-usb");
		if (not is_ext) continue;

		bool is_pd = ptype.starts_with("usb_pd");
		if (auto usb_type = detail::read_text_file(entry / "usb_type", 128)) {
			if (usb_type->find("[PD]") != std::string::npos
				or usb_type->find("[PD_PPS]") != std::string::npos
				or usb_type->find("[PD_DRP]") != std::string::npos) {
				is_pd = true;
			}
		}

		// The bq25890 charger ADC reports battery-side readings. Keep its online status.
		std::error_code ec;
		const bool battery_adc = fname.starts_with("bq25890")
			or std::filesystem::read_symlink(entry / "device/driver", ec).filename().string().starts_with("bq25890");
		const int64_t raw_uv = battery_adc ? 0 : detail::read_int_file<int64_t>(entry / "voltage_now").value_or(0);
		const int64_t raw_ua = battery_adc ? 0 : detail::read_int_file<int64_t>(entry / "current_now").value_or(0);
		// Validate plausible USB-PD ranges in 64-bit before narrowing (0..60 V, 0..20 A)
		const int v_mv = (raw_uv >= 0 and raw_uv <= 60'000'000LL) ? static_cast<int>(raw_uv / 1000LL) : 0;
		const int c_ma = (raw_ua >= 0 and raw_ua <= 20'000'000LL) ? static_cast<int>(raw_ua / 1000LL) : 0;

		int score = 1;
		if (is_tcpm) score += 10;
		if (is_pd) score += 5;
		if (v_mv >= 4000) score += 2;

		if (score > best_score) {
			best_score = score;
			out.ac_online = true;
			out.is_pd = is_pd;
			out.voltage_mv = v_mv;
			out.current_ma = c_ma;
		}
	}

	if (out.ac_online) {
		const int64_t volts = (static_cast<int64_t>(out.voltage_mv) + 500LL) / 1000LL;
		if (out.is_pd and out.voltage_mv >= 4000) {
			out.label = "PD " + std::to_string(volts) + "V";
		} else if (out.voltage_mv >= 4000) {
			out.label = "USB " + std::to_string(volts) + "V";
		} else {
			out.label = "AC";
		}
	}
	return out;
}

// ---------------------------------------------------------------------------
// Thermal zone discovery & Pixel CPU cluster mapping
// ---------------------------------------------------------------------------

struct ThermalZoneInfo {
	std::string type;
	std::filesystem::path temp_path;
	int64_t temp_c = 0;
	int64_t crit_c = 95;
};

inline bool is_non_temperature_zone(std::string_view type_name) {
	const std::string lc = detail::to_lower_ascii(type_name);
	return lc == "soc" or lc == "battery_cycle" or lc == "mdis_morepower"
		or lc == "usbc-therm-adc" or lc == "thb_hda" or lc == "bcl";
}

inline bool is_valid_temp_mc(int64_t raw_mc) {
	return raw_mc >= 5000 and raw_mc <= 150000;
}

inline int64_t read_trip_crit_c(const std::filesystem::path& zone_dir, int64_t fallback_c = 95) {
	int64_t best_crit = 0;
	int64_t best_high = 0;
	std::error_code ec;
	for (int idx = 0; idx < 32; ++idx) {
		const auto temp_p = zone_dir / ("trip_point_" + std::to_string(idx) + "_temp");
		if (not std::filesystem::exists(temp_p, ec)) break;
		auto type_raw = detail::read_text_file(zone_dir / ("trip_point_" + std::to_string(idx) + "_type"), 128);
		if (not type_raw) continue;
		const std::string ttype = detail::to_lower_ascii(detail::trim_copy(*type_raw));
		auto val = detail::read_int_file<int64_t>(temp_p);
		if (not val or *val < 40000 or *val > 160000) continue;
		const int64_t deg = *val / 1000;
		if (ttype == "critical" or ttype == "hot") {
			best_crit = std::max(best_crit, deg);
		} else if (ttype == "high" or ttype == "passive") {
			best_high = std::max(best_high, deg);
		}
	}
	if (best_crit >= 50) return best_crit;
	if (best_high >= 50) return best_high;
	return fallback_c;
}

inline std::optional<ThermalZoneInfo> find_thermal_zone(
	const std::filesystem::path& sysfs_root,
	const std::vector<std::string_view>& match_types,
	int64_t fallback_crit = 110
) {
	const auto thermal_root = sysfs_root / "class" / "thermal";
	for (const auto& zdir : detail::sorted_dir_entries(thermal_root)) {
		if (not zdir.filename().string().starts_with("thermal_zone")) continue;
		auto type_raw = detail::read_text_file(zdir / "type", 128);
		if (not type_raw) continue;
		const std::string ztype = detail::trim_copy(*type_raw);
		const std::string ztype_lc = detail::to_lower_ascii(ztype);
		bool matched = false;
		for (auto target : match_types) {
			if (ztype_lc == detail::to_lower_ascii(target)) {
				matched = true;
				break;
			}
		}
		if (not matched) continue;
		const auto temp_p = zdir / "temp";
		auto raw = detail::read_int_file<int64_t>(temp_p);
		if (not raw or not is_valid_temp_mc(*raw)) continue;
		return ThermalZoneInfo{
			ztype,
			temp_p,
			*raw / 1000,
			read_trip_crit_c(zdir, fallback_crit),
		};
	}
	return std::nullopt;
}

struct CpuClusterThermalMap {
	std::vector<std::string> cluster_sensor_keys;
	std::unordered_map<int, int> core_to_cluster;
};

inline CpuClusterThermalMap map_cpu_cluster_thermals(
	const std::filesystem::path& sysfs_root,
	const std::string& little_key,
	const std::string& mid_key,
	const std::string& big_key,
	const std::string& big_mid_key = {}
) {
	CpuClusterThermalMap result;
	if (little_key.empty() and mid_key.empty() and big_mid_key.empty() and big_key.empty()) return result;

	struct PolicyGroup {
		uint64_t max_khz = 0;
		std::vector<int> cpus;
	};
	std::vector<PolicyGroup> policies;
	const auto cpufreq_root = sysfs_root / "devices" / "system" / "cpu" / "cpufreq";
	for (const auto& pdir : detail::sorted_dir_entries(cpufreq_root)) {
		if (not pdir.filename().string().starts_with("policy")) continue;
		auto rel_raw = detail::read_text_file(pdir / "related_cpus", 256);
		if (not rel_raw) continue;
		PolicyGroup pg;
		pg.max_khz = detail::read_int_file<uint64_t>(pdir / "cpuinfo_max_freq").value_or(0);
		std::string_view sv(*rel_raw);
		size_t i = 0;
		while (i < sv.size()) {
			while (i < sv.size() and (sv[i] == ' ' or sv[i] == '\t' or sv[i] == '\r' or sv[i] == '\n')) ++i;
			size_t j = i;
			while (j < sv.size() and sv[j] >= '0' and sv[j] <= '9') ++j;
			if (j > i) {
				if (auto cpu_id = detail::parse_int_sv<int>(sv.substr(i, j - i)))
					pg.cpus.push_back(*cpu_id);
			}
			i = (j > i) ? j : (i + 1);
		}
		if (not pg.cpus.empty()) policies.push_back(std::move(pg));
	}

	if (policies.empty()) return result;
	std::sort(policies.begin(), policies.end(), [](const PolicyGroup& a, const PolicyGroup& b) {
		if (a.max_khz != b.max_khz) return a.max_khz < b.max_khz;
		return a.cpus.front() < b.cpus.front();
	});

	std::vector<std::string> ordered_keys;
	if (not little_key.empty()) ordered_keys.push_back(little_key);
	if (not mid_key.empty()) ordered_keys.push_back(mid_key);
	if (not big_mid_key.empty()) ordered_keys.push_back(big_mid_key);
	if (not big_key.empty()) ordered_keys.push_back(big_key);
	result.cluster_sensor_keys = ordered_keys;

	for (size_t idx = 0; idx < policies.size(); ++idx) {
		int sensor_idx = 0;
		if (ordered_keys.size() == 1) {
			sensor_idx = 0;
		} else if (policies.size() == ordered_keys.size()) {
			sensor_idx = static_cast<int>(idx);
		} else if (idx == 0) {
			sensor_idx = 0;
		} else if (idx + 1 == policies.size()) {
			sensor_idx = static_cast<int>(ordered_keys.size() - 1);
		} else {
			sensor_idx = static_cast<int>(std::min(idx, ordered_keys.size() - 1));
		}
		for (int cpu_id : policies[idx].cpus) {
			result.core_to_cluster[cpu_id] = sensor_idx;
		}
	}
	return result;
}

// ---------------------------------------------------------------------------
// ARM Mali GPU sysfs reader (/sys/devices/platform/*.mali)
// ---------------------------------------------------------------------------

class MaliReader {
public:
	static std::string parse_gpu_name(std::string_view gpuinfo) {
		const std::string trimmed = detail::trim_copy(gpuinfo);
		if (trimmed.empty()) return "ARM Mali GPU";
		std::vector<std::string_view> tokens;
		std::string_view sv(trimmed);
		size_t i = 0;
		while (i < sv.size()) {
			while (i < sv.size() and (sv[i] == ' ' or sv[i] == '\t' or sv[i] == '\r' or sv[i] == '\n')) ++i;
			size_t j = i;
			while (j < sv.size() and sv[j] != ' ' and sv[j] != '\t' and sv[j] != '\r' and sv[j] != '\n') ++j;
			if (j > i) tokens.push_back(sv.substr(i, j - i));
			i = j;
		}
		if (tokens.empty()) return "ARM Mali GPU";
		if (tokens.size() >= 3 and tokens[0].starts_with("Mali")
			and detail::parse_int_sv<int>(tokens[1]).has_value()
			and detail::to_lower_ascii(tokens[2]).starts_with("core")) {
			return std::string(tokens[0]) + " MP" + std::string(tokens[1]);
		}
		return std::string(tokens[0]);
	}

	bool init(const std::filesystem::path& sysfs_root = "/sys") {
		reset();
		const auto plat_root = sysfs_root / "devices" / "platform";
		std::error_code ec;
		for (const auto& entry : detail::sorted_dir_entries(plat_root)) {
			const auto fname = entry.filename().string();
			if (not fname.ends_with(".mali")) continue;
			if (not std::filesystem::is_directory(entry, ec)) continue;

			const bool has_u = detail::read_int_file<int64_t>(entry / "utilization").has_value();
			const bool has_f = detail::read_int_file<uint64_t>(entry / "cur_freq").has_value();
			const bool has_m = detail::read_int_file<uint64_t>(entry / "total_gpu_mem").has_value();
			auto info_raw = detail::read_text_file(entry / "gpuinfo", 256);

			if (not (has_u or has_f or has_m or info_raw.has_value())) continue;

			dir_ = entry;
			name_ = info_raw ? parse_gpu_name(*info_raw) : "ARM Mali GPU";
			has_util_ = has_u;
			has_freq_ = has_f;
			has_mem_ = has_m;

			if (auto mem_df = detail::find_mem_devfreq_path(sysfs_root)) {
				mif_freq_path_ = std::move(*mem_df);
				has_mif_freq_ = true;
			}

			if (auto tz = find_thermal_zone(sysfs_root, {"g3d", "gpu", "mali"}, 110)) {
				temp_path_ = tz->temp_path;
				temp_max_c_ = tz->crit_c;
				has_temp_ = true;
			}

			available_ = true;
			return true;
		}
		return false;
	}

	void reset() {
		dir_.clear();
		mif_freq_path_.clear();
		temp_path_.clear();
		name_.clear();
		available_ = false;
		has_util_ = false;
		has_freq_ = false;
		has_mem_ = false;
		has_mif_freq_ = false;
		has_temp_ = false;
		temp_max_c_ = 110;
	}

	bool available() const { return available_; }
	const std::string& name() const { return name_; }
	bool has_util() const { return has_util_; }
	bool has_freq() const { return has_freq_; }
	bool has_mem() const { return has_mem_; }
	bool has_mif_freq() const { return has_mif_freq_; }
	bool has_temp() const { return has_temp_; }
	int64_t temp_max_c() const { return temp_max_c_; }

	long long read_util_percent() const {
		if (not has_util_) return 0;
		auto v = detail::read_int_file<long long>(dir_ / "utilization");
		return v ? std::clamp(*v, 0LL, 100LL) : 0LL;
	}

	unsigned int read_clock_mhz() const {
		if (not has_freq_) return 0;
		auto v = detail::read_int_file<uint64_t>(dir_ / "cur_freq");
		return v ? detail::normalize_freq_mhz(*v) : 0U;
	}

	long long read_mem_used_bytes() const {
		if (not has_mem_) return 0;
		auto v = detail::read_int_file<long long>(dir_ / "total_gpu_mem");
		return (v and *v >= 0) ? *v : 0LL;
	}

	long long read_mem_clock_mhz() const {
		if (not has_mif_freq_) return 0;
		auto v = detail::read_int_file<uint64_t>(mif_freq_path_);
		return v ? static_cast<long long>(detail::normalize_freq_mhz(*v)) : 0LL;
	}

	std::optional<long long> read_temp_c() const {
		if (not has_temp_) return std::nullopt;
		auto v = detail::read_int_file<int64_t>(temp_path_);
		if (not v or not is_valid_temp_mc(*v)) return std::nullopt;
		return static_cast<long long>(*v / 1000);
	}

private:
	std::filesystem::path dir_;
	std::filesystem::path mif_freq_path_;
	std::filesystem::path temp_path_;
	std::string name_;
	bool available_ = false;
	bool has_util_ = false;
	bool has_freq_ = false;
	bool has_mem_ = false;
	bool has_mif_freq_ = false;
	bool has_temp_ = false;
	int64_t temp_max_c_ = 110;
};

// ---------------------------------------------------------------------------
// Imagination PowerVR DXT GPU sysfs/devfreq reader (Tensor G5 pvrsrvkm.ko)
// Platform device: /sys/devices/platform/34800000.gpu0 (google,lga-gpu / img,gpu)
// Devfreq: /sys/class/devfreq/34800000.gpu0 (Hz -> MHz)
// Power state: power_state/{current,states,time_in_state_ms}
// Memory: total_page_count (* 4096) or /proc/meminfo Gpu: (kB * 1024)
// Memory devfreq: /sys/class/devfreq/{gmc_freq,memss_freq}
// Thermal zone: "GPU"
// ---------------------------------------------------------------------------

class PowerVrReader {
public:
	struct PowerStateSample {
		uint64_t active_ms = 0;
		uint64_t total_ms = 0;
	};

	static bool is_active_power_state(std::string_view state_name) {
		std::string s = detail::to_lower_ascii(detail::trim_copy(state_name));
		while (not s.empty() and s.back() == ':') s.pop_back();
		if (s.empty()) return false;
		if (s == "off" or s == "idle" or s == "sleep" or s == "suspend" or s == "suspended"
			or s == "standby" or s == "retention" or s == "cg" or s == "pg" or s == "0"
			or s.ends_with("_off") or s.starts_with("off_")
			or s.find("idle") != std::string::npos
			or s.find("sleep") != std::string::npos
			or s.find("suspend") != std::string::npos
			or s.find("retention") != std::string::npos
			or s.find("off") != std::string::npos) {
			return false;
		}
		if (s == "on" or s == "active" or s == "busy" or s == "running" or s == "awake" or s == "1"
			or s.ends_with("_on") or s.starts_with("on_")
			or s.find("active") != std::string::npos
			or s.find("busy") != std::string::npos
			or s.find("running") != std::string::npos
			or s.find("awake") != std::string::npos) {
			return true;
		}
		return false;
	}

	static std::optional<PowerStateSample> parse_power_state_times(
		std::string_view time_text,
		std::string_view states_text = {}
	) {
		auto tokenize = [](std::string_view sv) {
			std::vector<std::string_view> toks;
			size_t i = 0;
			while (i < sv.size()) {
				while (i < sv.size() and (sv[i] == ' ' or sv[i] == '\t' or sv[i] == '\r' or sv[i] == '\n')) ++i;
				size_t j = i;
				while (j < sv.size() and sv[j] != ' ' and sv[j] != '\t' and sv[j] != '\r' and sv[j] != '\n') ++j;
				if (j > i) toks.push_back(sv.substr(i, j - i));
				i = j;
			}
			return toks;
		};

		auto has_alpha = [](std::string_view sv) {
			for (unsigned char c : sv) {
				if (std::isalpha(c)) return true;
			}
			return false;
		};

		// Format 1: labeled lines ("OFF 12000\nON 3000\n" or "OFF: 12000\nON: 3000\n")
		PowerStateSample labeled;
		size_t labeled_count = 0;
		size_t pos = 0;
		while (pos < time_text.size()) {
			size_t nl = time_text.find('\n', pos);
			if (nl == std::string_view::npos) nl = time_text.size();
			std::string_view line = time_text.substr(pos, nl - pos);
			pos = (nl < time_text.size()) ? (nl + 1) : time_text.size();
			auto toks = tokenize(line);
			if (toks.size() < 2) continue;
			auto val = detail::parse_int_sv<uint64_t>(toks.back());
			if (not val) continue;
			std::string_view label;
			for (size_t k = 0; k + 1 < toks.size(); ++k) {
				if (has_alpha(toks[k])) {
					label = toks[k];
					break;
				}
			}
			if (label.empty()) continue;
			labeled.total_ms += *val;
			if (is_active_power_state(label)) labeled.active_ms += *val;
			++labeled_count;
		}
		if (labeled_count > 0) return labeled;

		// Format 2: parallel unlabeled values paired with power_state/states
		if (states_text.empty()) return std::nullopt;
		auto raw_states = tokenize(states_text);
		std::vector<std::string_view> state_names;
		state_names.reserve(raw_states.size());
		for (auto tok : raw_states) {
			// Skip numeric index prefixes like "0:" in "0: OFF"
			if (tok.size() >= 2 and tok.back() == ':') {
				if (detail::parse_int_sv<uint64_t>(tok.substr(0, tok.size() - 1)).has_value())
					continue;
			}
			state_names.push_back(tok);
		}
		auto raw_vals = tokenize(time_text);
		std::vector<uint64_t> vals;
		vals.reserve(raw_vals.size());
		for (auto tok : raw_vals) {
			auto v = detail::parse_int_sv<uint64_t>(tok);
			if (not v) return std::nullopt;
			vals.push_back(*v);
		}
		if (state_names.empty() or state_names.size() != vals.size()) return std::nullopt;

		PowerStateSample parallel;
		for (size_t k = 0; k < vals.size(); ++k) {
			parallel.total_ms += vals[k];
			if (is_active_power_state(state_names[k])) {
				parallel.active_ms += vals[k];
			}
		}
		return parallel;
	}

	static std::optional<long long> parse_meminfo_gpu_bytes(std::string_view text) {
		size_t pos = 0;
		while (pos < text.size()) {
			size_t nl = text.find('\n', pos);
			if (nl == std::string_view::npos) nl = text.size();
			std::string_view line = text.substr(pos, nl - pos);
			pos = (nl < text.size()) ? (nl + 1) : text.size();

			const size_t colon = line.find(':');
			if (colon == std::string_view::npos) continue;
			if (detail::trim_copy(line.substr(0, colon)) != "Gpu") continue;

			std::string_view rest = line.substr(colon + 1);
			size_t i = 0;
			while (i < rest.size() and (rest[i] == ' ' or rest[i] == '\t')) ++i;
			size_t j = i;
			while (j < rest.size() and rest[j] >= '0' and rest[j] <= '9') ++j;
			if (j == i) return std::nullopt;
			auto val = detail::parse_int_sv<uint64_t>(rest.substr(i, j - i));
			if (not val) return std::nullopt;

			const std::string unit = detail::to_lower_ascii(detail::trim_copy(rest.substr(j)));
			uint64_t mult = 1024ULL;
			if (unit == "b") mult = 1ULL;
			else if (unit == "mb") mult = 1024ULL * 1024ULL;
			else if (unit == "gb") mult = 1024ULL * 1024ULL * 1024ULL;
			else if (not unit.empty() and unit != "kb") return std::nullopt;

			const uint64_t max_ll = static_cast<uint64_t>(std::numeric_limits<long long>::max());
			if (*val > max_ll / mult) return std::nullopt;
			return static_cast<long long>(*val * mult);
		}
		return std::nullopt;
	}

	bool init(const std::filesystem::path& sysfs_root = "/sys", const std::filesystem::path& proc_root = "/proc") {
		reset();
		std::error_code ec;

		// 1. Scan platform devices for PowerVR GPU (e.g. 34800000.gpu0 / *.pvrsrvkm)
		const auto plat_root = sysfs_root / "devices" / "platform";
		for (const auto& entry : detail::sorted_dir_entries(plat_root)) {
			if (not std::filesystem::is_directory(entry, ec)) continue;
			if (not is_powervr_device(entry, /*allow_devfreq_name=*/false)) continue;
			auto df_dir = find_gpu_devfreq_dir(sysfs_root, entry);
			if (try_bind(sysfs_root, proc_root, entry, df_dir)) {
				return true;
			}
		}

		// 2. Fallback: scan /sys/class/devfreq for PowerVR GPU devfreq node (e.g. 34800000.gpu0)
		const auto df_root = sysfs_root / "class" / "devfreq";
		for (const auto& df : detail::sorted_dir_entries(df_root)) {
			if (not detail::read_int_file<uint64_t>(df / "cur_freq").has_value()) continue;
			std::filesystem::path plat;
			const auto dev_link = df / "device";
			if (std::filesystem::exists(dev_link, ec)) {
				auto resolved = std::filesystem::canonical(dev_link, ec);
				plat = ec ? dev_link : resolved;
				ec.clear();
			} else {
				const auto by_name = plat_root / df.filename();
				if (std::filesystem::is_directory(by_name, ec)) {
					plat = by_name;
				}
			}
			if (not plat.empty() and is_rejected_gpu_vendor(plat)) continue;
			const bool matched = (not plat.empty() and is_powervr_device(plat, /*allow_devfreq_name=*/false))
				or is_powervr_device(df, /*allow_devfreq_name=*/true);
			if (not matched) continue;
			if (try_bind(sysfs_root, proc_root, plat, df)) {
				return true;
			}
		}

		return false;
	}

	void reset() {
		plat_dir_.clear();
		cur_freq_path_.clear();
		min_freq_path_.clear();
		max_freq_path_.clear();
		util_path_.clear();
		time_in_state_path_.clear();
		states_path_.clear();
		current_state_path_.clear();
		cached_states_.clear();
		mem_path_.clear();
		mem_freq_path_.clear();
		temp_path_.clear();
		name_.clear();
		mem_source_ = MemSource::None;
		prev_power_state_.reset();
		last_util_pct_ = 0;
		has_util_delta_ = false;
		available_ = false;
		has_util_ = false;
		has_freq_ = false;
		has_mem_ = false;
		has_mem_freq_ = false;
		has_temp_ = false;
		temp_max_c_ = 110;
	}

	bool available() const { return available_; }
	const std::string& name() const { return name_; }
	bool has_util() const { return has_util_; }
	bool has_freq() const { return has_freq_; }
	bool has_min_max_freq() const { return not min_freq_path_.empty() or not max_freq_path_.empty(); }
	bool has_mem() const { return has_mem_; }
	bool has_mem_freq() const { return has_mem_freq_; }
	bool has_mif_freq() const { return has_mem_freq_; }
	bool has_temp() const { return has_temp_; }
	int64_t temp_max_c() const { return temp_max_c_; }

	long long read_util_percent() {
		if (not has_util_) return 0;
		if (not util_path_.empty()) {
			auto v = detail::read_int_file<long long>(util_path_);
			return v ? std::clamp(*v, 0LL, 100LL) : 0LL;
		}
		if (not time_in_state_path_.empty()) {
			if (auto raw = detail::read_text_file(time_in_state_path_)) {
				std::string states = cached_states_;
				if (states.empty() and not states_path_.empty()) {
					if (auto sr = detail::read_text_file(states_path_, 1024)) {
						states = *sr;
						cached_states_ = states;
					}
				}
				if (auto cur = parse_power_state_times(*raw, states)) {
					if (prev_power_state_) {
						if (cur->total_ms > prev_power_state_->total_ms
							and cur->active_ms >= prev_power_state_->active_ms
							and (cur->active_ms - prev_power_state_->active_ms) <= (cur->total_ms - prev_power_state_->total_ms)) {
							const uint64_t dt = cur->total_ms - prev_power_state_->total_ms;
							const uint64_t da = cur->active_ms - prev_power_state_->active_ms;
							const long long pct = std::clamp(
								static_cast<long long>(std::llround(100.0 * static_cast<double>(da) / static_cast<double>(dt))),
								0LL, 100LL
							);
							prev_power_state_ = *cur;
							last_util_pct_ = pct;
							has_util_delta_ = true;
							return pct;
						}
						if (cur->total_ms < prev_power_state_->total_ms
							or cur->active_ms < prev_power_state_->active_ms
							or (cur->total_ms > prev_power_state_->total_ms
								and (cur->active_ms - prev_power_state_->active_ms) > (cur->total_ms - prev_power_state_->total_ms))) {
							prev_power_state_ = *cur;
							has_util_delta_ = false;
						} else {
							if (not current_state_path_.empty()) {
								if (auto cur_st = detail::read_text_file(current_state_path_, 128)) {
									if (not is_active_power_state(*cur_st)) {
										last_util_pct_ = 0;
										return 0LL;
									}
									return has_util_delta_ ? last_util_pct_ : 100LL;
								}
							}
							return has_util_delta_ ? last_util_pct_ : 0LL;
						}
					} else {
						prev_power_state_ = *cur;
					}
				}
			}
		}
		if (not current_state_path_.empty()) {
			if (auto cur_st = detail::read_text_file(current_state_path_, 128)) {
				return is_active_power_state(*cur_st) ? 100LL : 0LL;
			}
		}
		return 0LL;
	}

	unsigned int read_clock_mhz() const {
		if (not has_freq_) return 0;
		auto v = detail::read_int_file<uint64_t>(cur_freq_path_);
		return v ? detail::normalize_freq_mhz(*v) : 0U;
	}

	unsigned int read_min_clock_mhz() const {
		if (min_freq_path_.empty()) return 0;
		auto v = detail::read_int_file<uint64_t>(min_freq_path_);
		return v ? detail::normalize_freq_mhz(*v) : 0U;
	}

	unsigned int read_max_clock_mhz() const {
		if (max_freq_path_.empty()) return 0;
		auto v = detail::read_int_file<uint64_t>(max_freq_path_);
		return v ? detail::normalize_freq_mhz(*v) : 0U;
	}

	long long read_mem_used_bytes() const {
		if (not has_mem_) return 0;
		switch (mem_source_) {
			case MemSource::PageCount: {
				auto pages = detail::read_int_file<uint64_t>(mem_path_);
				if (not pages) return 0LL;
				constexpr uint64_t kPageBytes = 4096ULL;
				const uint64_t max_ll = static_cast<uint64_t>(std::numeric_limits<long long>::max());
				if (*pages > max_ll / kPageBytes) return 0LL;
				return static_cast<long long>(*pages * kPageBytes);
			}
			case MemSource::Bytes: {
				auto v = detail::read_int_file<long long>(mem_path_);
				return (v and *v >= 0) ? *v : 0LL;
			}
			case MemSource::ProcMeminfo: {
				auto raw = detail::read_text_file(mem_path_, 262144);
				if (not raw) return 0LL;
				return parse_meminfo_gpu_bytes(*raw).value_or(0LL);
			}
			case MemSource::None:
				break;
		}
		return 0LL;
	}

	long long read_mem_clock_mhz() const {
		if (not has_mem_freq_) return 0;
		auto v = detail::read_int_file<uint64_t>(mem_freq_path_);
		return v ? static_cast<long long>(detail::normalize_freq_mhz(*v)) : 0LL;
	}

	std::optional<long long> read_temp_c() const {
		if (not has_temp_) return std::nullopt;
		auto v = detail::read_int_file<int64_t>(temp_path_);
		if (not v or not is_valid_temp_mc(*v)) return std::nullopt;
		return static_cast<long long>(*v / 1000);
	}

private:
	enum class MemSource : uint8_t {
		None = 0,
		PageCount,
		Bytes,
		ProcMeminfo,
	};

	static std::string read_driver_name(const std::filesystem::path& dev_dir) {
		std::error_code ec;
		const auto drv_link = dev_dir / "driver";
		if (std::filesystem::exists(drv_link, ec)) {
			auto resolved = std::filesystem::canonical(drv_link, ec);
			if (not ec) return detail::to_lower_ascii(resolved.filename().string());
		}
		if (auto uevent = detail::read_text_file(dev_dir / "uevent", 4096)) {
			size_t pos = 0;
			while (pos < uevent->size()) {
				size_t nl = uevent->find('\n', pos);
				if (nl == std::string::npos) nl = uevent->size();
				std::string_view line(*uevent);
				line = line.substr(pos, nl - pos);
				pos = (nl < uevent->size()) ? (nl + 1) : uevent->size();
				if (line.starts_with("DRIVER=")) {
					return detail::to_lower_ascii(detail::trim_copy(line.substr(7)));
				}
			}
		}
		return {};
	}

	static bool is_rejected_gpu_vendor(const std::filesystem::path& dev_dir) {
		const std::string fname_lc = detail::to_lower_ascii(dev_dir.filename().string());
		if (fname_lc.ends_with(".mali")
			or fname_lc.find("kgsl") != std::string::npos
			or fname_lc.find("adreno") != std::string::npos) {
			return true;
		}
		const std::string drv = read_driver_name(dev_dir);
		if (not drv.empty()) {
			if (drv.starts_with("mali") or drv.starts_with("kgsl")
				or drv == "msm" or drv == "panfrost" or drv == "panthor"
				or drv == "etnaviv" or drv == "lima" or drv == "vc4" or drv == "v3d"
				or drv == "amdgpu" or drv == "nouveau" or drv == "i915" or drv == "xe") {
				return true;
			}
		}
		if (auto compat = detail::read_text_file(dev_dir / "of_node" / "compatible", 1024)) {
			const std::string lc = detail::to_lower_ascii(*compat);
			if (lc.find("qcom,") != std::string::npos
				or lc.find("arm,mali") != std::string::npos
				or lc.find("vivante,") != std::string::npos
				or lc.find("brcm,") != std::string::npos
				or lc.find("nvidia,") != std::string::npos) {
				return true;
			}
		}
		return false;
	}

	static bool is_powervr_device(const std::filesystem::path& dev_dir, bool allow_devfreq_name) {
		if (is_rejected_gpu_vendor(dev_dir)) return false;

		const std::string drv = read_driver_name(dev_dir);
		if (drv.find("pvrsrvkm") != std::string::npos
			or drv.find("powervr") != std::string::npos
			or drv.find("pvr") != std::string::npos) {
			return true;
		}

		if (auto compat = detail::read_text_file(dev_dir / "of_node" / "compatible", 1024)) {
			const std::string lc = detail::to_lower_ascii(*compat);
			if (lc.find("google,lga-gpu") != std::string::npos
				or lc.find("img,gpu") != std::string::npos
				or lc.find("img,powervr") != std::string::npos
				or lc.find("img,rogue") != std::string::npos
				or lc.find("img,dxt") != std::string::npos
				or lc.find("img,bxm") != std::string::npos
				or lc.find("pvrsrvkm") != std::string::npos) {
				return true;
			}
		}

		if (auto uevent = detail::read_text_file(dev_dir / "uevent", 4096)) {
			const std::string lc = detail::to_lower_ascii(*uevent);
			if (lc.find("pvrsrvkm") != std::string::npos
				or lc.find("google,lga-gpu") != std::string::npos
				or lc.find("img,gpu") != std::string::npos
				or lc.find("powervr") != std::string::npos) {
				return true;
			}
		}

		const std::string fname_lc = detail::to_lower_ascii(dev_dir.filename().string());
		if (fname_lc.find("pvrsrvkm") != std::string::npos
			or fname_lc.find("powervr") != std::string::npos
			or fname_lc.ends_with(".pvr")
			or fname_lc.ends_with(".gpu0")) {
			return true;
		}

		if (not allow_devfreq_name) {
			std::error_code ec;
			if (std::filesystem::is_regular_file(dev_dir / "power_state" / "time_in_state_ms", ec)
				or std::filesystem::is_regular_file(dev_dir / "uid_time_in_state", ec)
				or std::filesystem::is_regular_file(dev_dir / "total_page_count", ec)) {
				return true;
			}
		}
		return false;
	}

	static std::filesystem::path find_gpu_devfreq_dir(
		const std::filesystem::path& sysfs_root,
		const std::filesystem::path& plat_dir
	) {
		std::error_code ec;
		const auto by_name = sysfs_root / "class" / "devfreq" / plat_dir.filename();
		if (detail::read_int_file<uint64_t>(by_name / "cur_freq").has_value()) {
			return by_name;
		}
		for (const auto& sub : detail::sorted_dir_entries(plat_dir / "devfreq")) {
			if (detail::read_int_file<uint64_t>(sub / "cur_freq").has_value()) {
				return sub;
			}
		}
		auto plat_canon = std::filesystem::canonical(plat_dir, ec);
		if (not ec) {
			for (const auto& df : detail::sorted_dir_entries(sysfs_root / "class" / "devfreq")) {
				const auto link = df / "device";
				if (not std::filesystem::exists(link, ec)) continue;
				auto target = std::filesystem::canonical(link, ec);
				if (not ec and target == plat_canon and detail::read_int_file<uint64_t>(df / "cur_freq").has_value()) {
					return df;
				}
			}
		}
		if (detail::read_int_file<uint64_t>(plat_dir / "cur_freq").has_value()) {
			return plat_dir;
		}
		return {};
	}

	bool try_bind(
		const std::filesystem::path& sysfs_root,
		const std::filesystem::path& proc_root,
		const std::filesystem::path& plat_dir,
		const std::filesystem::path& df_dir
	) {
		reset();
		plat_dir_ = plat_dir;

		// 1. Frequency (devfreq Hz or direct kHz)
		if (not df_dir.empty() and detail::read_int_file<uint64_t>(df_dir / "cur_freq").has_value()) {
			cur_freq_path_ = df_dir / "cur_freq";
			has_freq_ = true;
			if (detail::read_int_file<uint64_t>(df_dir / "min_freq").has_value()) {
				min_freq_path_ = df_dir / "min_freq";
			}
			if (detail::read_int_file<uint64_t>(df_dir / "max_freq").has_value()) {
				max_freq_path_ = df_dir / "max_freq";
			}
		}

		// 2. Utilization (direct sysfs -> power_state/time_in_state_ms delta -> power_state/current)
		if (not plat_dir.empty() and detail::read_int_file<long long>(plat_dir / "utilization").has_value()) {
			util_path_ = plat_dir / "utilization";
			has_util_ = true;
		} else if (not df_dir.empty() and detail::read_int_file<long long>(df_dir / "utilization").has_value()) {
			util_path_ = df_dir / "utilization";
			has_util_ = true;
		} else if (not plat_dir.empty()) {
			const auto ps_dir = plat_dir / "power_state";
			const auto cur_p = ps_dir / "current";
			if (auto cur_raw = detail::read_text_file(cur_p, 128)) {
				if (not detail::trim_copy(*cur_raw).empty()) {
					current_state_path_ = cur_p;
				}
			}
			const auto st_p = ps_dir / "states";
			if (auto st_raw = detail::read_text_file(st_p, 1024)) {
				states_path_ = st_p;
				cached_states_ = *st_raw;
			}
			const auto tis_p = ps_dir / "time_in_state_ms";
			if (auto tis_raw = detail::read_text_file(tis_p)) {
				if (auto snap = parse_power_state_times(*tis_raw, cached_states_)) {
					time_in_state_path_ = tis_p;
					prev_power_state_ = *snap;
					has_util_ = true;
				}
			}
			if (not has_util_ and not current_state_path_.empty()) {
				has_util_ = true;
			}
		}

		// 3. GPU memory (pvrsrvkm total_page_count * 4096 -> total_gpu_mem -> /proc/meminfo Gpu:)
		auto try_page_count = [&](const std::filesystem::path& p) -> bool {
			if (detail::read_int_file<uint64_t>(p).has_value()) {
				mem_path_ = p;
				mem_source_ = MemSource::PageCount;
				has_mem_ = true;
				return true;
			}
			return false;
		};

		if (not plat_dir.empty()) {
			bool found_pages = try_page_count(plat_dir / "total_page_count")
				or try_page_count(plat_dir / "gpu_mem" / "total_page_count")
				or try_page_count(plat_dir / "mem_stats" / "total_page_count")
				or try_page_count(plat_dir / "pixel_mem_stats" / "total_page_count");
			if (not found_pages) {
				std::error_code ec;
				for (const auto& sub : detail::sorted_dir_entries(plat_dir)) {
					if (std::filesystem::is_symlink(sub, ec)) continue;
					if (not std::filesystem::is_directory(sub, ec)) continue;
					if (try_page_count(sub / "total_page_count")) {
						found_pages = true;
						break;
					}
				}
			}
		}
		if (not has_mem_) {
			try_page_count(sysfs_root / "kernel" / "pixel_stat" / "gpu" / "total_page_count")
				or try_page_count(sysfs_root / "kernel" / "pixel_stat" / "gpu" / "mem" / "total_page_count");
		}
		if (not has_mem_ and not plat_dir.empty()
			and detail::read_int_file<long long>(plat_dir / "total_gpu_mem").has_value()) {
			mem_path_ = plat_dir / "total_gpu_mem";
			mem_source_ = MemSource::Bytes;
			has_mem_ = true;
		}
		if (not has_mem_) {
			const auto meminfo_p = proc_root / "meminfo";
			if (auto mi = detail::read_text_file(meminfo_p, 262144)) {
				if (parse_meminfo_gpu_bytes(*mi).has_value()) {
					mem_path_ = meminfo_p;
					mem_source_ = MemSource::ProcMeminfo;
					has_mem_ = true;
				}
			}
		}

		// Require at least one active GPU driver metric (not just a static DT node + thermal zone)
		if (not (has_freq_ or has_util_ or has_mem_)) {
			reset();
			return false;
		}

		// 4. Memory controller devfreq (gmc_freq / memss_freq / devfreq_mif)
		if (auto mem_df = detail::find_mem_devfreq_path(sysfs_root)) {
			mem_freq_path_ = std::move(*mem_df);
			has_mem_freq_ = true;
		}

		// 5. GPU thermal zone ("GPU" on Tensor G5 lga-thermal.dtsi)
		if (auto tz = find_thermal_zone(sysfs_root, {"gpu", "g3d", "pvr", "powervr"}, 110)) {
			temp_path_ = tz->temp_path;
			temp_max_c_ = tz->crit_c;
			has_temp_ = true;
		}

		// 6. Display name
		std::string model;
		if (not plat_dir.empty()) {
			if (auto m = detail::read_text_file(plat_dir / "gpu_model", 256)) {
				model = detail::trim_copy(*m);
			} else if (auto m2 = detail::read_text_file(plat_dir / "gpuinfo", 256)) {
				model = detail::trim_copy(*m2);
			}
			if (const auto nl = model.find('\n'); nl != std::string::npos) {
				model = detail::trim_copy(std::string_view(model).substr(0, nl));
			}
		}
		if (not model.empty()) {
			name_ = std::move(model);
		} else {
			bool is_dxt = is_tensor_soc(proc_root);
			if (not is_dxt and not plat_dir.empty()) {
				const std::string fn_lc = detail::to_lower_ascii(plat_dir.filename().string());
				if (fn_lc.ends_with(".gpu0")) is_dxt = true;
				if (auto compat = detail::read_text_file(plat_dir / "of_node" / "compatible", 1024)) {
					const std::string lc = detail::to_lower_ascii(*compat);
					if (lc.find("google,lga-gpu") != std::string::npos or lc.find("img,dxt") != std::string::npos) {
						is_dxt = true;
					}
				}
			}
			if (not is_dxt and not df_dir.empty()) {
				const std::string fn_lc = detail::to_lower_ascii(df_dir.filename().string());
				if (fn_lc.ends_with(".gpu0")) is_dxt = true;
			}
			name_ = is_dxt ? "PowerVR DXT GPU" : "PowerVR GPU";
		}

		available_ = true;
		return true;
	}

	std::filesystem::path plat_dir_;
	std::filesystem::path cur_freq_path_;
	std::filesystem::path min_freq_path_;
	std::filesystem::path max_freq_path_;
	std::filesystem::path util_path_;
	std::filesystem::path time_in_state_path_;
	std::filesystem::path states_path_;
	std::filesystem::path current_state_path_;
	std::string cached_states_;
	std::filesystem::path mem_path_;
	std::filesystem::path mem_freq_path_;
	std::filesystem::path temp_path_;
	std::string name_;
	MemSource mem_source_ = MemSource::None;
	std::optional<PowerStateSample> prev_power_state_;
	long long last_util_pct_ = 0;
	bool has_util_delta_ = false;
	bool available_ = false;
	bool has_util_ = false;
	bool has_freq_ = false;
	bool has_mem_ = false;
	bool has_mem_freq_ = false;
	bool has_temp_ = false;
	int64_t temp_max_c_ = 110;
};

// ---------------------------------------------------------------------------
// Google Tensor Edge TPU sysfs reader (Abrolhos / Janeiro / Rio / Buenos)
// ---------------------------------------------------------------------------

class EdgeTpuReader {
public:
	struct UsageSnapshot {
		std::vector<uint64_t> opps_khz;
		std::vector<uint64_t> totals;
	};

	static std::optional<long long> parse_util_percent(std::string_view text) {
		std::optional<long long> best;
		size_t i = 0;
		while (i < text.size()) {
			while (i < text.size() and (text[i] == ' ' or text[i] == '\t' or text[i] == '\r' or text[i] == '\n')) ++i;
			size_t j = i;
			while (j < text.size() and text[j] != ' ' and text[j] != '\t' and text[j] != '\r' and text[j] != '\n') ++j;
			if (j > i) {
				auto v = detail::parse_int_sv<long long>(text.substr(i, j - i));
				if (not v) return std::nullopt;
				if (not best or *v > *best) best = *v;
			}
			i = j;
		}
		return best;
	}

	static std::optional<long long> read_util_file(const std::filesystem::path& path) {
		auto raw = detail::read_text_file(path, 256);
		if (not raw) return std::nullopt;
		return parse_util_percent(*raw);
	}

	static std::optional<UsageSnapshot> parse_tpu_usage(std::string_view text) {
		UsageSnapshot snap;
		size_t pos = 0;
		bool got_header = false;
		while (pos < text.size()) {
			size_t nl = text.find('\n', pos);
			if (nl == std::string_view::npos) nl = text.size();
			std::string line = detail::trim_copy(text.substr(pos, nl - pos));
			pos = (nl < text.size()) ? (nl + 1) : text.size();
			if (line.empty()) continue;

			const size_t colon = line.find(':');
			if (colon == std::string::npos) continue;
			std::string_view key = std::string_view(line).substr(0, colon);
			std::string_view rest = std::string_view(line).substr(colon + 1);

			std::vector<uint64_t> nums;
			size_t i = 0;
			while (i < rest.size()) {
				while (i < rest.size() and (rest[i] == ' ' or rest[i] == '\t')) ++i;
				size_t j = i;
				while (j < rest.size() and rest[j] >= '0' and rest[j] <= '9') ++j;
				if (j > i) {
					if (auto v = detail::parse_int_sv<uint64_t>(rest.substr(i, j - i)))
						nums.push_back(*v);
				}
				i = (j > i) ? j : (i + 1);
			}

			if (detail::to_lower_ascii(detail::trim_copy(key)) == "uid") {
				if (nums.empty()) return std::nullopt;
				snap.opps_khz = std::move(nums);
				snap.totals.assign(snap.opps_khz.size(), 0ULL);
				got_header = true;
			} else if (got_header and nums.size() == snap.totals.size()) {
				for (size_t k = 0; k < nums.size(); ++k) {
					snap.totals[k] += nums[k];
				}
			}
		}
		if (not got_header or snap.opps_khz.empty()) return std::nullopt;
		return snap;
	}

	static long long parse_groups_mem_bytes(std::string_view text) {
		uint64_t total_bytes = 0;
		size_t pos = 0;
		while (pos < text.size()) {
			size_t nl = text.find('\n', pos);
			if (nl == std::string_view::npos) nl = text.size();
			std::string_view line = text.substr(pos, nl - pos);
			pos = (nl < text.size()) ? (nl + 1) : text.size();

			size_t mpos = line.find("mappings ");
			while (mpos != std::string_view::npos) {
				std::string_view tail = line.substr(mpos + 9);
				size_t i = 0;
				while (i < tail.size() and tail[i] == ' ') ++i;
				while (i < tail.size() and tail[i] >= '0' and tail[i] <= '9') ++i;
				while (i < tail.size() and tail[i] == ' ') ++i;
				size_t num_start = i;
				while (i < tail.size() and tail[i] >= '0' and tail[i] <= '9') ++i;
				if (i > num_start and i < tail.size() and (tail[i] == 'B' or tail[i] == 'b')) {
					if (auto b = detail::parse_int_sv<uint64_t>(tail.substr(num_start, i - num_start))) {
						total_bytes += *b;
					}
				}
				mpos = line.find("mappings ", mpos + 9);
			}
		}
		return static_cast<long long>(total_bytes);
	}

	bool init(const std::filesystem::path& sysfs_root = "/sys") {
		reset();
		std::vector<std::filesystem::path> candidates;
		std::unordered_set<std::string> seen;
		std::error_code ec;

		const auto class_root = sysfs_root / "class" / "edgetpu";
		for (const auto& entry : detail::sorted_dir_entries(class_root)) {
			const auto dev_link = entry / "device";
			if (not std::filesystem::exists(dev_link, ec)) continue;
			auto resolved = std::filesystem::canonical(dev_link, ec);
			if (ec) resolved = dev_link;
			if (seen.insert(resolved.string()).second) {
				candidates.push_back(resolved);
			}
		}

		const auto plat_root = sysfs_root / "devices" / "platform";
		for (const auto& entry : detail::sorted_dir_entries(plat_root)) {
			const auto fname = entry.filename().string();
			if (not (fname.ends_with(".abrolhos") or fname.ends_with(".janeiro") or fname.ends_with(".rio") or fname.ends_with(".buenos")))
				continue;
			if (not std::filesystem::is_directory(entry, ec)) continue;
			auto resolved = std::filesystem::canonical(entry, ec);
			if (ec) resolved = entry;
			if (seen.insert(resolved.string()).second) {
				candidates.push_back(resolved);
			}
		}

		for (const auto& cand : candidates) {
			const bool has_tpu_util = read_util_file(cand / "tpu_utilization").has_value();
			const bool has_dev_util = read_util_file(cand / "device_utilization").has_value();
			if (not (has_tpu_util or has_dev_util)) continue;

			dir_ = cand;
			util_path_ = has_tpu_util ? (cand / "tpu_utilization") : (cand / "device_utilization");
			has_util_ = true;

			if (auto usage_raw = detail::read_text_file(cand / "tpu_usage")) {
				if (auto snap = parse_tpu_usage(*usage_raw)) {
					has_usage_ = true;
					uint64_t best_val = 0;
					size_t best_idx = 0;
					for (size_t k = 0; k < snap->totals.size(); ++k) {
						if (snap->totals[k] > best_val) {
							best_val = snap->totals[k];
							best_idx = k;
						}
					}
					if (best_val > 0) {
						last_active_mhz_ = detail::normalize_freq_mhz(snap->opps_khz[best_idx]);
					}
					prev_usage_ = std::move(snap);
				}
			}

			has_groups_ = detail::read_text_file(cand / "groups").has_value();

			if (auto tz = find_thermal_zone(sysfs_root, {"tpu"}, 110)) {
				temp_path_ = tz->temp_path;
				temp_max_c_ = tz->crit_c;
				has_temp_ = true;
			}

			name_ = "Tensor Edge TPU";
			available_ = true;
			return true;
		}
		return false;
	}

	void reset() {
		dir_.clear();
		util_path_.clear();
		temp_path_.clear();
		name_.clear();
		prev_usage_.reset();
		last_active_mhz_ = 0;
		available_ = false;
		has_util_ = false;
		has_usage_ = false;
		has_groups_ = false;
		has_temp_ = false;
		temp_max_c_ = 110;
	}

	bool available() const { return available_; }
	const std::string& name() const { return name_; }
	bool has_util() const { return has_util_; }
	bool has_clock() const { return has_usage_; }
	bool has_mem() const { return has_groups_; }
	bool has_temp() const { return has_temp_; }
	int64_t temp_max_c() const { return temp_max_c_; }

	long long read_util_percent() const {
		if (not has_util_) return 0;
		auto v = read_util_file(util_path_);
		return v ? std::clamp(*v, 0LL, 100LL) : 0LL;
	}

	unsigned int read_clock_mhz(long long current_util = 0) {
		if (not has_usage_) return 0;
		auto usage_raw = detail::read_text_file(dir_ / "tpu_usage");
		if (not usage_raw) return last_active_mhz_;
		auto cur = parse_tpu_usage(*usage_raw);
		if (not cur) return last_active_mhz_;

		if (prev_usage_ and prev_usage_->opps_khz == cur->opps_khz and prev_usage_->totals.size() == cur->totals.size()) {
			uint64_t best_delta = 0;
			size_t best_idx = 0;
			for (size_t k = 0; k < cur->totals.size(); ++k) {
				const uint64_t delta = (cur->totals[k] >= prev_usage_->totals[k]) ? (cur->totals[k] - prev_usage_->totals[k]) : 0ULL;
				if (delta > best_delta) {
					best_delta = delta;
					best_idx = k;
				}
			}
			prev_usage_ = std::move(cur);
			if (best_delta > 0) {
				last_active_mhz_ = detail::normalize_freq_mhz(prev_usage_->opps_khz[best_idx]);
				return last_active_mhz_;
			}
			if (auto pm = detail::read_text_file(dir_ / "power" / "runtime_status", 64)) {
				if (detail::to_lower_ascii(detail::trim_copy(*pm)) == "suspended") {
					return 0U;
				}
			}
			return (current_util > 0) ? last_active_mhz_ : 0U;
		}

		prev_usage_ = std::move(cur);
		return last_active_mhz_;
	}

	long long read_mem_used_bytes() const {
		if (not has_groups_) return 0;
		auto raw = detail::read_text_file(dir_ / "groups");
		if (not raw) return 0;
		return parse_groups_mem_bytes(*raw);
	}

	std::optional<long long> read_temp_c() const {
		if (not has_temp_) return std::nullopt;
		auto v = detail::read_int_file<int64_t>(temp_path_);
		if (not v or not is_valid_temp_mc(*v)) return std::nullopt;
		return static_cast<long long>(*v / 1000);
	}

private:
	std::filesystem::path dir_;
	std::filesystem::path util_path_;
	std::filesystem::path temp_path_;
	std::string name_;
	std::optional<UsageSnapshot> prev_usage_;
	unsigned int last_active_mhz_ = 0;
	bool available_ = false;
	bool has_util_ = false;
	bool has_usage_ = false;
	bool has_groups_ = false;
	bool has_temp_ = false;
	int64_t temp_max_c_ = 110;
};

} // namespace Pixel
