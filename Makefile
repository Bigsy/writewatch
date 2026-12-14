APP = build/WriteWatch.app
BINARY = $(APP)/Contents/MacOS/WriteWatch
PY = service.py api.py monitor.py sampler.py
ICON = build/WriteWatch.icns
ICONSET = build/WriteWatch.iconset

.PHONY: all test run check
all: $(BINARY)

$(ICON): Assets/WriteWatch.png Makefile
	@mkdir -p $(ICONSET)
	@set -e; for size in 16 32 128 256 512; do \
		name="$(ICONSET)/icon_$${size}x$${size}"; \
		sips -Z $$size "$<" --out "$$name.png" >/dev/null; \
		sips -Z $$((size * 2)) "$<" --out "$$name@2x.png" >/dev/null; \
	done
	iconutil -c icns $(ICONSET) -o $@

$(BINARY): WriteWatch.swift $(PY) $(ICON) Info.plist Makefile
	@mkdir -p $(APP)/Contents/MacOS $(APP)/Contents/Resources
	cp Info.plist $(APP)/Contents/
	cp $(PY) $(ICON) $(APP)/Contents/Resources/
	swiftc -swift-version 5 -O WriteWatch.swift -o $@
	codesign -f -s - $(APP)

test:
	/usr/bin/python3 -B -m unittest -v

check: all test
	codesign --verify --strict $(APP)
	/usr/bin/python3 -B smoke.py

run: all
	open $(APP)
