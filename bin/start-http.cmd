@echo off
rem start agent-hub MCP HTTP daemon on 127.0.0.1:18900 (hidden window)
start "agent-hub" /MIN "C:\Users\31623\.workbuddy\binaries\python\versions\3.13.12\python.exe" "E:\agent-hub\hub.py" --http 18900
