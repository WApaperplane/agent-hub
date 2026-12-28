@echo off
rem stop agent-hub MCP HTTP daemon (listening on 127.0.0.1:18900)
for /f "tokens=5" %%a in ('netstat -ano ^| findstr "127.0.0.1:18900" ^| findstr LISTENING') do taskkill /F /PID %%a
