.PHONY: test lint build push

IMAGE ?= ghcr.io/s1lentssh/jpkit-sync:latest

test:
	uv run pytest

lint:
	uv run ruff format --check src tests && uv run ruff check src tests && uv run basedpyright src tests

build:
	docker build -t $(IMAGE) .

push:
	docker push $(IMAGE)
