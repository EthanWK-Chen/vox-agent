DOCKER ?= docker
MVN ?= mvn
NPM ?= npm
PYTHON ?= python
UV ?= $(PYTHON) -m uv
CALL_CONTROL_JAVA_HOME ?= C:/Program Files/Java/jdk-17
CALL_CONTROL_RUN = $(MVN) -f apps/call-control/pom.xml spring-boot:run
VOICE_AGENT_RUN = $(UV) run --directory apps/voice-agent voice-agent dev
DEV_ALL_RUN = $(PYTHON) infra/dev_all.py --skip-infra

.PHONY: all dev call-control voice-agent dialer-console down ps logs

all: dev
ifneq ($(and $(WSL_DISTRO_NAME),$(filter /mnt/%,$(CURDIR))),)
	pwsh.exe -NoProfile -Command '$$env:CALL_CONTROL_JAVA_HOME = "$(CALL_CONTROL_JAVA_HOME)"; $(DEV_ALL_RUN); exit $$LASTEXITCODE'
else
	$(DEV_ALL_RUN)
endif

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

dialer-console:
	$(NPM) --prefix apps/dialer-console run dev

down:
	$(DOCKER) compose down

ps:
	$(DOCKER) compose ps

logs:
	$(DOCKER) compose logs -f --tail=100
