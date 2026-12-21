#!/bin/sh
set -e
python3 /app/panel.py &
PANEL_PID=$!
python3 /app/server.py &
MCP_PID=$!
trap 'kill -TERM $PANEL_PID $MCP_PID 2>/dev/null || true; wait $PANEL_PID $MCP_PID 2>/dev/null || true' TERM INT
wait -n $PANEL_PID $MCP_PID
STATUS=$?
kill -TERM $PANEL_PID $MCP_PID 2>/dev/null || true
wait $PANEL_PID $MCP_PID 2>/dev/null || true
exit $STATUS
