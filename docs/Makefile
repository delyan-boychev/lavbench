# Minimal makefile for Sphinx documentation
#

SPHINXOPTS    ?=
SPHINXBUILD   ?= sphinx-build
SOURCEDIR     = source
BUILDDIR      = build
SCRIPTSDIR    = scripts

# Detect micromamba env — use it if available, else fall back to pip
LBCMD = micromamba run -n lavbench_backend $(SPHINXBUILD)
PYCMD = micromamba run -n lavbench_backend python3
ifeq (, $(shell which micromamba 2>/dev/null))
  LBCMD = $(SPHINXBUILD)
  PYCMD = python3
endif

.PHONY: help clean html html-bg livehtml fetch-spec build-spec

help:
	@$(LBCMD) -M help "$(SOURCEDIR)" "$(BUILDDIR)" $(SPHINXOPTS)

clean:
	rm -rf $(BUILDDIR)/* $(SOURCEDIR)/api/spec_*.json

fetch-spec:
	@$(PYCMD) $(SCRIPTSDIR)/_generate_api_spec.py

# Builds use the committed spec.json and never call whatever backend listens on port 5001
build-spec:
	@API_SPEC_SKIP_FETCH=1 $(PYCMD) $(SCRIPTSDIR)/_generate_api_spec.py

html: build-spec
	@$(LBCMD) -b html "$(SOURCEDIR)" "$(BUILDDIR)" $(SPHINXOPTS)

# Bulgarian docs build — sources live in source/bg (guides symlinked from
# guides/bg, architecture.md translated by scripts/translate_gemini.py).
html-bg:
	@$(LBCMD) -b html -c "$(SOURCEDIR)" "$(SOURCEDIR)/bg" "$(BUILDDIR)/html-bg" $(SPHINXOPTS) -D language=bg

livehtml: build-spec
	@$(LBCMD) -b html "$(SOURCEDIR)" "$(BUILDDIR)" $(SPHINXOPTS) -a -E --watch "$(SOURCEDIR)"
