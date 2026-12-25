# GeekForge Hub Windows 部署脚本：只上传安装所需文件，不执行板端安装。
param(
    [string]$SshTarget = "geekforge@192.168.31.45",
    [string]$RemoteDir = "/home/geekforge/GeekForge_Bridge"
)

$ErrorActionPreference = "Stop"
# Robocopy 的 0~7 都是成功状态，统一在下面手动检查退出码。
$PSNativeCommandUseErrorActionPreference = $false

# ==================== 上传配置 ====================

$uploadDirs = @("gf_agent", "gf_client", "gf_console", "configs", "deploy")
$uploadFiles = @("pyproject.toml", "README.md")
$excludedDirs = @(
    ".venv", "venv", ".git", ".vscode", "__pycache__",
    "build", "dist", "*.egg-info", ".pytest_cache", ".mypy_cache", ".ruff_cache"
)
$excludedFiles = @("*.pyc", "*.pyo")

$projectDir = $PSScriptRoot
$RemoteDir = $RemoteDir.TrimEnd("/")

# 限制为常见 SSH 地址和 Linux 绝对路径，避免远端命令引用歧义。
if ($SshTarget -notmatch '^[A-Za-z0-9_][A-Za-z0-9_.@-]*$') {
    throw "SSH 地址格式无效：$SshTarget"
}
if ($RemoteDir -notmatch '^/[A-Za-z0-9_./-]+$') {
    throw "远程目录必须是非根目录的 Linux 绝对路径，且不能含空格：$RemoteDir"
}

foreach ($dir in $uploadDirs) {
    if (-not (Test-Path -LiteralPath (Join-Path $projectDir $dir) -PathType Container)) {
        throw "缺少部署目录：$dir"
    }
}
foreach ($file in $uploadFiles) {
    if (-not (Test-Path -LiteralPath (Join-Path $projectDir $file) -PathType Leaf)) {
        throw "缺少部署文件：$file"
    }
}

# ==================== 检查连接 ====================

Write-Host "[1/3] 检查 SSH 并创建远程目录：$SshTarget`:$RemoteDir"
& ssh -o ConnectTimeout=10 $SshTarget "mkdir -p -- '$RemoteDir'"
if ($LASTEXITCODE -ne 0) {
    throw "SSH 连接或远程目录创建失败。"
}

# ==================== 准备并上传文件 ====================

# 临时目录放在工程所在磁盘，不占用 C 盘默认 TEMP 空间。
$stagingDir = Join-Path $projectDir (".deploy-upload-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $stagingDir | Out-Null

try {
    Write-Host "[2/3] 准备部署文件，排除虚拟环境及缓存。"
    foreach ($dir in $uploadDirs) {
        $sourceDir = Join-Path $projectDir $dir
        $targetDir = Join-Path $stagingDir $dir
        & robocopy $sourceDir $targetDir /E /XJ /R:1 /W:1 /NFL /NDL /NJH /NJS /NP `
            /XD @excludedDirs /XF @excludedFiles
        if ($LASTEXITCODE -ge 8) {
            throw "准备目录失败：$dir"
        }
    }
    foreach ($file in $uploadFiles) {
        Copy-Item -LiteralPath (Join-Path $projectDir $file) -Destination $stagingDir
    }

    Write-Host "[3/3] 上传至 $SshTarget`:$RemoteDir"
    $uploadItems = $uploadDirs + $uploadFiles
    Push-Location -LiteralPath $stagingDir
    try {
        & scp -r @uploadItems "${SshTarget}:${RemoteDir}/"
        if ($LASTEXITCODE -ne 0) {
            throw "SCP 上传失败，板端可能已经收到部分文件。请勿继续安装。"
        }
    }
    finally {
        Pop-Location
    }
}
finally {
    # 只删除本次脚本创建的临时目录，不删除工程或板端文件。
    Remove-Item -LiteralPath $stagingDir -Recurse -Force
}

Write-Host "上传完成。未执行安装，板端已有配置未被主动删除。" -ForegroundColor Green
Write-Host "请登录板端并执行："
Write-Host "cd '$RemoteDir'"
Write-Host "sudo bash deploy/install.sh"
