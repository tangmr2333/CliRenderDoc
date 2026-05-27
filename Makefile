# ──────────────────────────────────────────────────────────────────────
# CliRenderDoc - Build Configuration
# ──────────────────────────────────────────────────────────────────────
#
# Prerequisites:
#   - Android NDK r29+ (aarch64-linux-android21-clang in PATH)
#   - Python 3.6+
#   - ADB (system, NOT RenderDoc-bundled)

NDK_CC := aarch64-linux-android21-clang
CFLAGS := -O2 -Wall -Wextra
LDFLAGS := -static

SRC_DIR := src
BIN_DIR := bin/android

.PHONY: all clean trigger

all: trigger

trigger: $(BIN_DIR)/rdoc_trigger

$(BIN_DIR)/rdoc_trigger: $(SRC_DIR)/rdoc_trigger.c
	@mkdir -p $(BIN_DIR)
	$(NDK_CC) $(CFLAGS) $(LDFLAGS) -o $@ $<
	@echo "Built: $@ ($(shell stat -f%z $@ 2>/dev/null || stat --printf='%s' $@ 2>/dev/null) bytes)"

clean:
	rm -f $(BIN_DIR)/rdoc_trigger
