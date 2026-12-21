.PHONY: run dev test install compose-up compose-down compose-logs migrate comments
REPO ?= Tempos/kovzanka
PR ?= 44
OUT ?= pr$(PR)_comments.txt

# Run with uv
run:
	uv run uvicorn main:app --host 0.0.0.0 --port 8000
dev:
	uv run uvicorn main:app --reload --host 0.0.0.0 --port 8000
test:
	uv run pytest
install:
	uv sync

# Docker Compose commands
up:
	docker compose up --build -d
	ngrok http 8000 --url https://e4c827d2379b-4222272905025690441.ngrok-free.app
down:
	docker compose down
logs:
	docker compose logs -f

# DB
migrate:
	uv run python migrate_sqlite_to_mysql.py

# Sourcery: make comments PR=52
comments:
	@test -n "$(PR)" || (echo "Usage: make comments PR=44 [REPO=owner/repo] [OUT=file.txt]" && exit 1)
	@tmp="$$(mktemp "$${TMPDIR:-/tmp}/pr-comments.XXXXXX")"; \
	trap 'rm -f "$$tmp"' EXIT; \
	gh api --paginate "repos/$(REPO)/pulls/$(PR)/comments" \
		--jq '.[] | "[\(.id)] \(.path):\(.line // .original_line) (\(.user.login))\n\(.body)\n========================================"' \
		> "$$tmp"; \
	mv -f "$$tmp" "$(OUT)"; \
	trap - EXIT
	@echo "Saved PR #$(PR) comments to $(OUT)"R #$(PR) comments to $(OUT)" api --paginate repos/Tempos/kovzanka/pulls/44/comments --jq '.[] | "[\(.id)] \(.path):\(.line // .original_line) (\(.user.login))\n\(.body)\n========================================"' > comments.txt