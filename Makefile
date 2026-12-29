DOCKER := $(shell { command -v podman || command -v docker; })
TIMESTAMP := $(shell date -u +"%Y%m%d%H%M")
COMMIT := $(or $(shell git rev-parse --short HEAD 2>/dev/null),xxxxxx)
KEYMAP_SNAPSHOT := firmware/$(TIMESTAMP)-$(COMMIT).keymap
ifeq ($(shell uname),Darwin)
SELINUX1 :=
SELINUX2 :=
else
SELINUX1 := :z
SELINUX2 := ,z
endif

.PHONY: all left flash clean_firmware clean_image clean

all:
	$(shell bin/get_version_local.sh clique >> /dev/null)
	cp config/adv360.keymap $(KEYMAP_SNAPSHOT)
	$(DOCKER) build --tag zmk --file Dockerfile .
	$(DOCKER) run --rm -it --name zmk \
		-v $(PWD)/firmware:/app/firmware$(SELINUX1) \
		-v $(PWD)/config:/app/config:ro$(SELINUX2) \
		-e TIMESTAMP=$(TIMESTAMP) \
		-e COMMIT=$(COMMIT) \
		-e BUILD_RIGHT=true \
		zmk
	git checkout config/version.dtsi

left:
	$(shell bin/get_version_local.sh clique >> /dev/null)
	cp config/adv360.keymap $(KEYMAP_SNAPSHOT)
	$(DOCKER) build --tag zmk --file Dockerfile .
	$(DOCKER) run --rm -it --name zmk \
		-v $(PWD)/firmware:/app/firmware$(SELINUX1) \
		-v $(PWD)/config:/app/config:ro$(SELINUX2) \
		-e TIMESTAMP=$(TIMESTAMP) \
		-e COMMIT=$(COMMIT) \
		-e BUILD_RIGHT=false \
		zmk
	git checkout config/version.dtsi

flash:
	uv run --script bin/flash.py $(if $(FIRMWARE),"$(FIRMWARE)") $(if $(HALF),--half $(HALF))

clean_firmware:
	rm -f firmware/*.uf2 firmware/*.keymap

clean_image:
	$(DOCKER) image rm zmk docker.io/zmkfirmware/zmk-build-arm:stable

clean: clean_firmware clean_image
