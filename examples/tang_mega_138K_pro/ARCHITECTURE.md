# tang_mega_138K_pro — Architecture

> Gowin GW5AST PCIe Gen3 x4 DMA Loopback Demo in pure Amaranth HDL

## 1. Project Directory Structure

```
tang_mega_138K_pro/
├── pyproject.toml                  # PDM project config + dependencies
├── README.md                       # Project overview and usage
├── ARCHITECTURE.md                 # This file
│
├── gw_pcie_test/                   # Python package root
│   ├── __init__.py                 # Package version + top-level exports
│   │
│   ├── platform/                   # Board/platform definitions
│   │   ├── __init__.py             # Exports GW5ASTDVKPlatform
│   │   └── gw5ast_dvk.py          # GW5AST-138B DVK board platform class
│   │
│   ├── clocking/                   # Clock generation modules
│   │   ├── __init__.py             # Exports ClockGen
│   │   └── clock_gen.py            # PLL + CLKDIV2 clock tree module
│   │
│   ├── top.py                      # Top-level PCIe DMA loopback design
│   └── led_status.py               # LED status indicator module
│
├── build.py                        # Build script: IP gen + Amaranth build
│
└── tests/                          # Simulation tests
    ├── __init__.py
    ├── test_clock_gen.py           # Clock generation unit tests
    ├── test_top.py                 # Top-level elaboration + sim tests
    └── test_led_status.py          # LED status module tests
```

## 2. Module Dependency Graph

```mermaid
graph TD
    subgraph External Libraries
        A[amaranth HDL core]
        B[amaranth-pcie]
        C[amaranth-soc]
        D[amaranth-stream]
        E[amaranth-lib / DMA library]
        F[gowin_pll_gen]
        G[gowin_clkdiv_gen]
    end

    subgraph amaranth-pcie internals
        B1[GW5ASTPCIePHY]
        B2[GowinPCIeGenerator]
        B3[GowinTLPAdapter]
        B4[PCIeEndpoint]
        B5[PCIeDMA / DMALoopback]
        B6[TLPDepacketizer]
        B7[TLPPacketizer]
        B8[PCIeCrossbar]
    end

    subgraph gw_pcie_test
        P[gw5ast_dvk.py<br/>GW5ASTDVKPlatform]
        CK[clock_gen.py<br/>ClockGen]
        T[top.py<br/>PCIeDMALoopbackTop]
        L[led_status.py<br/>LEDStatus]
        BLD[build.py]
    end

    T --> P
    T --> CK
    T --> L
    T --> B1
    T --> B4
    T --> B5

    CK --> A
    CK --> F
    CK --> G

    P --> A

    B1 --> B2
    B1 --> B3
    B4 --> B6
    B4 --> B7
    B4 --> B8
    B5 --> E

    BLD --> T
    BLD --> P
    BLD --> F
    BLD --> G
    BLD --> B2
```

### Import Summary

| Module | Imports From |
|--------|-------------|
| `gw5ast_dvk.py` | `amaranth.build` — `Platform`, `TemplatedPlatform`, `Resource`, `Pins`, `Attrs`, `Clock`, `Period` |
| `clock_gen.py` | `amaranth.hdl` — `Module`, `Signal`, `Instance`, `ClockDomain`, `ClockSignal`, `ResetSignal` |
| `clock_gen.py` | `gowin_pll_gen` — `PLLConfig`, `GowinPLLGenerator` |
| `clock_gen.py` | `gowin_clkdiv_gen` — `CLKDIVConfig`, `GowinCLKDIVGenerator` |
| `top.py` | `amaranth.hdl` — `Module`, `Signal`, `Cat`, `Elaboratable` |
| `top.py` | `amaranth_pcie.phy.gowin` — `GW5ASTPCIePHY` |
| `top.py` | `amaranth_pcie.phy.gowin_pcie_gen` — `PCIeConfig`, `BARConfig` |
| `top.py` | `amaranth_pcie.core.endpoint` — `PCIeEndpoint` |
| `top.py` | `amaranth_pcie.frontend.dma` — `PCIeDMA` |
| `top.py` | `.clocking` — `ClockGen` |
| `top.py` | `.led_status` — `LEDStatus` |
| `led_status.py` | `amaranth.hdl` — `Module`, `Signal`, `Elaboratable` |
| `build.py` | `gw_pcie_test.platform` — `GW5ASTDVKPlatform` |
| `build.py` | `gw_pcie_test.top` — `PCIeDMALoopbackTop` |

## 3. Clock Tree Diagram

```mermaid
graph LR
    OSC[Board Oscillator<br/>50 MHz<br/>Pin P16 / sys_clk_p]

    subgraph PLL - Gowin_PLL Instance
        PLL_IN[CLKIN<br/>50 MHz]
        PLL_INIT_CLK[INIT_CLK<br/>50 MHz]
        PLL_CORE[PLL_MOD + PLL_INIT<br/>IDIV=1 MDIV=8 ODIV0=2<br/>VCO = 400 MHz]
        PLL_OUT0[CLKOUT0<br/>200 MHz]
        PLL_LOCK[LOCK]
    end

    subgraph CLKDIV2 - Gowin_CLKDIV2 Instance
        DIV_IN[HCLKIN<br/>200 MHz]
        DIV_OUT[CLKOUT<br/>100 MHz]
    end

    subgraph Clock Domains
        SYNC[sync domain<br/>100 MHz TLP clock]
        FAST[fast domain<br/>200 MHz - optional]
    end

    OSC --> PLL_IN
    OSC --> PLL_INIT_CLK
    PLL_IN --> PLL_CORE
    PLL_CORE --> PLL_OUT0
    PLL_CORE --> PLL_LOCK

    PLL_OUT0 --> DIV_IN
    DIV_IN --> DIV_OUT

    DIV_OUT --> SYNC
    PLL_OUT0 -.-> FAST
```

### Clock Calculation

| Parameter | Value |
|-----------|-------|
| Input clock | 50 MHz |
| PLL IDIV_SEL | 1 |
| PLL MDIV_SEL | 8 |
| PLL VCO frequency | 50 / 1 * 8 = 400 MHz |
| PLL ODIV0_SEL | 2 |
| PLL CLKOUT0 | 400 / 2 = 200 MHz |
| CLKDIV2 output | 200 / 2 = 100 MHz |
| **TLP clock** | **100 MHz** |

### SDC Constraint

```
create_clock -name div_clk -period 10 -waveform {0 5} [get_pins {u_clkdiv2/CLKOUT}]
```

## 4. Data Flow Diagram

```mermaid
graph TB
    subgraph Host PC
        HOST_MEM[Host Memory]
    end

    subgraph PCIe Link - Gen3 x4
        LINK[8 GT/s x4 lanes<br/>SerDes hard IP]
    end

    subgraph FPGA - GW5AST-138B
        subgraph SerDes_Top Instance
            SERDES[Gowin SerDes<br/>PCIe Controller<br/>UPAR Arbiter]
        end

        subgraph GowinTLPAdapter
            RX_ADAPT[RX: SOP/EOP/valid 256b<br/>to stream with bar_hit]
            TX_ADAPT[TX: stream<br/>to SOP/EOP/valid 256b]
        end

        subgraph GW5ASTPCIePHY
            CREDITS[Credit Decoder]
            PERST[PERST# Debounce]
            CFG[Config Decode<br/>bus/dev/func]
        end

        subgraph PCIeEndpoint
            DEPACK[TLPDepacketizer<br/>raw TLP to req/cmp streams]
            PACK[TLPPacketizer<br/>req/cmp streams to raw TLP]
            XBAR[PCIeCrossbar<br/>route req/cmp to ports]
        end

        subgraph PCIeDMA
            subgraph Reader - Host to FPGA
                RD_SG[ScatterGather<br/>descriptor table]
                RD_SPLIT[Splitter<br/>max_request_size chunks]
                RD_CORE[DMAReader<br/>issues MRd TLPs]
                RD_ADAPT[ReaderAdapter<br/>PCIe req/cmp mapping]
            end

            subgraph Writer - FPGA to Host
                WR_SG[ScatterGather<br/>descriptor table]
                WR_SPLIT[Splitter<br/>max_payload_size chunks]
                WR_CORE[DMAWriter<br/>issues MWr TLPs]
                WR_ADAPT[WriterAdapter<br/>PCIe req mapping]
            end

            subgraph Plugins
                LOOP[DMALoopback<br/>reader out to writer in]
                SYNC_P[DMASynchronizer]
                BUF[DMABuffering<br/>FIFOs for rate matching]
            end
        end

        subgraph Status
            LEDS[4x LEDs<br/>link_up / ltssm / activity]
        end
    end

    HOST_MEM <--> LINK
    LINK <--> SERDES
    SERDES --> RX_ADAPT
    TX_ADAPT --> SERDES
    RX_ADAPT --> DEPACK
    PACK --> TX_ADAPT
    DEPACK -- req_source --> XBAR
    DEPACK -- cmp_source --> XBAR
    XBAR -- cmp_sink --> PACK
    XBAR -- req_sink --> PACK
    XBAR -- master port read --> RD_ADAPT
    XBAR -- master port write --> WR_ADAPT
    RD_ADAPT --> RD_CORE
    RD_SG --> RD_SPLIT --> RD_CORE
    RD_CORE -- data_source --> LOOP
    LOOP -- source --> BUF
    BUF -- next_source --> SYNC_P
    WR_ADAPT --> WR_CORE
    WR_SG --> WR_SPLIT --> WR_CORE
    LOOP -- next_sink --> BUF
    BUF -- sink --> WR_CORE
```

### Data Path Summary

1. **Host → FPGA read**: Host writes descriptors to BAR → ScatterGather → Splitter → DMAReader issues Memory Read TLPs → completions return data → `data_source` stream
2. **Loopback**: `DMALoopback` plugin connects reader `data_source` directly to writer `data_sink` when loopback enable register is set
3. **FPGA → Host write**: DMAWriter receives data from loopback → issues Memory Write TLPs → data written to host memory
4. **User streams**: When loopback is disabled, `dma.source` and `dma.sink` are exposed for user logic

## 5. Platform Class Design

### `GW5ASTDVKPlatform`

```python
class GW5ASTDVKPlatform(TemplatedPlatform):
    """Gowin GW5AST-138B DVK Board Platform."""

    device      = "GW5AST-138"
    package     = "FCPBGA676A"
    speed       = "C1/I0"
    default_clk = "clk50"
    toolchain   = "Gowin"
```

### Resources

| Resource Name | Pin | Direction | Attributes | Notes |
|---------------|-----|-----------|------------|-------|
| `clk50` | P16 | `i` | `PULL_MODE=UP`, `Clock(period=Period(MHz=50))` | 50 MHz board oscillator |
| `rst_n` | K16 | `i` | `PULL_MODE=UP` | Active-low board reset |
| `led`, 0 | J14 | `o` | `DRIVE=8` | Status LED 0 |
| `led`, 1 | R20 | `o` | `DRIVE=8` | Status LED 1 |
| `led`, 2 | L20 | `o` | `DRIVE=8` | Status LED 2 |
| `led`, 3 | M25 | `o` | `DRIVE=8` | Status LED 3 |
| `pcie_rstn` | L23 | `i` | `PULL_MODE=UP` | PCIe PERST# input |

### Clock Domain Strategy

The platform's `create_missing_domain` will **not** create the `sync` domain from the 50 MHz oscillator directly. Instead, the top-level design creates the `sync` domain driven by the CLKDIV2 output at 100 MHz. The platform only provides the raw clock resource.

```python
def create_missing_domain(self, name):
    # Do NOT auto-create sync — the top-level design manages
    # clock domains via PLL + CLKDIV2
    return None
```

### Gowin Toolchain Integration

The platform extends `TemplatedPlatform` with Gowin-specific:
- **file_templates**: `.cst` constraint file, `.sdc` timing constraints, Gowin project `.json`
- **command_templates**: Calls to `GowinSynthesis` and `GowinPnR`
- **required_tools**: `["gowin_sh"]` or direct `GowinSynthesis`/`GowinPnR` paths

The platform's `toolchain_prepare` generates:
1. Verilog output from Amaranth
2. `.cst` pin constraints from resources
3. `.sdc` timing constraints
4. Gowin project configuration JSON

## 6. Top-Level Module Design

### `PCIeDMALoopbackTop`

```python
class PCIeDMALoopbackTop(Elaboratable):
    """Top-level PCIe DMA loopback design for GW5AST DVK."""
```

#### Constructor Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `gowin_path` | `str` | `"/home/key2/Downloads/gowin/IDE/bin"` | Path to Gowin IDE |
| `data_width` | `int` | `256` | PHY data width |
| `with_loopback` | `bool` | `True` | Enable DMA loopback plugin |
| `with_buffering` | `bool` | `True` | Enable DMA buffering plugin |
| `buffering_depth` | `int` | `16384` | Buffering FIFO depth in bytes |

#### Submodule Instantiation

```mermaid
graph TD
    TOP[PCIeDMALoopbackTop]

    TOP --> CG[ClockGen<br/>PLL + CLKDIV2<br/>50 MHz to 100 MHz]
    TOP --> PHY[GW5ASTPCIePHY<br/>data_width=256<br/>gowin_config=PCIeConfig]
    TOP --> EP[PCIeEndpoint<br/>phy=PHY<br/>endianness=big]
    TOP --> DMA[PCIeDMA<br/>endpoint=EP<br/>with_loopback=True<br/>with_buffering=True]
    TOP --> LED[LEDStatus<br/>link_up, ltssm, activity]
```

#### Wiring in `elaborate`

```python
def elaborate(self, platform):
    m = Module()

    # 1. Clock generation
    m.submodules.clk_gen = clk_gen = ClockGen(platform)

    # 2. Create sync domain from CLKDIV2 output
    m.domains += ClockDomain("sync")
    m.d.comb += [
        ClockSignal("sync").eq(clk_gen.clk_100),
        ResetSignal("sync").eq(~clk_gen.locked),
    ]

    # 3. PCIe PHY
    gowin_config = PCIeConfig(
        vendor_id="22C2",
        device_id="1100",
        class_code="0580",
        revision="00",
        lane_width="X4",
        gen="gen3",
        msi_enable=True,
        max_payload=4096,
        tl_clk_freq=100,
        bars=[
            BARConfig(enabled=True, size_bytes=1048576, is_64bit=True),   # BAR0: 1 MB
            BARConfig(enabled=False),                                      # BAR1: upper 32 bits
            BARConfig(enabled=True, size_bytes=1048576, is_64bit=True),   # BAR2: 1 MB
            BARConfig(enabled=False),                                      # BAR3: upper 32 bits
            BARConfig(enabled=True, size_bytes=1048576, is_64bit=True),   # BAR4: 1 MB
            BARConfig(enabled=False),                                      # BAR5: upper 32 bits
        ],
    )
    m.submodules.phy = phy = GW5ASTPCIePHY(
        data_width=256,
        gowin_config=gowin_config,
        gowin_path=self.gowin_path,
    )

    # 4. Connect PERST#
    if platform is not None:
        pcie_rstn = platform.request("pcie_rstn")
        m.d.comb += phy.perst_n.eq(pcie_rstn.i)

    # 5. PCIe Endpoint
    m.submodules.endpoint = endpoint = PCIeEndpoint(
        phy, endianness="big",
    )

    # 6. DMA with loopback
    m.submodules.dma = dma = PCIeDMA(
        endpoint=endpoint,
        data_width=256,
        with_loopback=True,
        with_synchronizer=True,
        with_buffering=True,
        buffering_depth=16384,
    )

    # 7. LED status
    m.submodules.led_status = led_status = LEDStatus()
    m.d.comb += [
        led_status.link_up.eq(phy.link_up),
        led_status.ltssm.eq(phy.ltssm),
        led_status.dma_irq.eq(dma.irq),
    ]
    if platform is not None:
        for i in range(4):
            led = platform.request("led", i)
            m.d.comb += led.o.eq(led_status.leds[i])

    return m
```

### `LEDStatus` Module

| LED | Signal | Meaning |
|-----|--------|---------|
| LED0 | `link_up` | PCIe link is up |
| LED1 | `ltssm[4]` | LTSSM in L0 state |
| LED2 | `dma_irq` | DMA activity indicator |
| LED3 | heartbeat | 1 Hz blink from free-running counter |

### `ClockGen` Module

Wraps PLL and CLKDIV2 as Amaranth `Instance` objects:

```python
class ClockGen(Elaboratable):
    """Generate 100 MHz TLP clock from 50 MHz board oscillator."""

    def __init__(self, platform):
        self.clk_100 = Signal()    # 100 MHz output
        self.clk_200 = Signal()    # 200 MHz intermediate
        self.locked = Signal()     # PLL lock indicator

    def elaborate(self, platform):
        m = Module()

        # Request the 50 MHz clock pad
        clk50 = platform.request("clk50")

        # PLL Instance: 50 MHz -> 200 MHz
        m.submodules.pll = Instance("Gowin_PLL",
            i_clkin=clk50.i,
            i_init_clk=clk50.i,
            o_clkout0=self.clk_200,
            o_lock=self.locked,
        )

        # CLKDIV2 Instance: 200 MHz -> 100 MHz
        m.submodules.clkdiv2 = Instance("Gowin_CLKDIV2",
            i_HCLKIN=self.clk_200,
            i_RESETN=self.locked,
            o_CLKOUT=self.clk_100,
        )

        return m
```

The PLL and CLKDIV2 Verilog source files are generated at build time by `build.py` using `GowinPLLGenerator` and `GowinCLKDIVGenerator`, then added to the platform via `platform.add_file()`.

## 7. Build Flow

```mermaid
graph TD
    subgraph Step 1 - IP Generation
        S1A[GowinPCIeGenerator.generate<br/>SerDes + PCIe controller + UPAR arbiter]
        S1B[GowinPLLGenerator.generate<br/>PLL IP: 50 MHz to 200 MHz]
        S1C[GowinCLKDIVGenerator.generate<br/>CLKDIV2 IP: 200 MHz to 100 MHz]
    end

    subgraph Step 2 - Amaranth Elaborate
        S2A[PCIeDMALoopbackTop.elaborate<br/>builds full design hierarchy]
        S2B[Platform.prepare<br/>converts to Verilog + constraints]
        S2C[Add IP Verilog files<br/>serdes.v, pcie_controller.v,<br/>upar_arbiter.v, gowin_pll.v,<br/>gowin_clkdiv2.v, pll_init.v]
    end

    subgraph Step 3 - Gowin Synthesis
        S3A[GowinSynthesis<br/>synthesize Verilog to netlist]
        S3B[GowinPnR<br/>place and route]
        S3C[Bitstream generation<br/>.fs file]
    end

    subgraph Step 4 - Program
        S4[GowinProgrammer<br/>download .fs to FPGA via JTAG]
    end

    S1A --> S2A
    S1B --> S2C
    S1C --> S2C
    S2A --> S2B
    S2B --> S2C
    S2C --> S3A
    S3A --> S3B
    S3B --> S3C
    S3C --> S4
```

### `build.py` Script

```python
#!/usr/bin/env python3
"""Build script for the Gowin PCIe DMA loopback demo."""

import sys
import os
import logging

from gowin_pll_gen import PLLConfig, GowinPLLGenerator
from gowin_clkdiv_gen import CLKDIVConfig, GowinCLKDIVGenerator
from gw_pcie_test.platform import GW5ASTDVKPlatform
from gw_pcie_test.top import PCIeDMALoopbackTop

GOWIN_DIR = "/home/key2/Downloads/gowin"
IP_OUTPUT_DIR = "./build/ip"

def generate_ip():
    """Step 1: Generate all IP cores."""
    # PLL: 50 MHz -> 200 MHz
    pll_config = PLLConfig(
        gowin_dir=GOWIN_DIR,
        output_dir=IP_OUTPUT_DIR,
        fclkin=50.0,
        idiv_sel=1,
        mdiv_sel=8,
        odiv0_sel=2,
        init_clk_freq=50,
    )
    GowinPLLGenerator(pll_config).generate()

    # CLKDIV2: 200 MHz -> 100 MHz
    clkdiv_config = CLKDIVConfig(
        gowin_dir=GOWIN_DIR,
        output_dir=IP_OUTPUT_DIR,
        clkdiv_type="CLKDIV2",
    )
    GowinCLKDIVGenerator(clkdiv_config).generate()

    # PCIe IP is generated by GW5ASTPCIePHY during elaborate

def build():
    """Step 2+3: Elaborate and synthesize."""
    platform = GW5ASTDVKPlatform()

    # Add pre-generated IP files to platform
    add_ip_files(platform)

    top = PCIeDMALoopbackTop(gowin_path=GOWIN_DIR)
    platform.build(top, name="pcie_dma_loopback", build_dir="build")

def add_ip_files(platform):
    """Add generated IP Verilog files to the platform."""
    ip_dir = IP_OUTPUT_DIR
    # PLL files
    # CLKDIV2 files
    # (loaded from ip_dir/src/gowin_pll/, ip_dir/src/gowin_clkdiv2/)
    ...

if __name__ == "__main__":
    generate_ip()
    build()
```

### Build Commands

```bash
# Full build
pdm run python build.py

# IP generation only
pdm run python -c "from build import generate_ip; generate_ip()"

# Run tests
pdm run pytest tests/
```

## 8. pyproject.toml Structure

```toml
[project]
name = "amaranth-gowin-pcie-test"
version = "0.1.0"
description = "Gowin GW5AST PCIe Gen3 x4 DMA loopback demo in Amaranth HDL"
requires-python = ">=3.9"
dependencies = [
    "amaranth @ file:///${PROJECT_ROOT}/../amaranth",
    "amaranth-soc @ file:///${PROJECT_ROOT}/../amaranth-soc",
    "amaranth-stream @ file:///${PROJECT_ROOT}/../amaranth-stream",
    "amaranth-lib @ file:///${PROJECT_ROOT}/../lib",
    "amaranth-pcie @ file:///${PROJECT_ROOT}/../amaranth-pcie",
]

[build-system]
requires = ["pdm-backend"]
build-backend = "pdm.backend"

[tool.pdm]
distribution = true

[dependency-groups]
dev = [
    "pytest>=8.4.2",
]

[tool.pytest.ini_options]
testpaths = ["tests"]
```

### Dependency Graph

```mermaid
graph BT
    PROJ[amaranth-gowin-pcie-test]
    PCIE[amaranth-pcie]
    LIB[amaranth-lib]
    SOC[amaranth-soc]
    STREAM[amaranth-stream]
    CORE[amaranth]

    PROJ --> PCIE
    PROJ --> LIB
    PROJ --> SOC
    PROJ --> STREAM
    PROJ --> CORE

    PCIE --> LIB
    PCIE --> SOC
    PCIE --> STREAM
    PCIE --> CORE

    LIB --> SOC
    LIB --> STREAM
    LIB --> CORE

    SOC --> CORE
    STREAM --> CORE
```

All dependencies use `file:///` references to sibling packages in the monorepo workspace, following the same pattern established by `amaranth-pcie/pyproject.toml` and `lib/pyproject.toml`.

### Note on `gowin_pll_gen` and `gowin_clkdiv_gen`

These are standalone scripts in the parent directory, not installable packages. They are imported via `sys.path` manipulation in `build.py`:

```python
sys.path.insert(0, str(Path(__file__).parent.parent))
from gowin_pll_gen import PLLConfig, GowinPLLGenerator
from gowin_clkdiv_gen import CLKDIVConfig, GowinCLKDIVGenerator
```

## 9. PCIe Configuration Summary

| Parameter | Value |
|-----------|-------|
| Vendor ID | `0x22C2` — Gowin Semiconductor |
| Device ID | `0x1100` |
| Class Code | `0x058000` — Memory Controller / Other |
| Revision | `0x00` |
| Link Speed | Gen3 — 8 GT/s |
| Lane Width | x4 |
| Max Payload | 4096 bytes |
| TLP Clock | 100 MHz |
| Data Width | 256 bits — native Gowin IP width |
| BAR0 | 1 MB, 64-bit, prefetchable |
| BAR2 | 1 MB, 64-bit, prefetchable |
| BAR4 | 1 MB, 64-bit, prefetchable |
| MSI | Enabled |

## 10. Implementation TODO List

- [ ] Create `pyproject.toml` with PDM dependencies
- [ ] Create `gw_pcie_test/__init__.py`
- [ ] Implement `GW5ASTDVKPlatform` in `platform/gw5ast_dvk.py`
  - [ ] Define resources: clk50, rst_n, led x4, pcie_rstn
  - [ ] Define Gowin toolchain file/command templates
  - [ ] Override `create_missing_domain` to return None for sync
  - [ ] Add `.sdc` timing constraint template
  - [ ] Add `.cst` pin constraint generation
- [ ] Implement `ClockGen` in `clocking/clock_gen.py`
  - [ ] PLL Instance: 50 MHz → 200 MHz
  - [ ] CLKDIV2 Instance: 200 MHz → 100 MHz
  - [ ] Lock signal output
- [ ] Implement `LEDStatus` in `led_status.py`
  - [ ] link_up, ltssm, dma_irq, heartbeat indicators
- [ ] Implement `PCIeDMALoopbackTop` in `top.py`
  - [ ] Clock domain creation from ClockGen
  - [ ] GW5ASTPCIePHY instantiation with full PCIeConfig
  - [ ] PERST# connection
  - [ ] PCIeEndpoint instantiation
  - [ ] PCIeDMA with loopback + buffering plugins
  - [ ] LED wiring
- [ ] Implement `build.py`
  - [ ] IP generation step: PLL, CLKDIV2
  - [ ] PCIe IP generation via PHY elaborate
  - [ ] Platform build invocation
  - [ ] Add all IP Verilog files to platform
- [ ] Write simulation tests
  - [ ] `test_clock_gen.py` — verify ClockGen elaborates
  - [ ] `test_top.py` — verify full design elaborates with SimPCIePHY
  - [ ] `test_led_status.py` — verify LED behavior
- [ ] Write `README.md`
  - [ ] Project overview
  - [ ] Prerequisites: Gowin IDE, Python 3.9+, PDM
  - [ ] Build instructions
  - [ ] Hardware setup
  - [ ] Testing with host driver
