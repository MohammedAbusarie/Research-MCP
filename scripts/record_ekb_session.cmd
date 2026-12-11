@echo off
cd /d "%~dp0\.."
echo Launching EKB -^> Scopus Session Recorder...
uv run python -m mcp_servers.research_hub.ekb.session_recorder
pause
