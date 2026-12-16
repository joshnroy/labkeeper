# Convenience wrappers. Everything uses the project's own Go in .toolchain/,
# which packaging/build.sh downloads on first run.
GO_VERSION := $(shell sed -n 's/^go \([0-9.]*\)$$/\1/p' go.mod)
GOENV := GOTOOLCHAIN=local GOPATH=$(CURDIR)/.toolchain/gopath GOCACHE=$(CURDIR)/.toolchain/cache GOFLAGS=-modcacherw
GO := .toolchain/go$(GO_VERSION)/bin/go

.PHONY: build test
build:
	sh packaging/build.sh
test: build
	$(GOENV) $(GO) test ./...
