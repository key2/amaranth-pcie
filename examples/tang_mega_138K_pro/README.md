# Tang Mega 138K Pro — PCIe DMA Loopback Example

A complete PCIe Gen3 x4 DMA loopback example targeting the
**Sipeed Tang Mega 138K Pro** board (Gowin GW5AST-LV138FPG676AC1/I0 FPGA),
built entirely in [Amaranth HDL](https://amaranth-lang.org/) using the
`amaranth-pcie` library.

## What it demonstrates

| Feature | Description |
|---------|-------------|
| **PCIe endpoint** | Full TLP depacketizer/packetizer + crossbar via `PCIeEndpoint` |
| **DMA loopback** | Scatter-gather DMA with loopback, synchronizer, and buffering plugins |
| **Clock generation** | 50 MHz → PLL (200 MHz) → CLKDIV2 (100 MHz TLP clock), with PLL_INIT FSM |
| **LED status** | 4 LEDs showing PLL lock, link up, LTSSM state, and DMA activity |
| **Gowin SerDes** | Hard IP PCIe controller wrapped by `GW5ASTPCIePHY` |

## Prerequisites

- **Gowin IDE** V1.9.12 or later (provides `gw_sh` synthesis/PnR tool)
- **Python 3.11+** with the `amaranth-pcie` package installed
- **Sipeed Tang Mega 138K Pro** board (or compatible GW5AST-138B DVK)
- **openFPGALoader** (optional, for programming via JTAG)

## Project structure

```
tang_mega_138K_pro/
├── build.py                              # Build script (PLL/CLKDIV IP gen + platform.build())
├── pyproject.toml                        # Project config + dependencies
├── ARCHITECTURE.md                       # Detailed architecture documentation
│
├── gw_pcie_test/
│   ├── __init__.py                       # Package exports
│   ├── top.py                            # Top-level design (PHY + Endpoint + DMA + LEDs)
│   ├── led_status.py                     # LED status indicators
│   ├── clocking/
│   │   ├── __init__.py
│   │   └── clock_gen.py                  # PLL + CLKDIV2 + PLL_INIT FSM
│   └── platform/
│       ├── __init__.py
│       └── gw5ast_dvk.py                # Platform definition with SDC constraints
│
└── tests/
    ├── __init__.py
    ├── test_led_status.py                # LED module unit tests
    └── test_top_elaborate.py             # Top-level elaboration tests
```

## How to build

```bash
cd examples/tang_mega_138K_pro

# Install amaranth-pcie (editable, from the parent package)
pip install -e ../..

# Build the bitstream (generates IP + runs Gowin synthesis/PnR)
python build.py --gowin-path /path/to/gowin

# Generate IP files only (no synthesis)
python build.py --gowin-path /path/to/gowin --generate-ip-only

# Generate build files without running gw_sh
python build.py --gowin-path /path/to/gowin --no-build
```

The build script:
1. Generates PLL IP (50 MHz → 200 MHz) and CLKDIV2 IP (200 MHz → 100 MHz)
2. Elaborates the full design via `platform.build()`
3. Runs Gowin synthesis + place-and-route via `gw_sh`
4. Produces a `.fs` bitstream in `build/`

## Timing constraints

The platform ([`gw5ast_dvk.py`](gw_pcie_test/platform/gw5ast_dvk.py)) injects
SDC timing constraints via `toolchain_prepare()`:

| Constraint | Purpose |
|------------|---------|
| `create_clock -name div_clk -period 10` on `clock_gen/clkdiv2/CLKOUT` | Defines the 100 MHz TLP clock for STA |
| `set_false_path` between `clk50_0__io` and `div_clk` | CDC crossings (PERST# synchroniser, pipe_ready handshake) use dedicated synchroniser logic |
| `set_multicycle_path 2 -setup` on UPAR arbiter `upar_wren_o_s1` / `upar_rden_o_s1` | The UPAR arbiter FSM spends 3+ cycles in JUDG_ADDR before sampling, so these paths have multi-cycle slack |

Without these constraints, the Gowin STA tool reports ~0.8 ns setup violations
on the UPAR arbiter paths that are false positives.

## LED indicators

| LED | Signal | Behaviour |
|-----|--------|-----------|
| LED 0 | PLL lock | Steady on when PLL is locked |
| LED 1 | Link up | Steady on when PCIe link is up |
| LED 2 | LTSSM L0 | Blinks at ~1 Hz when LTSSM is in L0 state (0x11) |
| LED 3 | DMA activity | Lights for ~167 ms on each DMA IRQ pulse |

## Running tests

```bash
cd examples/tang_mega_138K_pro
pip install pytest
pytest tests/ -v
```
