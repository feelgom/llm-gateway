SHELL := /bin/sh
ROOT := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
E ?= $(CURDIR)/.omo/evidence/serverless-llm-gateway
export E
export CASE

.PHONY: bootstrap check-repo-root test-contracts test typecheck lint build synth local-up local-down

check-repo-root:
	uv run --no-project --python 3.12 python "$(ROOT)qa/check_repo_root.py"

bootstrap: check-repo-root
	node -e 'const fs=require("node:fs"); const expected=fs.readFileSync(".node-version","utf8").trim(); if (!/^24\.[0-9]+\.[0-9]+$$/.test(expected) || process.versions.node !== expected) { console.error("Expected Node " + expected + ", got " + process.versions.node); process.exit(1); }'
	uv run --no-project --python 3.12 python -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else "Python 3.12 required")'
	pnpm install --frozen-lockfile
	uv lock --project backend --check --python 3.12
	uv sync --project backend --frozen --python 3.12 --all-extras --all-groups

test-contracts:
	uv run --project backend --frozen python qa/check_contracts.py --evidence "$(E)/task-1"
	node contracts/verify.mjs --evidence "$(E)/task-1"

test: test-contracts
	uv run --project backend --frozen pytest backend/tests
	pnpm -r test

typecheck:
	uv run --project backend --frozen basedpyright --project backend
	pnpm -r typecheck

lint:
	uv run --project backend --frozen ruff check backend
	uv run --project backend --frozen ruff format --check backend
	pnpm -r lint

build:
	uv build --project backend --python backend/.venv/bin/python --no-sources --no-build-isolation
	pnpm -r build

synth:
	pnpm --filter @llm-gateway/infra synth

.PHONY: build-microvm
build-microvm:
	uv run --project backend --frozen python scripts/build_microvm.py

local-up:
	uv run --project backend --frozen python qa/local_service.py up

local-down:
	uv run --project backend --frozen python qa/local_service.py down
