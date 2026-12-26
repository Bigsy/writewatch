APP = build/WriteWatch.app
INSTALL_DIR ?= /Applications
BINARY = $(APP)/Contents/MacOS/WriteWatch
MACOS_MIN = $(shell /usr/bin/plutil -extract LSMinimumSystemVersion raw Info.plist)
PY = service.py api.py monitor.py sampler.py
SWIFT = WriteWatch.swift History.swift Settings.swift
ICON = build/WriteWatch.icns
ICONSET = build/WriteWatch.iconset

.PHONY: all build install launch test run check help
all: build
build: $(BINARY)

install: build
	/usr/bin/swift install.swift "$(APP)" "$(INSTALL_DIR)"

launch:
	open "$(INSTALL_DIR)/WriteWatch.app"

help:
	@printf '%s\n' \
		'make build    Build and sign build/WriteWatch.app (default)' \
		'make run      Build and open the development copy' \
		'make install  Build and install or update $(INSTALL_DIR)/WriteWatch.app' \
		'make launch   Open the installed copy' \
		'make test     Run unit tests' \
		'make check    Build, test, verify signing and run the service smoke test' \
		'Override INSTALL_DIR to choose another Applications folder.'

$(ICON): Assets/WriteWatch.png Makefile
	@mkdir -p $(ICONSET)
	@set -e; for size in 16 32 128 256 512; do \
		name="$(ICONSET)/icon_$${size}x$${size}"; \
		sips -Z $$size "$<" --out "$$name.png" >/dev/null; \
		sips -Z $$((size * 2)) "$<" --out "$$name@2x.png" >/dev/null; \
	done
	iconutil -c icns $(ICONSET) -o $@

$(BINARY): $(SWIFT) $(PY) $(ICON) Info.plist Makefile
	@mkdir -p $(APP)/Contents/MacOS $(APP)/Contents/Resources
	cp Info.plist $(APP)/Contents/
	cp $(PY) $(ICON) $(APP)/Contents/Resources/
	swiftc -target $(shell uname -m)-apple-macosx$(MACOS_MIN) -swift-version 5 -O $(SWIFT) -o $@
	codesign -f -s - $(APP)

test:
	/usr/bin/python3 -B -m unittest -v

check: all test
	codesign --verify --strict $(APP)
	/usr/bin/python3 -B smoke.py

run: all
	open $(APP)
