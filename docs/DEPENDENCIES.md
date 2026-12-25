# Dependencies and safety

Audit of 2026-11-03. Re-run it after any dependency update:

```
uv run --no-project python tools/audit_deps.py [extra-package ...]
```

It checks every package pinned in `uv.lock` against PyPI's advisories and the [OSV](https://osv.dev) vulnerability database, and reports whether the wheel has a [PEP 740](https://peps.python.org/pep-0740/) provenance attestation (built and uploaded by CI from the named repository). It exits with code 1 if anything is vulnerable or yanked.

## How packages get installed

- **One source:** every package comes from the official PyPI index (`https://pypi.org/simple`); `uv.lock` has no other source.
- **Pinned and hash-checked:** `uv.lock` pins exact versions and the SHA-256 of every file (291 hashes); uv refuses a download that does not match.
- **Wheels only:** all runtime packages install from prebuilt wheels, so no package runs code at install time. The only build step is our own package, built by `hatchling` (PyPA).
- **No network use by cs2hd:** `src/cs2hd` imports no networking module. The only socket is in `spike/capture_spike.py`, which talks to CS2's console on `127.0.0.1`.

## Python packages

Result on 2026-11-03: **no known vulnerabilities and nothing yanked** in any of them.

| Package | Version | Why | Provenance attestation | License |
|---|---|---|---|---|
| demoparser2 | 0.42.1 | demo parsing (Rust) | none - see below | MIT (GitHub; PyPI metadata is empty) |
| pandas | 3.1.0 | demoparser2 output | pandas-dev/pandas | BSD-3-Clause |
| numpy | 2.5.4 (2.4.6 on Python 3.11) | collision raycaster (direct dependency since Phase 4; was already installed via pandas) | numpy/numpy-release | BSD-3-Clause and others |
| polars, polars-runtime-32 | 2.1.0 | required by demoparser2 (unused by us) | pola-rs/polars | MIT |
| pyarrow | 26.0.1 | required by demoparser2 (unused by us) | none (Apache release process) | Apache-2.0 |
| tqdm, colorama | 4.70.1, 0.4.6 | required by demoparser2 | tqdm/tqdm; colorama none (2022 release, before attestations) | MPL-2.0 AND MIT; BSD |
| python-dateutil, tzdata | 4.0.0, 2026.6 | via pandas | dateutil/dateutil; python/tzdata | BSD-3-Clause; Apache-2.0 |
| pytest + iniconfig, pluggy, packaging, pygments | 9.2.0 … | tests only (dev group) | yes for all but pygments | MIT / BSD / Apache |
| hatchling | 1.33.0 | builds our package | pypa/hatch | MIT |
| pycairo | 1.29.2 | tactical 2D renderer (chosen 2026-11-03) | none | LGPL-2.1-only OR MPL-1.1 |

pycairo's Windows wheel bundles the cairo library (1.18.6); on Linux/macOS it needs the system cairo. LGPL/MPL is fine for a dependency of an MIT project; an app that bundles it must let users replace the library. Pillow 13.0.0 (MIT-CMU, attested) was the alternative; it passed the same checks but was slower or aliased (measured on a typical 1080p tactical frame: 71 fps aliased, 22 fps with 2x supersampling, 392 fps for cairo).

### demoparser2, the one compiled dependency without an attestation

It is the most important dependency and the least provable, so it got extra checks:
- Source: [LaihoE/demoparser](https://github.com/LaihoE/demoparser), MIT, public since 2023, ~740 stars, active (last push 2026-10-29), widely used by CS2 tools.
- Its Rust dependencies (`src/python/Cargo.toml`: pyo3, polars, memmap2, protobuf, ahash, ...) include no networking crate.
- The wheel ships a CycloneDX SBOM listing the 192 crates compiled into it: no HTTP, TLS, socket or async-network crate.
- The compiled module (`demoparser2.cp3xx-win_amd64.pyd`) imports only the C runtime, `kernel32`, `ntdll`, `bcryptprimitives` (random numbers) and the Python DLL - no `ws2_32`, `winhttp` or `wininet`, i.e. it has no linked way to use the network.

What this cannot prove: that the wheel was built from exactly that source (no attestation). Trust rests on the maintainer's PyPI account, as for most native packages.

## External tools (not Python packages)

| Tool | Where from | Checks |
|---|---|---|
| HLAE 2.194.0 | official GitHub release of [advancedfx/advancedfx](https://github.com/advancedfx/advancedfx/releases) (MIT) | SHA-256 matches GitHub's release digest. The `.asc` PGP signature was not verified. It injects `AfxHookSource2.dll` into CS2, which is why CS2 is always started with `-insecure` (VAC off; never join online servers in that session). The hook DLL imports `ws2_32` - needed for `-afxFixNetCon` (fixes CS2's console socket) and HLAE's optional script WebSocket. HLAE's update check is opt-in and only runs from its window; we start it with `-noGui -noConfig`, so it is never triggered (from the source code: `hlae/MainForm.cs`, `hlae/Config.cs`). Upgraded from 2.192.10 on 2026-12-24 (approved by the user) because 2.192.10 no longer hooks CS2: `hlae_2_194_0.zip`, 9,141,057 bytes, SHA-256 `82c3d4649ffcf9de93e1bc266061299280489ff465f9f2e6a38ac1877386eda1` = GitHub's release digest. Re-checked in the v2.194.0 source: the update check is still off by default (`Config.cs`: `UpdateCheck = 0`) and lives in the window we never open. Not done: `HLAE.exe` is not code-signed, the `.asc` signature was not verified, and a Windows Defender scan of the folder could not be run on this PC (the scan command fails). |
| Source2Viewer-CLI 20.1 | official GitHub release of [ValveResourceFormat/ValveResourceFormat](https://github.com/ValveResourceFormat/ValveResourceFormat/releases) (MIT, ~2,550 stars, since 2015), `cli-windows-x64.zip` 50 MB, built by GitHub Actions | SHA-256 matches GitHub's release digest. Its CLI source (`CLI/Decompiler.cs`, `CLI.csproj`: only ConsoleAppFramework + the VRF library) contains no network code - checked statically, network traffic not observed. Used only to export a map's collision mesh from the user's own `maps/<map>.vpk` (read-only), once per CS2 build and map; the result is cached as `.npz` in `%LOCALAPPDATA%\cs2-highlight-director\cache\geometry`. Approved by the user on 2026-11-04. |
| ffmpeg 8.1.2 | installed by the user (winget, gyan.dev build) | not shipped by this project |
| CS2 / Steam | user's own install | read-only access to `pak01_dir.vpk` for radar images and map overviews, decoded by our own code (`src/cs2hd/vpk.py`, `vtex.py`) and cached as PNG in `%LOCALAPPDATA%\cs2-highlight-director\cache` - never in the repository |
