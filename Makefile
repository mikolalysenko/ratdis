RATTLE ?= ../rattle/rattle
OUT ?= build
BAZEL ?= bazel

.PHONY: all check dev fast
all: check

check:
	$(BAZEL) build //:ratdis

# These two iteration targets skip proofs. Never use them as proof evidence.
libs := $(RATTLE)/library
inputs := core=$(libs)/core/src/lib.rt \
          os=$(libs)/os/src/lib.rt,core \
          access=$(libs)/access/src/lib.rt,core,os \
          heap=$(libs)/heap/src/lib.rt,core,access,os \
          global=$(libs)/global/src/lib.rt,core \
          alloc=$(libs)/alloc/src/lib.rt,core,global \
          std=$(libs)/std/src/lib.rt,core,access,alloc,global,heap,os

fast: flags = -O3 --whole-program
dev fast:
	mkdir -p $(OUT)
	$(RATTLE)/build/rattle build --unproved $(flags) --crate-name ratdis \
		--library-crates core,os,access,heap,global,alloc,std \
		--output $(OUT)/ratdis-$@ $(inputs) ratdis=src/main.rt,core,std

.PHONY: test
RATDIS ?= bazel-bin/ratdis
test:
	RATDIS=$(RATDIS) python3 -m unittest discover -s tests -v

.PHONY: challenge
challenge: check
	python3 tests/challenge.py
