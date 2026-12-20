@echo off
cd /d "%~dp0.."
python -B -m cow_blocks.server --open
if errorlevel 1 pause
