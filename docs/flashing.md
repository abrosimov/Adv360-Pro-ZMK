# Flashing with `task flash` (macOS)

Local work goes through [Task](https://taskfile.dev) (`brew install go-task`); `task --list` shows every task. `Taskfile.yml` calls the upstream `Makefile` unchanged for the build itself, and `make` stays usable on its own as the legacy route. `task build` and `task build:left` also leave `firmware/<timestamp>-<commit>.keymap`, a copy of `config/adv360.keymap` taken before the build; plain `make` does not, so `task flash` then takes the keymap from git at the firmware's commit. `task clean:firmware` removes the snapshots with the firmware.

`task flash` copies the firmware for you and, after flashing the left half, records on the Mac which keymap the keyboard now holds. It needs [uv](https://docs.astral.sh/uv/) (`brew install uv`); no container.

```shell
task flash                                                   # newest left/right pair in firmware/
task flash -- --half left                                    # one half only: left, right or both (default)
task flash -- ~/Downloads/firmware-clique.zip                # a CI artifact as downloaded
task flash -- firmware/202612291200-7f9b576-left-clique.uf2  # one file; its name gives the half
```

The firmware argument may be a `.uf2` file, a directory or a downloaded CI artifact `.zip`; for a directory or a zip the newest build is used, and a zip holding two `.uf2` or `.keymap` files of the same name is refused. Both halves are flashed left first: the script asks you to put each half into the bootloader (Mod+macro1 for the left, Mod+macro3 for the right, or the reset button), waits up to 120 seconds for a newly mounted drive that contains `INFO_UF2.TXT` and copies the file onto it. The drive disconnecting straight after the copy is expected. Drives that were already mounted before the prompt are ignored, so re-enter the bootloader if one was left mounted. You can also run the command directly from the repository: `uv run adv360-flash --help`.

After the left half is flashed, the script renders every layer of the keymap built into that firmware with [keymap-drawer](https://github.com/caksoylar/keymap-drawer) and records it:

* `~/.local/state/keyboard/adv360.json` holds the commit, the firmware file name, the time it was flashed (UTC), where the keymap came from (`snapshot` or `git`), the render directory and the list of layers.
* `~/.local/share/keyboard/adv360/<commit>/` holds one SVG per layer, named `<index>-<display-name>.svg` (for example `05-Sym.svg`).

`XDG_STATE_HOME` and `XDG_DATA_HOME` replace `~/.local/state` and `~/.local/share` when set. The keymap is taken from the snapshot a local build writes next to its firmware (`firmware/<timestamp>-<commit>.keymap`, a copy of `config/adv360.keymap` at build time, including uncommitted edits), otherwise from `config/adv360.keymap` at that commit in git (fetched from `origin` if the commit is not local). If neither is available, or the firmware was built without git (commit `xxxxxx`), or rendering fails, the half is still flashed and the script says why; nothing is recorded, but an existing `adv360.json` is replaced by one that says the flashed keymap is unknown (`sha` is `null`, with the firmware file name, the time and the reason), so it no longer names a keymap that is not on the keyboard. The same happens when the renders or the record cannot be written, which also makes the script exit with an error. The renders of earlier keymaps are kept. The physical layout of the renders is `config/boards/arm/adv360/adv360-layouts.dtsi` from the working tree.

