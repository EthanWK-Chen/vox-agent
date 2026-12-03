DOCKER ?= docker

.PHONY: dev down ps logs

dev:
	$(DOCKER) compose up -d --wait

down:
	$(DOCKER) compose down

ps:
	$(DOCKER) compose ps

logs:
	$(DOCKER) compose logs -f --tail=100
