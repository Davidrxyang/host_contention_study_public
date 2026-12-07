# Build the C2M traffic generator.
#
#   make              best vector ISA for this machine (-march=native)
#   make VEC=avx2     force 256-bit AVX2 even if AVX-512 is present
#                     (use this for apples-to-apples Intel vs AMD comparisons)
#   make VEC=scalar   plain 64-bit loads/stores
#
# The ISA that was actually used is printed in every c2m result line.

CC ?= gcc
VEC ?= native
CFLAGS = -O2 -g -Wall -Wextra -march=native -funroll-loops

ifeq ($(VEC),avx2)
CFLAGS += -mno-avx512f -DC2M_FORCE_AVX2
else ifeq ($(VEC),scalar)
CFLAGS += -DC2M_FORCE_SCALAR -fno-tree-vectorize
endif

all: c2m

c2m: c2m.c
	$(CC) $(CFLAGS) -o $@ $<

clean:
	rm -f c2m

.PHONY: all clean
