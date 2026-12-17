# SPDX-License-Identifier: BSD-3-Clause
PYTHON   ?= python3
INSTALL  ?= install
PREFIX   ?= /usr
BINDIR   ?= $(PREFIX)/bin
DATADIR  ?= $(PREFIX)/share
APPDIR   ?= $(DATADIR)/sof-utils/sof-eq
DESTDIR  ?=

PY_SRCS  := $(wildcard sof_eq/*.py)

.PHONY: all check install uninstall clean

all: check

check:
	$(PYTHON) -B -m py_compile sof-eq $(PY_SRCS) $(wildcard tests/*.py)
	$(PYTHON) -B -m unittest discover -s tests

install:
	$(INSTALL) -d "$(DESTDIR)$(BINDIR)"
	$(INSTALL) -d "$(DESTDIR)$(APPDIR)/sof_eq"
	$(INSTALL) -m 0755 sof-eq "$(DESTDIR)$(APPDIR)/sof-eq"
	$(INSTALL) -m 0644 $(PY_SRCS) "$(DESTDIR)$(APPDIR)/sof_eq/"
	$(INSTALL) -m 0644 pyproject.toml requirements.txt README.md "$(DESTDIR)$(APPDIR)/"
	ln -sf "$(APPDIR)/sof-eq" "$(DESTDIR)$(BINDIR)/sof-eq"

uninstall:
	rm -f "$(DESTDIR)$(BINDIR)/sof-eq"
	rm -rf "$(DESTDIR)$(APPDIR)"

clean:
	rm -rf sof_eq/__pycache__ tests/__pycache__ __pycache__ build dist *.egg-info
