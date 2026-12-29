# GNU make reads this file before Makefile. It keeps the local additions out of
# the upstream Makefile, so updates from upstream merge without conflicts: the
# upstream targets are included unchanged and only gain prerequisites here.
include Makefile

KEYMAP_SNAPSHOT := firmware/$(TIMESTAMP)-$(or $(COMMIT),xxxxxx).keymap

.PHONY: flash keymap_snapshot clean_keymap_snapshots

# The copy is taken before the build, so the snapshot matches the firmware even
# when config/adv360.keymap has uncommitted edits.
all left: keymap_snapshot

keymap_snapshot:
	cp config/adv360.keymap $(KEYMAP_SNAPSHOT)

clean_firmware: clean_keymap_snapshots

clean_keymap_snapshots:
	rm -f firmware/*.keymap

flash:
	uv run --script bin/flash.py $(if $(FIRMWARE),"$(FIRMWARE)") $(if $(HALF),--half $(HALF))
