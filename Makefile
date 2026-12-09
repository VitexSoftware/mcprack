all:

.PHONY: run view sync-models e2e screenshots

# Browser tests (Selenium + Firefox + geckodriver) over a throw-away database.
e2e:
	E2E=1 .venv/bin/python -m pytest tests/e2e -v

# Screenshots for the documentation: docs/screenshots/{en,cs,sk}/*.png
# (override with SCREENSHOTS_DIR=...). Fictitious data only.
screenshots:
	E2E=1 SCREENSHOTS_DIR=$(or $(SCREENSHOTS_DIR),$(CURDIR)/docs/screenshots) \
		.venv/bin/python -m pytest tests/e2e/test_screenshots.py -v

# Environment of the local preview instance (shared by run and sync-models).
PREVIEW_ENV = SECRET_KEY=$$(openssl rand -hex 32) \
	SQLALCHEMY_DATABASE_URI=sqlite:///$(CURDIR)/instance/mcprack-preview.db \
	MCPRACK_STATE_DIR=$(CURDIR)/instance/preview/user-proxies \
	CHAT_ARTIFACT_DIR=$(CURDIR)/instance/preview/chat-artifacts \
	MFA_REQUIRED_FOR_ADMINS=false \
	RECOMMENDED_LLM_BASE_URL=$(or $(LLM_BASE_URL),http://10.11.182.105:8080/v1) \
	RECOMMENDED_LLM_MODEL=Qwen_Qwen3.5-27B-Q5_K_M.gguf

run:
	$(PREVIEW_ENV) \
	.venv/bin/python -m flask --app mcprack.app:create_app run --host 127.0.0.1 --port 18765

view:
	xdg-open http://localhost:18765

# Discover the models the LLM upstream offers (llama-server presets) and
# register them in the preview database: `make sync-models [PROVIDER=local]`.
sync-models:
	$(PREVIEW_ENV) .venv/bin/python -m flask --app mcprack.app:create_app db upgrade
	$(PREVIEW_ENV) \
	LLM_UPSTREAM_BASE_URL=$(or $(LLM_BASE_URL),http://10.11.182.105:8080/v1) \
	.venv/bin/python -m flask --app mcprack.app:create_app llm sync $(if $(PROVIDER),--provider $(PROVIDER))
