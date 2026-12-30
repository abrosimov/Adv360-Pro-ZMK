# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

ZMK firmware **config** (not the ZMK source) for the Kinesis Advantage 360 Pro — a wireless split keyboard with two independent nRF52840 halves (`adv360_left`, `adv360_right`). Editing here means editing device-tree keymaps and Kconfig, then producing two `.uf2` firmware files, one per half.

There is no application source to compile in this repo. The ZMK application, Zephyr, and the board's build machinery come from a **custom ZMK fork** pulled by west, pinned in `config/west.yml`: `refil/zmk@adv360-z3.5-2` (not upstream `zmkfirmware/zmk`). Upstream ZMK docs mostly apply, but RGB Underglow / Backlight / Power Management behave differently on this fork (see `README.md` "note").

## Building firmware

Two paths, both produce `left.uf2` + `right.uf2`:

- **GitHub Actions** (`.github/workflows/build.yml`) — push any commit; download the artifact. Builds two variants: `firmware-no-clique` and `firmware-clique` (the latter enables ZMK Studio).
- **Local container** (needs Docker or Podman — Podman preferred if both present — plus [Task](https://taskfile.dev) and `make`). `Taskfile.yml` is the entry point; the upstream `Makefile` does the build and stays usable directly as the legacy route (`make`, `make left`, `make clean*`), without keymap snapshots:
  - `task build` — build both halves → `firmware/*.uf2`, plus the keymap snapshot `firmware/<timestamp>-<commit>.keymap` (a copy of `config/adv360.keymap` taken before the build; `COMMIT` is `xxxxxx` outside git). It runs `make all` with the same `TIMESTAMP` and `COMMIT`, so the names match
  - `task build:left` — build left half only (also writes the snapshot)
  - `task flash -- [<file.uf2|dir|artifact.zip>] [--half left|right|both]` — flash via the `adv360-flash` command (see below); default `firmware/`, both halves, left first
  - `task clean:firmware` — delete `firmware/*.uf2` and `firmware/*.keymap` (keeps the build image)
  - `task clean:image` — remove the Docker image only
  - `task clean` — both of the above
  - `task check` — ruff, pyrefly and pytest for `src/adv360_flash/`, as CI runs them

Under the hood the container runs `bin/build.sh`, which calls `west build -s zmk/app -b adv360_left|adv360_right -- -DZMK_CONFIG=/app/config`. To build a single board directly inside a ZMK-toolchain environment (e.g. debugging one half):

```
west build -s zmk/app -p -d build/left  -b adv360_left  -S studio-rpc-usb-uart -- -DZMK_CONFIG="$PWD/config" -DCONFIG_ZMK_STUDIO=y
west build -s zmk/app -p -d build/right -b adv360_right -- -DZMK_CONFIG="$PWD/config"
```

Note the asymmetry: the **left** half is the one built with ZMK Studio (`studio-rpc-usb-uart` snippet + `CONFIG_ZMK_STUDIO=y`); the right half is not. This is the "Clique" build.

## Editing the keymap

`config/adv360.keymap` is the **single source of truth** — the device-tree keymap actually compiled into firmware. `adv360_left.keymap` and `adv360_right.keymap` are thin wrappers that only `#include "adv360.keymap"`, so both halves share one keymap. Keep at least one space between behaviours; a malformed grid breaks the build.

The GUI [Nick Coutsos keymap editor](https://nickcoutsos.github.io/keymap-editor/) reads and writes **`adv360.keymap` directly**, using `config/info.json` for the physical layout (the `LAYOUT` object: 76 keys with `row`/`col`/`x`/`y`/`w`). So editor edits are committed straight to the `.keymap` (see commits authored by `keymap-editor[bot]`, e.g. `da9af49`, which touch `adv360.keymap` + `info.json`).

There is **no `keymap.json`** — it was a stale artefact from an older editor flow, not read by the build (grep the repo: nothing references it) and never written by the current editor, so it was removed. Do not reintroduce a parallel JSON keymap; edit `adv360.keymap` (by hand or via the editor). `UPGRADE.md` still references `keymap.json` for the V2→V3 migration, but that guidance predates its removal.

Combos and other position-dependent features need exact matrix key positions — see `assets/key-positions.md` (image + text).

### Keymap structure

Layers in `config/adv360.keymap` (index → `display-name`): `0 Base`, `1 Swap`, `2 Punct`, `3 Mod`, `4 Nav`, `5 Sym`, `6 Brackets`, `7 Num`, `8 Mouse`, `9 SymSwap`, `10 NumSwap`. The full design (what each layer holds, how it is reached, how it behaves) is in `docs/layers-v2.pdf`. The layer's colour comes from its **index**, per the table in `README.md` (index 4 = red, 5 = magenta/purple), not from its `display-name`. Layer switching uses `&mo` referencing these indices (in bindings, in the `lt_ent` / `lt_del` hold-taps, in `combos` and in `conditional_layers`), so **renumbering or reordering layers breaks those references**. Swap sits low on purpose: Sym/Nav/Mouse etc. stack above it.

How layers are reached (all momentary — hold only, no toggles or one-shots):
- Thumbs: Sym = both big inner keys, as hold-taps that never repeat: left `&lt_del` (tap Delete, hold-preferred — any key pressed while held means Sym) and right `&lt_ent` (tap Enter, balanced — Sym is decided when the other key is released). Punct = both small upper keys (and inner row 2); Nav = both small lower keys.
- Inner columns: row 1 Mod, row 2 Punct (also on the small upper thumbs), row 3 Brackets — same on both halves.
- Combos (`combos` node, 40 ms): Alt+Cmd (63+64 or 71+72) → Swap; Ctrl+Esc thumb pair (35+36 / 37+38) → Mouse; Punct+Nav small thumbs (52+67 / 53+68) → Num.

Swap is Base with both halves traded positionally (left position N ↔ its mirror on the right, thumbs included). `conditional_layers` turn Swap+Sym into SymSwap and Swap+Num into NumSwap, the same swap applied to those layers; Nav, Brackets, Punct and Mouse already hold the same set on both halves and have no twin. When Base, Sym or Num change, update the matching keys in Swap / SymSwap / NumSwap too.

Symbols in Sym, Brackets and Punct (and so SymSwap) are sent as `&kp RA(...)` — Right Option + US keycode. This relies on the custom macOS layouts EN-Prog / RU-Prog (kept in the user's ansible repo), where Option(+Shift)+key prints the US symbol in both English and Russian. Without those layouts, these keys print macOS Option characters. Num, Nav and Mouse send plain keycodes.

Custom behaviours defined inline: `hm` (homerow mods, hold-tap, unused), `lt_ent` (Enter/Sym hold-tap), `lt_del` (Delete/Sym hold-tap) and `macro_ver` (the version macro, see below). `config/macros.dtsi` holds additional macros, `#include`d into the `behaviors` block.

## `config/version.dtsi` is generated — do not edit

`version.dtsi` is auto-generated by `bin/get_version_local.sh` (local, invoked by `make`) and `bin/get_version.sh` (CI). It encodes build date + branch prefix + commit hash into the `macro_ver` macro, typeable on the keyboard via **Mod+V**. The Makefile runs the generator before building and `git checkout config/version.dtsi` after, so the working tree stays clean. The committed file is empty by design; leave it alone.

## Board / Kconfig configuration

Board definition: `config/boards/arm/adv360/` (`.dts` per half, `*_defconfig`, `Kconfig*`, pinctrl, dtsi). Most feature flags live in **`adv360_left_defconfig`** — it is the primary knob file. Commonly-toggled options (documented in `README.md`):

- `CONFIG_ZMK_HID_KEYBOARD_EXTENDED_REPORT` — set `=y` for F13–F24 / INTL keys under NKRO.
- `CONFIG_BT_BAS` — set `=y` to report battery over BLE (off by default; can wake some hosts).
- `CONFIG_ZMK_RGB_UNDERGLOW_MOD_COLOR` — hex RGB for the Caps/Num/Scroll-lock indicator LEDs.

When a setting affects both modules (e.g. indicator colour), change **both** `adv360_left_defconfig` and `adv360_right_defconfig`.

## Conventions

- Firmware output (`firmware/*.uf2`) and the keymap snapshots (`firmware/*.keymap`, ignored by `firmware/.gitignore`) are gitignored.
- Keep upstream files untouched, so updates from upstream (KinesisCorporation/Adv360-Pro-ZMK) merge without conflicts: `Makefile`, `README.md`, the root `.gitignore`, `bin/*.sh`, `Dockerfile` and `.github/workflows/build.yml` stay as upstream ships them. Local tasks go into `Taskfile.yml`, which calls upstream `make` targets instead of editing their recipes, ignore rules into a `.gitignore` in the directory concerned, and documentation into `docs/` or this file.
- The default/main branch here is `V3.0`. `UPGRADE.md` covers the V2→V3 keymap-matrix migration (the source of most user merge conflicts).
- Flashing: put each half into bootloader (Mod+macro1 left, Mod+macro3 right, or physical reset button) and copy the matching `.uf2`; `settings-reset.uf2` at repo root clears stored settings. Full procedure in `README.md`.

## `task flash` and the flashed-keymap record

`adv360-flash`, the console script of the package `src/adv360_flash/` (Python ≥ 3.12, stdlib only, run by `uv run adv360-flash` from the repository), copies firmware to a half in bootloader mode. It accepts CI names `<ts>-<sha7>-left|right.uf2` and local names `<ts>-<commit>-left|right-clique.uf2`; files with other names are ignored in a directory and refused as a single argument. A CI artifact `.zip` is unpacked flat by base name; two `.uf2` or `.keymap` members with the same name (compared case-insensitively) are refused. The bootloader drive is the volume under `/Volumes` holding `INFO_UF2.TXT` that appears after the prompt; the drive vanishing right after the copy counts as success.

Flashing the left half (the central half, which holds the keymap) also records which keymap is on the keyboard, for the Hammerspoon help overlay:

- Keymap source for the firmware's commit: the snapshot `<ts>-<commit>.keymap` next to the `.uf2`, else `git show <commit>:config/adv360.keymap` (after `git fetch origin` if the commit is missing). No commit (`xxxxxx`), no source (a snapshot that is not UTF-8 counts as none, without falling back to git) or a failed render: the half is flashed, nothing is recorded, and the script says why; an existing state file is replaced by an unknown-keymap record (below), and earlier renders are left alone.
- Renders: keymap-drawer, pinned in `src/adv360_flash/render.py` (`KEYMAP_DRAWER`, run through `uvx` on a pinned Python), with the physical layout `config/boards/arm/adv360/adv360-layouts.dtsi` of the repository the command runs in (`git rev-parse --show-toplevel` from the current directory, else the current directory), which also holds the default `firmware/`. One SVG per layer, `<index:02>-<display-name>.svg`, in `$XDG_DATA_HOME/keyboard/adv360/<commit>/` (default `~/.local/share/...`). Conditional layers (SymSwap, NumSwap) are drawn as ordinary layers; combos are drawn on every layer.
- State: `$XDG_STATE_HOME/keyboard/adv360.json` (default `~/.local/state/...`) with `sha`, `firmware`, `flashed_at` (UTC ISO 8601), `keymap_source` (`snapshot` or `git`), `renders_dir` and `layers` (`index`, `name`, `file`). After an unrecordable left flash, or one whose renders or state could not be written, it holds only `sha: null`, `firmware`, `flashed_at` and `reason`; it is not created when absent. Renders are staged and moved into place, and the state is written atomically, only after the copy succeeded.

User-facing description: `docs/flashing.md`. Rendering happens at flash time on the Mac, not in CI; leave `.github/workflows/build.yml` alone for this. The package and its dev tooling are declared in `pyproject.toml` (`task check`). Its modules: `firmware` (choosing the `.uf2` files), `commands` (running subprocesses), `keymap` (the keymap of a commit), `render` (keymap-drawer), `record` (renders directory and state file), `drive` (bootloader drives and the copy), `flasher` (the flash sequence) and `cli` (arguments and wiring).
