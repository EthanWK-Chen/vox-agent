DOCKER ?= docker
MVN ?= mvn
PYTHON ?= python
UV ?= $(PYTHON) -m uv
CALL_CONTROL_JAVA_HOME ?= C:/Program Files/Java/jdk-17
CALL_CONTROL_RUN = $(MVN) -f apps/call-control/pom.xml spring-boot:run
VOICE_AGENT_RUN = $(UV) run --directory apps/voice-agent voice-agent dev

.PHONY: dev call-control voice-agent down ps logs

dev:
	$(DOCKER) compose up -d --wait

call-control: dev
ifneq ($(and $(WSL_DISTRO_NAME),$(filter /mnt/%,$(CURDIR))),)
	pwsh.exe -NoProfile -Command '$$env:JAVA_HOME = "$(CALL_CONTROL_JAVA_HOME)"; $(CALL_CONTROL_RUN); exit $$LASTEXITCODE'
else
	$(CALL_CONTROL_RUN)
endif

voice-agent: dev
ifneq ($(and $(WSL_DISTRO_NAME),$(filter /mnt/%,$(CURDIR))),)
	pwsh.exe -NoProfile -Command '$(VOICE_AGENT_RUN); exit $$LASTEXITCODE'
else
	$(VOICE_AGENT_RUN)
endif

down:
	$(DOCKER) compose down

ps:
	$(DOCKER) compose ps

logs:
	$(DOCKER) compose logs -f --tail=100
