#!/usr/bin/env python3
"""
Gowin PCIe IP Core Generator
=============================

Programmatically generates Gowin PCIe IP cores without the GUI, replicating
the exact 4-step pipeline that the Gowin IDE performs:

  1. GowinSynthesis  – synthesize PCIe controller from encrypted Verilog
  2. GowinSynthesis  – synthesize UPAR arbiter from Verilog sources
  3. GowinModGen     – generate SerDes top-level wrapper (serdes.v)
  4. serdes_toml_to_csr – convert TOML config to CSR register writes

Programmatic usage::

    from gowin_pcie_gen import PCIeConfig, GowinPCIeGenerator

    config = PCIeConfig(
        gowin_dir="./Gowin_V1.9.12.01_linux",
        output_dir="./my_pcie_project",
        vendor_id="AABB",
        device_id="1234",
        lane_width="X4",
        gen="gen3",
    )
    gen = GowinPCIeGenerator(config)
    gen.generate()
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import subprocess
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger("gowin_pcie_gen")

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class BARConfig:
    """Configuration for a single PCIe Base Address Register."""
    enabled: bool = True
    size_bytes: int = 1024   # Must be power of 2, minimum 16
    is_64bit: bool = False
    is_prefetchable: bool = False


@dataclass
class PCIeConfig:
    """All parameters needed to generate a Gowin PCIe IP core."""

    # Paths
    gowin_dir: str = ""
    output_dir: str = ""

    # Device
    device: str = "GW5AST-138"
    device_version: str = "C"
    package: str = "FCPBGA676A"
    part_number: str = "GW5AST-LV138FPG676AC1/I0"
    device_id_short: str = "gw5ast138c-003"

    # PCIe identity
    vendor_id: str = "22C2"
    device_id: str = "1100"
    class_code: str = "0580"
    revision: str = "00"

    # PCIe link
    lane_width: str = "X4"       # X1, X2, X4
    gen: str = "gen3"            # gen2, gen3
    ref_clock: str = "100MHz"
    ref_clock_source: str = "Q0 REFCLK0"

    # BARs (default: 3 enabled – 1 KB, 2 KB, 2 KB)
    bars: List[BARConfig] = field(default_factory=lambda: [
        BARConfig(enabled=True,  size_bytes=1024),
        BARConfig(enabled=True,  size_bytes=2048),
        BARConfig(enabled=True,  size_bytes=2048),
        BARConfig(enabled=False, size_bytes=2048),
        BARConfig(enabled=False, size_bytes=2048),
        BARConfig(enabled=False, size_bytes=2048),
    ])

    # MSI
    msi_enable: bool = True

    # Naming
    module_name: str = "SerDes_Top"
    file_name: str = "serdes"
    pcie_module_name: str = "PCIE_Controller_Top"

    # Performance
    max_payload: int = 1024
    tl_clk_freq: int = 100

    # ------------------------------------------------------------------
    # Derived helpers
    # ------------------------------------------------------------------
    @property
    def series(self) -> str:
        """E.g. ``GW5AST-138`` → ``GW5AST``."""
        return self.device.rsplit("-", 1)[0]

    @property
    def device_name_with_version(self) -> str:
        """E.g. ``GW5AST-138C``."""
        return f"{self.device}{self.device_version}"

    @property
    def lane_count(self) -> int:
        return {"X1": 1, "X2": 2, "X4": 4}[self.lane_width]

    @property
    def base_class(self) -> str:
        """First two hex digits of class_code."""
        return self.class_code[:2]

    @property
    def sub_class(self) -> str:
        """Last two hex digits of class_code."""
        return self.class_code[2:4]

    @property
    def is_gen3(self) -> bool:
        return self.gen == "gen3"

    @property
    def toml_to_csr_binary_name(self) -> str:
        """Select the correct binary based on device family."""
        dev = self.device.upper()
        if "138" in dev:
            return "serdes_toml_to_csr_138k.bin"
        elif "60" in dev:
            return "serdes_toml_to_csr_60k.bin"
        elif "15" in dev:
            return "serdes_toml_to_csr_15k.bin"
        # Default to 138k
        return "serdes_toml_to_csr_138k.bin"

    @property
    def is_60k_device(self) -> bool:
        return "60" in self.device.upper()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def bar_size_to_mask(size_bytes: int) -> str:
    """Convert a BAR size in bytes to a 32-bit mask string.

    Examples::

        >>> bar_size_to_mask(1024)
        'FFFFFC00'
        >>> bar_size_to_mask(2048)
        'FFFFF800'
        >>> bar_size_to_mask(0)
        '00000000'
    """
    if size_bytes <= 0:
        return "00000000"
    mask = (~(size_bytes - 1)) & 0xFFFFFFFF
    return f"{mask:08X}"


def _size_bytes_to_label(size_bytes: int) -> str:
    """Convert byte count to the IPC size label, e.g. ``1KiloBytes``."""
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes // (1024 * 1024 * 1024)}GigaBytes"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes // (1024 * 1024)}MegaBytes"
    if size_bytes >= 1024:
        return f"{size_bytes // 1024}KiloBytes"
    return f"{size_bytes}Bytes"


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

class GowinPCIeGenerator:
    """Orchestrates the full Gowin PCIe IP-core generation pipeline."""

    def __init__(self, config: PCIeConfig) -> None:
        self.cfg = config
        self._gowin = Path(config.gowin_dir).resolve()
        self._out = Path(config.output_dir).resolve()
        self._serdes = self._out / "src" / "serdes"

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def generate(self) -> None:
        """Run the full generation pipeline."""
        logger.info("=== Gowin PCIe IP Core Generator ===")
        logger.info("Output directory : %s", self._out)
        logger.info("Gowin IDE        : %s", self._gowin)
        logger.info("Device           : %s (%s)", self.cfg.device_name_with_version, self.cfg.part_number)
        logger.info("PCIe             : %s %s, Vendor=%s Device=%s",
                     self.cfg.gen.upper(), self.cfg.lane_width,
                     self.cfg.vendor_id, self.cfg.device_id)

        self._create_directory_structure()
        self._generate_ipc()
        self._generate_mod()
        self._generate_toml()
        self._generate_pcie_temp_files()
        self._generate_upar_temp_files()
        self._run_gowin_synthesis_pcie()
        self._run_gowin_synthesis_upar()
        self._run_gowin_modgen()
        self._run_toml_to_csr()
        self._post_process()
        self._generate_gprj()

        logger.info("=== Generation complete ===")

    # ------------------------------------------------------------------
    # Directory structure
    # ------------------------------------------------------------------

    def _create_directory_structure(self) -> None:
        logger.info("Creating directory structure …")
        dirs = [
            self._serdes,
            self._serdes / "pcie_controller" / "temp" / "pcie",
            self._serdes / "upar_arbiter" / "temp" / "Upar_Arbiter",
        ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # .ipc file
    # ------------------------------------------------------------------

    def _generate_ipc(self) -> None:
        path = self._serdes / f"{self.cfg.file_name}.ipc"
        logger.info("Generating %s", path)

        c = self.cfg
        # Build [All_access] lane routing
        lane_lines: list[str] = []
        for i in range(c.lane_count):
            lane_lines.append(f"Q0_LANE{i}_RX=Q0_LANE{i}_RX -> Q0_MUX0 -> Q0_REFCLK0")
            lane_lines.append(f"Q0_LANE{i}_TX=Q0_LANE{i}_TX -> Q0_QPLL0 -> Q0_MUX0 -> Q0_REFCLK0")
        all_access = "\n".join(lane_lines)

        # Ensure we always have 6 BARs
        bars = list(c.bars)
        while len(bars) < 6:
            bars.append(BARConfig(enabled=False, size_bytes=2048))

        # Record lanes string
        lane_names = ", ".join(f"Q0 Lane{i}" for i in range(c.lane_count))

        # Section name is URL-encoded
        pcie_section = (
            f"PCI%20Express%20Controller%3A"
            f"pcie_controller%3A{c.pcie_module_name}"
        )

        lines = [
            "[General]",
            "ipc_version=4",
            f"target_device={c.device_id_short}",
            "type=Serdes",
            "version=1.2",
            "",
            "[All_access]",
            all_access,
            "",
            "[Config]",
            "LANG=0",
            "Synthesis_tool=GowinSynthesis",
            f"file={c.file_name}",
            "global_reset_enable=false",
            f"module={c.module_name}",
            "",
            f"[{pcie_section}]",
        ]

        # BAR enables
        for i in range(6):
            lines.append(f"Bar{i}_Enable={'true' if bars[i].enabled else 'false'}")

        lines.append(f"Base_Class_Value={c.base_class}")

        # 64-bit flags
        for i in range(6):
            lines.append(f"Bit64_{i}={'true' if bars[i].is_64bit else 'false'}")

        lines.append(f"Device_ID={c.device_id}")
        lines.append(f"Enable_MSI_Capability={'true' if c.msi_enable else 'false'}")
        lines.append("LANG=0")
        lines.append(f"Lane_Width={c.lane_width}")
        lines.append(f"Max_Payload_Size={c.max_payload}bytes")
        lines.append(f"Maximum_Link_Speed={'false' if c.is_gen3 else 'true'}")
        lines.append(f"Maximum_Link_Speed_8={'true' if c.is_gen3 else 'false'}")

        # Prefetchable flags
        for i in range(6):
            lines.append(f"Prefetchable{i}={'true' if bars[i].is_prefetchable else 'false'}")

        lines.append(f"Reference_Clock_Frequency={c.ref_clock}")
        lines.append(f"Reference_Clock_Source={c.ref_clock_source}")
        lines.append(f"Revision_ID={c.revision}")

        # Sizes
        for i in range(6):
            lines.append(f"Size{i}={_size_bytes_to_label(bars[i].size_bytes)}")

        lines.append(f"Sub_Class_Value={c.sub_class}")
        lines.append("Synthesis_tool=GowinSynthesis")
        lines.append(f"TLP_Clock_Fequency={c.tl_clk_freq}MHz")
        lines.append(f"Vendor_ID={c.vendor_id}")
        lines.append("file=pcie_controller")
        lines.append(f"module={c.pcie_module_name}")
        lines.append(f"recordlanes={lane_names}")
        lines.append(f"target_device={c.device_id_short}")
        lines.append("type=pcie")

        # BAR mask values
        for i in range(6):
            if bars[i].enabled:
                lines.append(f"value{i}={bar_size_to_mask(bars[i].size_bytes)}")
            else:
                lines.append(f"value{i}=00000000")

        lines.append("version=1.0")

        path.write_text("\n".join(lines) + "\n")

    # ------------------------------------------------------------------
    # .mod file
    # ------------------------------------------------------------------

    def _generate_mod(self) -> None:
        path = self._serdes / f"{self.cfg.file_name}.mod"
        logger.info("Generating %s", path)

        c = self.cfg
        serdes_abs = str(self._serdes) + "/"

        # Ref clock source without spaces
        ref_clk_src = c.ref_clock_source.replace(" ", "")

        lines = [
            "-type SERDES",
            f"-path {serdes_abs}",
            "-file_type vlg",
            f"-file_name {c.file_name}",
            f"-mod_name {c.module_name}",
            f"-series {c.series}",
            f"-device {c.device}",
            f"-device_version {c.device_version}",
            f"-package {c.package}",
            f"-part_number {c.part_number}",
            "",
            "",
            "-global_reset disable",
            f"-protocol_module_name0 {c.pcie_module_name}",
            f"-{c.pcie_module_name}protocol_module_type pcie",
            f"-{c.pcie_module_name}ReferenceClockSource {ref_clk_src}",
        ]

        for i in range(4):
            enabled = "true" if i < c.lane_count else "false"
            lines.append(f"-{c.pcie_module_name}Q0Lane{i} {enabled}")

        lines.append(f"-{c.pcie_module_name}EnableMSI {'true' if c.msi_enable else 'false'}")
        lines.append(f"-{c.pcie_module_name}LaneWidth {c.lane_width}")
        lines.append(f"-{c.pcie_module_name}EnableDRP true")

        path.write_text("\n".join(lines) + "\n")

    # ------------------------------------------------------------------
    # TOML config
    # ------------------------------------------------------------------

    def _generate_toml(self) -> None:
        """Generate the SerDes TOML configuration file from scratch.

        Produces the complete TOML with device, regulator, quad (q0/q1),
        and per-lane (ln0–ln3) sections.  No external template file is
        required.
        """
        path = self._serdes / f"{self.cfg.file_name}_tmp.toml"
        logger.info("Generating %s", path)

        c = self.cfg

        def _lane_block(quad: str, lane: int) -> str:
            ln = f"{quad}.ln{lane}"
            return (
                f"\n\n[{ln}]\n"
                f"cpll_reset_by_fabric = false\n"
                f"chbond_align_pattern1 = 124\n"
                f"chbond_align_pattern1_is_kcode = false\n"
                f"chbond_align_pattern2 = 124\n"
                f"chbond_align_pattern2_is_kcode = false\n"
                f"chbond_align_pattern3 = 124\n"
                f"chbond_align_pattern3_is_kcode = false\n"
                f'decode_mode = "OFF"\n'
                f'encode_mode = "OFF"\n'
                f"preamEn = false\n"
                f"rxBistInv = false\n"
                f'rxPattern = "PRBS31"\n'
                f"txBistInv = false\n"
                f'txPattern = "PRBS31"\n'
                f"cdr_gc_counter = 250\n"
                f'cdr_calib_clk_src = "AUTO"\n'
                f"chbond_enable = false\n"
                f"chbond_align_length = 1\n"
                f"chbond_align_pattern0 = 124\n"
                f'chbond_mst_sel = "{ln}"\n'
                f"chbond_max_skew = 8\n"
                f"ctc_enable = false\n"
                f"ctc_skipb_pattern = 28\n"
                f"ctc_skipb_pattern_is_kcode = false\n"
                f'ctc_clk_src = "fabric_c2i_clk"\n'
                f'ctc_mst_sel = "{ln}"\n'
                f"ctc_skipa_pattern = 28\n"
                f'ctc_rd_start_depth = "8"\n'
                f"enable = false\n"
                f'loopBack = "OFF"\n'
                f"pcs_rx_reset_by_fabric = true\n"
                f"pcs_tx_reset_by_fabric = true\n"
                f"pcs_tx_clk_src = 0\n"
                f"width_mode = 10\n"
                f"dr_rx_att = 7\n"
                f"dr_rx_att_boost = 0\n"
                f"rx_bit_invert = false\n"
                f'chbond_clk_src = "lane"\n'
                f"chbond_cfg_rd_start_depth = 8\n"
                f"dr_rx_boost = 9\n"
                f"rx_byte_invert = false\n"
                f'rx_coupling = "AC"\n'
                f"rx_data_manipulation_enable = false\n"
                f"eq_manual = false\n"
                f'rx_gear_rate = "1:1"\n'
                f"rx_if_cfg_rd_start_depth = 8\n"
                f"locked_from_fabric = false\n"
                f'rx_ovs_mode = "OFF"\n'
                f'rx_ovs_pll_src = "N/A"\n'
                f'rx_ovs_ratio = "N/A"\n'
                f"rx_pol_invert = false\n"
                f'rx_data_rate = "1.25G"\n'
                f"sr_sd_thsel = 3\n"
                f"rx_slip_distance = 8\n"
                f"idle_high_filter = 0\n"
                f"idle_low_filter = 0\n"
                f"chbond_trigger_by_fabric = true\n"
                f"ctc_skipb_pattern_enable = false\n"
                f"tx_bit_invert = false\n"
                f"tx_byte_invert = false\n"
                f"tx_data_manipulation_enable = false\n"
                f"txlev = 15\n"
                f"ffe_c1 = 0\n"
                f"ffe_cm = 0\n"
                f"ffe_manual = false\n"
                f'tx_gear_rate = "1:1"\n'
                f'tx_if_cfg_mst_sel = "{ln}"\n'
                f"tx_if_cfg_rd_start_depth = 8\n"
                f'tx_ovs_mode = "OFF"\n'
                f'tx_ovs_ratio = "N/A"\n'
                f"tx_pol_invert = false\n"
                f'tx_data_rate = "1.25G"\n'
                f"tx_slip_distance = 8\n"
                f"vddt = 900.0\n"
                f"word_align_enable = false\n"
                f'comma = "K28.5"\n'
                f'comma_mask = "1111111111"\n'
                f"ffe_c0 = 40\n"
                f"cpll_ref_sel = 0\n"
            )

        def _quad_block(quad: str) -> str:
            return (
                f"\n\n[{quad}]\n"
                f"cmu0_reset_by_fabric = false\n"
                f"cmu1_reset_by_fabric = false\n"
                f'quad_clk_to_mac_sel = "CM0"\n'
                f'mac_quad_clk_sel = "Q0"\n'
                f"enable = false\n"
                f"pd_toggle_by_fabric = false\n"
                f"lane_reset_by_fabric = true\n"
                f"por_toggle_by_fabric = false\n"
                f'ref_pad0_freq = "0M"\n'
                f'ref_pad1_freq = "0M"\n'
                f"rx_eq_bias = 7\n"
                f'rx_quad_clk_internal_sel = "LN0_PMA_RX_CLK"\n'
                f'rx_quad_clk_sel = "Internal"\n'
                f'tx_quad_clk_internal_sel = "CM0"\n'
                f'tx_quad_clk_sel = "Internal"\n'
                f"ref_prop_dir = 1\n"
                f"refomux0_sel = 0\n"
                f"refimux0_sel = 0\n"
                f"refimux1_sel = 0\n"
                f"qpll0_ref_sel = 0\n"
                f"qpll1_ref_sel = 0\n"
                f'refmux_scheme = "USER_DEFINED"\n'
            )

        parts: list[str] = []
        parts.append(f'device = "{c.device}"\n')
        parts.append("\n\n[regulator]\nregulator_enable = false\n")

        # Quad headers first (q0, q1), then lanes (q0.ln0–ln3, q1.ln0–ln3)
        # to match the Gowin IDE's expected ordering.
        for q in ("q0", "q1"):
            parts.append(_quad_block(q))

        for q in ("q0", "q1"):
            for ln in range(4):
                parts.append(_lane_block(q, ln))

        path.write_text("".join(parts))

    # ------------------------------------------------------------------
    # PCIe controller temp files
    # ------------------------------------------------------------------

    def _generate_pcie_temp_files(self) -> None:
        logger.info("Generating PCIe controller temp files …")
        c = self.cfg
        temp = self._serdes / "pcie_controller" / "temp" / "pcie"

        # define.vh
        define_vh = temp / "define.vh"
        lines = [
            f"`define module_name {c.pcie_module_name}",
            f"`define tl_clk_freq {c.tl_clk_freq}",
        ]
        if c.msi_enable:
            lines.append("`define msi_int")
        define_vh.write_text("\n".join(lines) + "\n")

        # pcie_configure.ini
        ini = temp / "pcie_configure.ini"
        ini_lines = ["[Q0]"]
        for i in range(4):
            ini_lines.append(f"Q0_LANE{i}_RESET_BY_FABRIC=false")
        ini_lines.append("Q0_CMU0_RESET_BY_FABRIC=false")
        ini_lines.append("Q0_CMU1_RESET_BY_FABRIC=false")
        ini_lines.append("[Q1]")
        for i in range(4):
            ini_lines.append(f"Q1_LANE{i}_RESET_BY_FABRIC=false")
        ini_lines.append("Q1_CMU0_RESET_BY_FABRIC=false")
        ini_lines.append("Q1_CMU1_RESET_BY_FABRIC=false")
        ini.write_text("\n".join(ini_lines) + "\n")

        # project.ini
        proj_ini = temp / "project.ini"
        proj_ini.write_text("[RESOURCE]\nRESOURCE_CHECK=false\n")

        # pcie_configure.csr – copy from reference and patch
        self._generate_pcie_csr(temp / "pcie_configure.csr")

        # pcie.prj
        self._generate_pcie_prj(temp / "pcie.prj")

    def _generate_pcie_csr(self, dest: Path) -> None:
        """Copy the reference CSR and patch vendor/device/class/BAR values."""
        c = self.cfg

        # Select the right reference CSR
        prefix = "60k_" if c.is_60k_device else ""
        csr_name = f"{prefix}pcie_{c.gen}_{c.lane_width.lower()}.csr"
        csr_src = self._gowin / "IDE" / "ipcore" / "SERDES_IP" / "IPlib" / "PCIE" / "csrDoc" / csr_name

        if not csr_src.exists():
            raise FileNotFoundError(f"Reference CSR not found: {csr_src}")

        content = csr_src.read_text()

        # Append PCIe identity and BAR mask writes
        bars = list(c.bars)
        while len(bars) < 6:
            bars.append(BARConfig(enabled=False, size_bytes=0))

        # Vendor/Device ID: {device_id}{vendor_id} as 32-bit hex
        vid_did = f"{c.device_id}{c.vendor_id}"
        # Class code: {class_code}0000 padded – but looking at the example:
        # class_code=0580 → 0x05800000  (base_class=05, sub_class=80)
        class_val = f"{c.class_code}0000"

        extra_lines = [
            f"upar_write_driver(0xb000c8,0x{vid_did})",
            f"upar_write_driver(0xb000cc,0x{class_val})",
        ]

        bar_addrs = [0xb00048, 0xb0004c, 0xb00050, 0xb00054, 0xb00058, 0xb0005c]
        for i, addr in enumerate(bar_addrs):
            if bars[i].enabled:
                mask = bar_size_to_mask(bars[i].size_bytes)
            else:
                mask = "00000000"
            extra_lines.append(f"upar_write_driver(0x{addr:06x},0x{mask})")

        # Also add the MSI capability write if enabled
        if c.msi_enable:
            extra_lines.append("upar_write_driver(0xb001d8,0x00000003)")

        content = content.rstrip("\n") + "\n" + "\n".join(extra_lines) + "\n"
        dest.write_text(content)

    def _generate_pcie_prj(self, dest: Path) -> None:
        """Generate the pcie.prj XML synthesis project file."""
        c = self.cfg
        gowin = str(self._gowin)
        serdes_abs = str(self._serdes)

        pcie_data = f"{gowin}/IDE/ipcore/SERDES_IP/IPlib/PCIE/data"
        temp_dir = f"{serdes_abs}/pcie_controller/temp/pcie"

        xml = textwrap.dedent(f"""\
            <?xml version="1.0" encoding="UTF-8"?>
            <!DOCTYPE gowin-synthesis-project>
            <Project>
                <Version>beta</Version>
                <Device id="{c.device_name_with_version}" package="{c.package}" speed="1" partNumber="{c.part_number}"/>
                <FileList>
                    <File path="{pcie_data}/pcie_controller_encrypt.v" type="verilog"/>
                    <File path="{pcie_data}/pcie_controller_top.v" type="verilog"/>
                </FileList>
                <OptionList>
                    <Option type="disable_insert_pad" value="1"/>
                    <Option type="include_path" value="{pcie_data}"/>
                    <Option type="include_path" value="{temp_dir}"/>
                    <Option type="output_file" value="pcie_controller.vg"/>
                    <Option type="output_template" value="pcie_controller_tmp.v"/>
                    <Option type="top_module" value="{c.pcie_module_name}"/>
                    <Option type="vcc" value="0.9"/>
                    <Option type="vccx" value="1.8"/>
                    <Option type="verilog_language" value="sysv-2017"/>
                </OptionList>
            </Project>
        """)
        dest.write_text(xml)

    # ------------------------------------------------------------------
    # UPAR arbiter temp files
    # ------------------------------------------------------------------

    def _generate_upar_temp_files(self) -> None:
        logger.info("Generating UPAR arbiter temp files …")
        c = self.cfg
        temp = self._serdes / "upar_arbiter" / "temp" / "Upar_Arbiter"

        # define.vh
        (temp / "define.vh").write_text(f"`define MODULE_NAME {c.module_name}\n")

        # parameter.vh
        (temp / "parameter.vh").write_text("parameter DRP_NUM = 8;\n")

        # Upar_Arbiter.prj
        self._generate_upar_prj(temp / "Upar_Arbiter.prj")

    def _generate_upar_prj(self, dest: Path) -> None:
        """Generate the Upar_Arbiter.prj XML synthesis project file."""
        c = self.cfg
        gowin = str(self._gowin)
        serdes_abs = str(self._serdes)

        upar_data = f"{gowin}/IDE/ipcore/SERDES_IP/data/Upar_Arbiter"
        temp_dir = f"{serdes_abs}/upar_arbiter/temp/Upar_Arbiter"

        # The top_module uses a special escaped name
        top_module = f"\\~upar_arbiter_wrap.{c.module_name}"

        xml = textwrap.dedent(f"""\
            <?xml version="1.0" encoding="UTF-8"?>
            <!DOCTYPE gowin-synthesis-project>
            <Project>
                <Version>beta</Version>
                <Device id="{c.device_name_with_version}" package="{c.package}" speed="1" partNumber="{c.part_number}"/>
                <FileList>
                    <File path="{upar_data}/upar_arbiter.v" type="verilog"/>
                    <File path="{upar_data}/upar_arbiter_wrap.v" type="verilog"/>
                </FileList>
                <OptionList>
                    <Option type="disable_insert_pad" value="1"/>
                    <Option type="include_path" value="{upar_data}"/>
                    <Option type="include_path" value="{temp_dir}"/>
                    <Option type="output_file" value="upar_arbiter.vg"/>
                    <Option type="output_template" value="upar_arbiter_tmp.v"/>
                    <Option type="top_module" value="{top_module}"/>
                    <Option type="vcc" value="0.9"/>
                    <Option type="vccx" value="1.8"/>
                    <Option type="verilog_language" value="sysv-2017"/>
                </OptionList>
            </Project>
        """)
        dest.write_text(xml)

    # ------------------------------------------------------------------
    # Tool execution helpers
    # ------------------------------------------------------------------

    def _run_tool(self, cmd: list[str], description: str, cwd: Optional[Path] = None) -> None:
        """Run an external tool with logging and error handling.

        Sets ``LD_LIBRARY_PATH`` so that Gowin binaries use the Qt (and
        other) shared libraries bundled with the IDE instead of any
        system-installed versions that may be incompatible.
        """
        logger.info("Running: %s", description)
        logger.debug("Command: %s", " ".join(cmd))

        # Build a subprocess environment that prioritises the Gowin IDE
        # libraries.  This avoids "Cannot mix incompatible Qt library"
        # errors caused by the system Qt being picked up instead.
        ide_lib = str(self._gowin / "IDE" / "lib")
        ide_bin = str(self._gowin / "IDE" / "bin")
        env = os.environ.copy()
        existing_ld = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = (
            f"{ide_lib}:{existing_ld}" if existing_ld else ide_lib
        )
        # Also ensure IDE/bin is on PATH so wrapper tools can find siblings.
        existing_path = env.get("PATH", "")
        if ide_bin not in existing_path:
            env["PATH"] = f"{ide_bin}:{existing_path}" if existing_path else ide_bin
        # Point Qt to the IDE's own plugin directory so the platform
        # plugins (xcb, offscreen, …) match the bundled Qt version.
        ide_plugins = str(self._gowin / "IDE" / "plugins" / "qt")
        env["QT_PLUGIN_PATH"] = ide_plugins
        # Use the offscreen platform so no display server is required.
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        # The Gowin IDE bundles an older libfreetype.so.6 that lacks
        # FT_Done_MM_Var, which the system libfontconfig.so.1 requires.
        # Preload the system libfreetype to avoid the symbol conflict.
        sys_freetype = Path("/lib/x86_64-linux-gnu/libfreetype.so.6")
        if sys_freetype.exists():
            existing_preload = env.get("LD_PRELOAD", "")
            env["LD_PRELOAD"] = (
                f"{sys_freetype}:{existing_preload}" if existing_preload
                else str(sys_freetype)
            )

        try:
            result = subprocess.run(
                cmd,
                cwd=str(cwd) if cwd else None,
                capture_output=True,
                text=True,
                timeout=600,
                env=env,
            )
        except FileNotFoundError:
            raise FileNotFoundError(
                f"Tool not found: {cmd[0]}. "
                f"Ensure the Gowin IDE is installed at: {self._gowin}"
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{description} timed out after 600 seconds")

        if result.stdout:
            for line in result.stdout.strip().splitlines():
                logger.debug("  [stdout] %s", line)
        if result.stderr:
            for line in result.stderr.strip().splitlines():
                logger.debug("  [stderr] %s", line)

        if result.returncode != 0:
            logger.error("%s failed (exit code %d)", description, result.returncode)
            if result.stderr:
                logger.error("stderr:\n%s", result.stderr)
            raise RuntimeError(
                f"{description} failed with exit code {result.returncode}.\n"
                f"stderr: {result.stderr[:2000]}"
            )

    # ------------------------------------------------------------------
    # Step 1: Synthesize PCIe controller
    # ------------------------------------------------------------------

    def _run_gowin_synthesis_pcie(self) -> None:
        synth = self._gowin / "IDE" / "bin" / "GowinSynthesis"
        prj = self._serdes / "pcie_controller" / "temp" / "pcie" / "pcie.prj"
        self._run_tool(
            [str(synth), "-prj", str(prj)],
            "GowinSynthesis (PCIe controller)",
            cwd=self._serdes / "pcie_controller" / "temp" / "pcie",
        )

    # ------------------------------------------------------------------
    # Step 2: Synthesize UPAR arbiter
    # ------------------------------------------------------------------

    def _run_gowin_synthesis_upar(self) -> None:
        synth = self._gowin / "IDE" / "bin" / "GowinSynthesis"
        prj = self._serdes / "upar_arbiter" / "temp" / "Upar_Arbiter" / "Upar_Arbiter.prj"
        self._run_tool(
            [str(synth), "-prj", str(prj)],
            "GowinSynthesis (UPAR arbiter)",
            cwd=self._serdes / "upar_arbiter" / "temp" / "Upar_Arbiter",
        )

    # ------------------------------------------------------------------
    # Step 3: Generate SerDes wrapper
    # ------------------------------------------------------------------

    def _run_gowin_modgen(self) -> None:
        modgen = self._gowin / "IDE" / "bin" / "GowinModGen"
        mod_file = self._serdes / f"{self.cfg.file_name}.mod"
        self._run_tool(
            [str(modgen), "-do", str(mod_file)],
            "GowinModGen (SerDes wrapper)",
        )

    # ------------------------------------------------------------------
    # Step 4: TOML → CSR
    # ------------------------------------------------------------------

    def _run_toml_to_csr(self) -> None:
        binary = (
            self._gowin / "IDE" / "bin" / "serdes_toml_to_csr.dist"
            / self.cfg.toml_to_csr_binary_name
        )
        toml_file = self._serdes / f"{self.cfg.file_name}_tmp.toml"
        csr_out = self._serdes / f"{self.cfg.file_name}.csr"
        self._run_tool(
            [str(binary), str(toml_file), "-o", str(csr_out)],
            "serdes_toml_to_csr (TOML → CSR)",
        )

        # The final serdes.csr must be the *combination* of:
        #   1. The base SerDes CSR produced by serdes_toml_to_csr (above)
        #   2. The PCIe-specific CSR from pcie_configure.csr (BAR masks,
        #      vendor/device ID, link training registers, etc.)
        pcie_csr = (
            self._serdes / "pcie_controller" / "temp" / "pcie"
            / "pcie_configure.csr"
        )
        if pcie_csr.exists():
            logger.info("Appending PCIe CSR from %s", pcie_csr)
            with open(csr_out, "a") as out_f:
                out_f.write(pcie_csr.read_text())
        else:
            logger.warning(
                "PCIe CSR file not found at %s – serdes.csr will only "
                "contain the base SerDes register writes", pcie_csr
            )

    # ------------------------------------------------------------------
    # Post-processing
    # ------------------------------------------------------------------

    def _post_process(self) -> None:
        logger.info("Post-processing output files …")

        pcie_temp = self._serdes / "pcie_controller" / "temp" / "pcie"
        pcie_out = self._serdes / "pcie_controller"
        upar_temp = self._serdes / "upar_arbiter" / "temp" / "Upar_Arbiter"
        upar_out = self._serdes / "upar_arbiter"

        # Copy synthesized netlists
        self._copy_if_exists(pcie_temp / "pcie_controller.vg", pcie_out / "pcie_controller.v")
        self._copy_if_exists(upar_temp / "upar_arbiter.vg", upar_out / "upar_arbiter.v")

        # Copy template files
        self._copy_if_exists(pcie_temp / "pcie_controller_tmp.v", pcie_out / "pcie_controller_tmp.v")
        self._copy_if_exists(upar_temp / "upar_arbiter_tmp.v", upar_out / "upar_arbiter_tmp.v")

    @staticmethod
    def _copy_if_exists(src: Path, dst: Path) -> None:
        if src.exists():
            shutil.copy2(src, dst)
            logger.debug("Copied %s → %s", src, dst)
        else:
            logger.warning("Expected output not found: %s", src)

    # ------------------------------------------------------------------
    # .gprj project file
    # ------------------------------------------------------------------

    def _generate_gprj(self) -> None:
        gprj_path = self._out / f"{self.cfg.file_name}_project.gprj"
        logger.info("Generating %s", gprj_path)

        c = self.cfg
        xml = textwrap.dedent(f"""\
            <?xml version="1" encoding="UTF-8"?>
            <!DOCTYPE gowin-fpga-project>
            <Project>
                <Template>FPGA</Template>
                <Version>5</Version>
                <Device name="{c.device_name_with_version}" pn="{c.part_number}">{c.device_id_short}</Device>
                <FileList>
                    <File path="src/serdes/pcie_controller/pcie_controller.v" type="file.verilog" enable="1"/>
                    <File path="src/serdes/{c.file_name}.v" type="file.verilog" enable="1"/>
                    <File path="src/serdes/upar_arbiter/upar_arbiter.v" type="file.verilog" enable="1"/>
                </FileList>
            </Project>
        """)
        gprj_path.write_text(xml)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_bars(bar_str: str) -> List[BARConfig]:
    """Parse a BAR specification string like ``1024,2048,2048``."""
    bars: list[BARConfig] = []
    for part in bar_str.split(","):
        part = part.strip()
        if not part or part == "0":
            bars.append(BARConfig(enabled=False, size_bytes=0))
        else:
            bars.append(BARConfig(enabled=True, size_bytes=int(part)))
    while len(bars) < 6:
        bars.append(BARConfig(enabled=False, size_bytes=0))
    return bars[:6]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate Gowin PCIe IP cores without the GUI.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Examples:
              %(prog)s --gowin-dir ./Gowin_V1.9.12.01_linux --output-dir ./output
              %(prog)s --gowin-dir ./Gowin_V1.9.12.01_linux --output-dir ./output \\
                       --vendor-id AABB --device-id 1234 --lanes X4 --gen gen3
              %(prog)s --gowin-dir ./Gowin_V1.9.12.01_linux --output-dir ./output \\
                       --bars 1024,2048,4096
        """),
    )

    parser.add_argument("--gowin-dir", required=True,
                        help="Path to Gowin IDE installation")
    parser.add_argument("--output-dir", required=True,
                        help="Output directory for generated project")
    parser.add_argument("--device", default="GW5AST-138",
                        help="Target device (default: GW5AST-138)")
    parser.add_argument("--device-version", default="C",
                        help="Device version (default: C)")
    parser.add_argument("--package", default="FCPBGA676A",
                        help="Package (default: FCPBGA676A)")
    parser.add_argument("--part-number", default="GW5AST-LV138FPG676AC1/I0",
                        help="Full part number")
    parser.add_argument("--device-id-short", default="gw5ast138c-003",
                        help="Short device ID for project files")
    parser.add_argument("--vendor-id", default="22C2",
                        help="PCIe Vendor ID (hex, default: 22C2)")
    parser.add_argument("--device-id", default="1100",
                        help="PCIe Device ID (hex, default: 1100)")
    parser.add_argument("--class-code", default="0580",
                        help="PCIe Class Code (hex, default: 0580)")
    parser.add_argument("--revision", default="00",
                        help="PCIe Revision (hex, default: 00)")
    parser.add_argument("--lanes", default="X4", choices=["X1", "X2", "X4"],
                        help="PCIe lane width (default: X4)")
    parser.add_argument("--gen", default="gen3", choices=["gen2", "gen3"],
                        help="PCIe generation (default: gen3)")
    parser.add_argument("--ref-clock", default="100MHz",
                        help="Reference clock frequency (default: 100MHz)")
    parser.add_argument("--ref-clock-source", default="Q0 REFCLK0",
                        help="Reference clock source (default: Q0 REFCLK0)")
    parser.add_argument("--bars", default="1024,2048,2048",
                        help="Comma-separated BAR sizes in bytes (0=disabled, default: 1024,2048,2048)")
    parser.add_argument("--no-msi", action="store_true",
                        help="Disable MSI capability")
    parser.add_argument("--module-name", default="SerDes_Top",
                        help="Top module name (default: SerDes_Top)")
    parser.add_argument("--file-name", default="serdes",
                        help="Base file name (default: serdes)")
    parser.add_argument("--pcie-module-name", default="PCIE_Controller_Top",
                        help="PCIe controller module name")
    parser.add_argument("--max-payload", type=int, default=1024,
                        help="Max payload size (default: 1024)")
    parser.add_argument("--tl-clk-freq", type=int, default=100,
                        help="TLP clock frequency in MHz (default: 100)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Enable verbose (DEBUG) logging")

    args = parser.parse_args()

    # Configure logging
    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    config = PCIeConfig(
        gowin_dir=args.gowin_dir,
        output_dir=args.output_dir,
        device=args.device,
        device_version=args.device_version,
        package=args.package,
        part_number=args.part_number,
        device_id_short=args.device_id_short,
        vendor_id=args.vendor_id,
        device_id=args.device_id,
        class_code=args.class_code,
        revision=args.revision,
        lane_width=args.lanes,
        gen=args.gen,
        ref_clock=args.ref_clock,
        ref_clock_source=args.ref_clock_source,
        bars=_parse_bars(args.bars),
        msi_enable=not args.no_msi,
        module_name=args.module_name,
        file_name=args.file_name,
        pcie_module_name=args.pcie_module_name,
        max_payload=args.max_payload,
        tl_clk_freq=args.tl_clk_freq,
    )

    gen = GowinPCIeGenerator(config)
    gen.generate()


if __name__ == "__main__":
    main()
