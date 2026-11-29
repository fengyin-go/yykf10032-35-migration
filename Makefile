.PHONY: install backend frontend migrate rollback storage-status drill test

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
	cd frontend && npm ci

backend:
	cd backend && ./run.sh

frontend:
	cd frontend && npm run dev

# ===== 可重启存储：上线迁移 / 回滚 / 状态 / 演练 =====
migrate:
	cd backend && .venv/bin/python -m app.cli migrate --db var/ops.db

rollback:
	cd backend && .venv/bin/python -m app.cli rollback --reason "make rollback"

storage-status:
	cd backend && .venv/bin/python -m app.cli status

drill:
	cd backend && .venv/bin/python scripts/c12_switch_drill.py

test:
	cd backend && .venv/bin/python -m pytest -q
