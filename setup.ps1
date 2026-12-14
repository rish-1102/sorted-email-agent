# One-time setup on Windows. Run from the project folder in PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1
$ErrorActionPreference = "Stop"

Write-Host "1/5 Creating virtual environment (.venv)..."
if (-not (Test-Path ".venv")) { python -m venv .venv }

Write-Host "2/5 Installing packages..."
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt

Write-Host "3/5 Installing the project itself (so 'python -m email_agent' works anywhere)..."
& .\.venv\Scripts\python.exe -m pip install -e .

Write-Host "4/5 Creating .env (only if it does not exist)..."
if (-not (Test-Path ".env")) {
    Copy-Item .env.example .env
    Write-Host "   -> .env created. Open it and fill in LLM_API_KEY, IMAP_USER, IMAP_PASSWORD, OWNER_NAME."
} else {
    Write-Host "   -> .env already exists, left unchanged."
}

Write-Host "5/5 Creating sample emails and running offline tests..."
& .\.venv\Scripts\python.exe samples\make_samples.py
& .\.venv\Scripts\python.exe -m pytest -q

Write-Host ""
Write-Host "Done. In VS Code: Ctrl+Shift+P -> 'Python: Select Interpreter' -> pick .venv"
