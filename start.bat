@echo off
title Qwantonomous Flattrade Fix

cd /d "C:\opt\openalgo-kotak-kotak-dev"

echo Starting Qwantonomous Flattrade Fix...
echo.

uv run app.py

echo.
echo Application stopped.
pause