@echo off
rem Opens the window that shows what each Fleex model is doing (Fleex opens it by itself when it starts).
cd /d "%~dp0"
start "Fleex - what the models are doing" python fleex_watch.py
