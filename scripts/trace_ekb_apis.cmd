@echo off
cd /d "%~dp0\.."
echo Launching Passive CDP API Tracer (EKB -^> Scopus ^& Publishers)...
uv run python -m mcp_servers.research_hub.ekb.cdp_tracer
pause
