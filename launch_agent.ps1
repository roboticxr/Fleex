# Checks that everything the agent needs is installed, then starts the web UI.
# Keep this file next to server.py, index.html and qwen_agent.py.

Set-Location -Path $PSScriptRoot
$fatal = $false

function Write-Check($ok, $name, $hint) {
    if ($ok) { Write-Host ("  [ OK ]  " + $name) -ForegroundColor Green }
    else     { Write-Host ("  [MISS]  " + $name + "   ->  " + $hint) -ForegroundColor Yellow }
}

$coreFile = Join-Path $PSScriptRoot "fleex_core.py"
$verLine = if (Test-Path $coreFile) { Select-String -Path $coreFile -Pattern '^VERSION\s*=\s*"([^"]+)"' } else { $null }
$version = if ($verLine) { $verLine.Matches[0].Groups[1].Value } else { "unknown (fleex_core.py not found)" }
Write-Host "`n  Fleex $version" -ForegroundColor Magenta
Write-Host "`nChecking your setup..." -ForegroundColor Cyan

# --- Python ---
$hasPython = [bool](Get-Command python -ErrorAction SilentlyContinue)
Write-Check $hasPython "Python" "install from python.org and tick 'Add python.exe to PATH'"
if (-not $hasPython) { Read-Host "`nPython is required. Press Enter to close"; exit 1 }

# --- Project files ---
foreach ($f in "server.py", "index.html", "qwen_agent.py", "fleex_core.py") {
    $ok = Test-Path (Join-Path $PSScriptRoot $f)
    Write-Check $ok "File: $f" "put it in the same folder as this script (or restore it from patch_backups)"
    if (-not $ok) { $fatal = $true }
}
$partFiles = @(Get-ChildItem (Join-Path $PSScriptRoot "parts") -Filter "*.py" -ErrorAction SilentlyContinue)
Write-Check ($partFiles.Count -gt 0) ("Folder: parts (" + $partFiles.Count + " program files)") "the parts folder holds the server's program; restore it from patch_backups"
if ($partFiles.Count -eq 0) { $fatal = $true }
# Feature modules: Fleex still starts without one, but that feature is OFF, so say so clearly instead of quietly
$features = [ordered]@{
    "fleex_task.py"  = "the task engine (short project requests: plan, coder, checks)"
    "fleex_site.py"  = "website checks in a real browser"
    "fleex_legal.py" = "legal and fair-design checks"
    "fleex_watch.py" = "the models window and model_calls log"
}
foreach ($f in $features.Keys) {
    $ok = Test-Path (Join-Path $PSScriptRoot $f)
    Write-Check $ok "Module: $f" ("missing, so " + $features[$f] + " will be OFF; restore it from patch_backups")
}
# A module with a syntax error is skipped at start-up just like a missing one: check them all now
$mods = @("server.py", "qwen_agent.py", "fleex_core.py") + @($features.Keys) | Where-Object { Test-Path (Join-Path $PSScriptRoot $_) }
$broken = @()
foreach ($m in $mods) {
    $err = (python -m py_compile (Join-Path $PSScriptRoot $m) 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) { $broken += ($m + ": " + (($err -split "`n") | Select-Object -Last 2) -join " ") }
}
if ($partFiles.Count -gt 0) {      # all the parts in one go
    $err = (python -m py_compile @($partFiles | ForEach-Object { $_.FullName }) 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) { $broken += ("parts: " + (($err -split "`n") | Select-Object -Last 2) -join " ") }
}
if ($broken.Count -gt 0) {
    foreach ($b in $broken) { Write-Host ("  [BROKEN] " + $b) -ForegroundColor Red }
    Write-Host "  A program file has a syntax error (a half-applied patch?). Restore it from patch_backups." -ForegroundColor Red
    $fatal = $true
} else {
    Write-Check $true "Program files: no syntax errors" ""
}

# --- Python packages (import name = pip name) ---
$pkgs = [ordered]@{
    fastapi = "fastapi"; uvicorn = "uvicorn"; langchain = "langchain"; langchain_ollama = "langchain-ollama"
    langgraph = "langgraph"; ollama = "ollama"; docx = "python-docx"; openpyxl = "openpyxl"
    reportlab = "reportlab"; pypdf = "pypdf"; ddgs = "ddgs"; PIL = "pillow"; numpy = "numpy"; pymupdf = "pymupdf"; pptx = "python-pptx"
}
function Get-InstalledPackages {
    $code = "import importlib.util as u,sys; print(','.join(n for n in sys.argv[1].split(',') if u.find_spec(n)))"
    return (python -c $code ($pkgs.Keys -join ",")) -split ","
}
$have = Get-InstalledPackages
$missing = @($pkgs.Keys | Where-Object { $have -notcontains $_ } | ForEach-Object { $pkgs[$_] })
foreach ($k in $pkgs.Keys) { Write-Check ($have -contains $k) ("Python package: " + $pkgs[$k]) ("pip install " + $pkgs[$k]) }

if ($missing.Count -gt 0) {
    $answer = Read-Host "`nInstall the missing packages now? [Y/n]"
    if ($answer -notmatch '^[nN]') {
        python -m pip install $missing
        $have = Get-InstalledPackages
        $missing = @($pkgs.Keys | Where-Object { $have -notcontains $_ } | ForEach-Object { $pkgs[$_] })
    }
    if ($missing.Count -gt 0) { $fatal = $true; Write-Host ("  Still missing: " + ($missing -join ", ")) -ForegroundColor Red }
}
# Website checks (optional): Playwright drives Microsoft Edge, which Windows already has
python -c "import playwright" 2>$null
Write-Check ($LASTEXITCODE -eq 0) "Python package: playwright (website checks, optional)" "pip install playwright   (it uses Microsoft Edge, nothing else to download)"

# --- External tools ---
Write-Host ""
$tools = @(
    @{ n = "Ollama (CLI)"; c = "ollama";  hint = "winget install Ollama.Ollama" },
    @{ n = "FFmpeg (video conversion)"; c = "ffmpeg"; hint = "winget install Gyan.FFmpeg" },
    @{ n = "ImageMagick (picture editing, gallery)"; c = "magick"; hint = "winget install ImageMagick.ImageMagick" },
    @{ n = "LibreOffice (document conversion)"; c = "soffice"; hint = "winget install TheDocumentFoundation.LibreOffice";
       alt = "C:\Program Files\LibreOffice\program\soffice.exe" }
)
foreach ($t in $tools) {
    $ok = [bool](Get-Command $t.c -ErrorAction SilentlyContinue)
    if (-not $ok -and $t.alt) { $ok = Test-Path $t.alt }
    Write-Check $ok $t.n ($t.hint + "  (then open a NEW terminal)")
}

# --- Ollama server + model ---
function Get-OllamaTags { try { Invoke-RestMethod "http://localhost:11434/api/tags" -TimeoutSec 3 } catch { $null } }
$tags = Get-OllamaTags
if (-not $tags -and (Get-Command ollama -ErrorAction SilentlyContinue)) {
    Write-Host "  Starting Ollama..." -ForegroundColor Yellow
    $env:OLLAMA_GPU_OVERHEAD = "2147483648"   # 2026-11-15: keep 2 GB of video memory free for Discord, streams and Windows
    Start-Process -FilePath "ollama" -ArgumentList "serve" -WindowStyle Hidden
    for ($i = 0; $i -lt 30 -and -not $tags; $i++) { Start-Sleep -Seconds 1; $tags = Get-OllamaTags }  # wait up to 30 s
}
Write-Check ($null -ne $tags) "Ollama server (localhost:11434)" "open the Ollama app, then run this again"

# --- Models: every model Fleex uses is found and checked automatically ---
function Get-Setting($file, $name) {
    $paths = @(Join-Path $PSScriptRoot $file)
    if ($file -eq "server.py") { $paths = @(Join-Path $PSScriptRoot "parts\*.py") }     # Fleex 2: the server's settings are in its parts
    $m = Select-String -Path $paths -Pattern ("^" + $name + '\s*=\s*"([^"]+)"') -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($m) { $m.Matches[0].Groups[1].Value } else { $null }
}
function Test-Model($name) {
    [bool]($tags -and ($tags.models | Where-Object { $_.name -eq $name -or $_.name -eq "$name`:latest" }))
}

$installedNames = @($tags.models | ForEach-Object { $_.name })
$main = Get-Setting "qwen_agent.py" "MODEL_NAME"
$dataFile = Join-Path $PSScriptRoot "agent_data.json"
if (Test-Path $dataFile) {   # a default picked in the Cookbook overrides the file setting
    try { $picked = (Get-Content $dataFile -Raw | ConvertFrom-Json).settings.default_model; if ($picked) { $main = $picked } } catch {}
}
$plan  = Get-Setting "server.py" "PLAN_MODEL"    # absent when set to None
$coder = Get-Setting "server.py" "CODER_MODEL"   # absent = auto-pick any installed "coder" model

if ($main) {
    $mainOk = Test-Model $main
    Write-Check $mainOk "Main chat model: $main" "ollama pull $main   (or pick another one in the Cookbook)"
    if ($mainOk) {
        try {
            $info = Invoke-RestMethod "http://localhost:11434/api/show" -Method Post -Body (@{ model = $main } | ConvertTo-Json) -ContentType "application/json" -TimeoutSec 5
            if ($info.capabilities) { Write-Check ($info.capabilities -contains "tools") "Main model supports tool calling" "Fleex needs tools: choose a model tagged 'tools' in the Cookbook" }
        } catch {}
    }
}
if ($plan) { Write-Check (Test-Model $plan) "Research planner: $plan (optional)" "ollama pull $plan   (or set PLAN_MODEL = None in server.py)" }
if ($coder) {
    Write-Check (Test-Model $coder) "Coding model: $coder (optional)" "ollama pull $coder"
} else {
    $coders = @($installedNames | Where-Object { $_ -match "coder" })
    $label = "Coding model (optional, picked automatically)"
    if ($coders.Count -gt 0) { $label += ": " + ($coders -join ", ") }
    Write-Check ($coders.Count -gt 0) $label "pull a coder model in the Cookbook"
}
# Reviewer (optional): second look after code changes, and the Second opinion button.
$review = Get-Setting "server.py" "SECOND_LOOK_MODEL"
if ($review) { Write-Check (Test-Model $review) "Reviewer: $review (optional)" "ollama pull $review   (or set SECOND_LOOK_MODEL = None in server.py)" }
# Meaning search (optional): bge-m3 embeddings for look_up, memory selection and Deep tidy.
$emb = Get-Setting "server.py" "EMBED_MODEL"
if ($emb) { Write-Check (Test-Model $emb) "Embedding model for meaning search: $emb (optional)" "ollama pull $emb   (set OLLAMA_MAX_LOADED_MODELS to 2 so it stays loaded next to your main model)" }

# Image creation (optional): stable-diffusion.cpp (Vulkan build) and the three Z-Image-Turbo files.
$sd = Get-Setting "server.py" "SD_DIR"
if ($sd) {
    $exe = @("sd-cli.exe", "sd.exe") | ForEach-Object { Join-Path $sd "bin\$_" } | Where-Object { Test-Path $_ } | Select-Object -First 1
    Write-Check ([bool]$exe) "Image program (stable-diffusion.cpp, optional)" "put the win-vulkan-x64 build in $sd\bin"
    foreach ($key in "SD_DIFFUSION", "SD_LLM", "SD_VAE") {
        $file = Get-Setting "server.py" $key
        if ($file) { Write-Check (Test-Path (Join-Path $sd "models\$file")) "Image model file: $file" "download it into $sd\models" }
    }
    $qwen = Get-Setting "server.py" "QWEN_SUBDIR"   # Qwen-Image 2.1 (optional second picture model)
    if ($qwen) {
        foreach ($key in "QWEN_DIFFUSION", "QWEN_LLM", "QWEN_VISION", "QWEN_VAE") {
            $file = Get-Setting "server.py" $key
            if ($file) { Write-Check (Test-Path (Join-Path $sd "models\$qwen\$file")) "Qwen-Image file (optional): $file" "download it into $sd\models\$qwen" }
        }
    }
}

# Vision: any installed model that can read images (the main model counts).
$vision = @()
foreach ($m in $installedNames) {
    try {
        $caps = (Invoke-RestMethod "http://localhost:11434/api/show" -Method Post -Body (@{ model = $m } | ConvertTo-Json) -ContentType "application/json" -TimeoutSec 5).capabilities
        if ($caps -contains "vision") { $vision += $m }
    } catch {}
}
$visionLabel = "Vision model for images (optional)"
if ($vision.Count -gt 0) { $visionLabel += ": " + ($vision -join ", ") }
Write-Check ($vision.Count -gt 0) $visionLabel "ollama pull qwen3-vl:8b   (or use the Cookbook)"

# Video notes (optional): the speech-to-text package, its model files, and ffprobe (reads the video length).
python -c "import faster_whisper" 2>$null
$whisperPkg = ($LASTEXITCODE -eq 0)
Write-Check $whisperPkg "faster-whisper (video notes, optional)" "pip install faster-whisper"
if ($whisperPkg) {
    $size = Get-Setting "server.py" "WHISPER_SIZE"; if (-not $size) { $size = "small" }
    $hub = if ($env:HF_HUB_CACHE) { $env:HF_HUB_CACHE } elseif ($env:HF_HOME) { Join-Path $env:HF_HOME "hub" } else { Join-Path $env:USERPROFILE ".cache\huggingface\hub" }
    $haveModel = Test-Path (Join-Path $hub "models--Systran--faster-whisper-$size")
    Write-Check $haveModel "Whisper model '$size' downloaded" "it downloads by itself on your first video (about 0.5 GB for small), or run: python -c `"from faster_whisper import WhisperModel; WhisperModel('$size')`""
}
Write-Check ([bool](Get-Command ffprobe -ErrorAction SilentlyContinue)) "ffprobe (comes with FFmpeg)" "winget install Gyan.FFmpeg   (then open a NEW terminal)"
if ($tags) {
    $list = ($tags.models | ForEach-Object { "{0} ({1:N1} GB)" -f $_.name, ($_.size / 1GB) }) -join ", "
    Write-Host ("  Installed models: " + $list) -ForegroundColor DarkGray
}

# --- Go ---
if ($fatal) {
    Write-Host "`nFix the red items above, then run this again." -ForegroundColor Red
    Read-Host "Press Enter to close"; exit 1
}
Write-Host "`nStarting the agent web UI at http://127.0.0.1:8010  (Ctrl+C to stop)" -ForegroundColor Green
python -W ignore server.py
