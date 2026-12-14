APP = build/WriteWatch.app
BINARY = $(APP)/Contents/MacOS/WriteWatch
PY = service.py api.py monitor.py sampler.py

.PHONY: all test run check
all: $(BINARY)

$(BINARY): WriteWatch.swift $(PY) Info.plist Makefile
	@mkdir -p $(APP)/Contents/MacOS $(APP)/Contents/Resources
	cp Info.plist $(APP)/Contents/
	cp $(PY) $(APP)/Contents/Resources/
	swiftc -swift-version 5 -O WriteWatch.swift -o $@
	codesign -f -s - $(APP)

test:
	/usr/bin/python3 -B -m unittest -v

check: all test
	codesign --verify --strict $(APP)
	/usr/bin/python3 -B smoke.py

run: all
	open $(APP)
