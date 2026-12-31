# WVVYPhone deployment

This repository contains the current WVVY Pro application copied from Reach Alpha on December 31, 2026. Railway project WVVYPhone has its own database, Redis, uploads volume, service credentials, and public URL.

Railway service commands and schedules are configured directly on the platform. The TOML files in this directory record the corresponding settings; they are reference files, not automatically loaded. Do not add a root railway.toml with a web start command, because Railway applies it to every service connected to this repository.

All copied workers initially have WVVY_AUTOMATION_ENABLED=false. Outbound email is disabled through OUTBOUND_EMAIL_ENABLED=false. Enable individual workers deliberately after reviewing copied queued work and schedules; Reach Alpha remains active. For email sending, explicitly enable outbound email on the appropriate services as well.

The legacy WVVYReach service preserves the source's web-server command and half-hour cron but is paused. Review and replace that legacy configuration before enabling it.

Production URL: https://web-production-dd59e.up.railway.app
