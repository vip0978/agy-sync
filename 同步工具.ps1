#requires -Version 5.1
<#
.SYNOPSIS
    Antigravity 双机全量对齐同步工具（Windows PowerShell 5.1 交互入口）
.DESCRIPTION
    提供中文交互式配置向导、一键双向对齐、Google Drive 云端接入（桌面版 / rclone），
    以及「开机静默常驻、退出 Antigravity 自动同步」守护安装与管理。
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

try {
    [Console]::InputEncoding = [System.Text.Encoding]::UTF8
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} catch {
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PyScript = Join-Path $ScriptDir "agy_sync.py"
$ConfigPath = Join-Path $ScriptDir "sync_config.json"
$LogPath = Join-Path $ScriptDir "watcher.log"
$StartupDir = [Environment]::GetFolderPath("Startup")
$ShortcutPath = Join-Path $StartupDir "Antigravity自动同步守护.lnk"

function Clean-InputText {
    param([string]$Text)
    if ($null -eq $Text) { return "" }
    $s = $Text.Trim()
    if ($s.Length -ge 2) {
        if (($s.StartsWith('"') -and $s.EndsWith('"')) -or ($s.StartsWith("'") -and $s.EndsWith("'"))) {
            $s = $s.Substring(1, $s.Length - 2).Trim()
        }
    }
    return $s
}

function Prompt-WithDefault {
    param(
        [string]$Label,
        [string]$DefaultValue = "",
        [switch]$IsSensitive
    )
    if ($IsSensitive -and -not [string]::IsNullOrEmpty($DefaultValue)) {
        $hint = "已设置（直接回车保留）"
    } elseif (-not [string]::IsNullOrEmpty($DefaultValue)) {
        $hint = $DefaultValue
    } else {
        $hint = "留空"
    }
    $raw = Read-Host "$Label [$hint]"
    $cleaned = Clean-InputText $raw
    if ([string]::IsNullOrEmpty($cleaned)) {
        return $DefaultValue
    }
    return $cleaned
}

function Prompt-YesNo {
    param(
        [string]$Label,
        [bool]$DefaultYes = $true
    )
    $hint = if ($DefaultYes) { "Y/n" } else { "y/N" }
    $raw = Clean-InputText (Read-Host "$Label [$hint]")
    if ([string]::IsNullOrEmpty($raw)) {
        return $DefaultYes
    }
    $lower = $raw.ToLower()
    if ($lower -eq "y" -or $lower -eq "yes" -or $lower -eq "是" -or $lower -eq "1") {
        return $true
    }
    if ($lower -eq "n" -or $lower -eq "no" -or $lower -eq "否" -or $lower -eq "0") {
        return $false
    }
    return $DefaultYes
}

function Find-PythonExe {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($null -ne $cmd) {
        return $cmd.Source
    }
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($null -ne $pyCmd) {
        return $pyCmd.Source
    }
    return $null
}

function Find-PythonwExe {
    param([string]$PythonExe)
    if (-not [string]::IsNullOrEmpty($PythonExe)) {
        $dir = Split-Path -Parent $PythonExe
        $cand = Join-Path $dir "pythonw.exe"
        if (Test-Path -LiteralPath $cand) {
            return $cand
        }
    }
    $cmd = Get-Command pythonw -ErrorAction SilentlyContinue
    if ($null -ne $cmd) {
        return $cmd.Source
    }
    return $null
}

function Tighten-FileAcl {
    param([string]$FilePath)
    if (-not (Test-Path -LiteralPath $FilePath)) { return }
    $user = $env:USERNAME
    $domain = $env:USERDOMAIN
    $principal = if (-not [string]::IsNullOrEmpty($domain)) { "$domain\$user" } else { $user }
    try {
        $null = & icacls $FilePath /inheritance:r /grant:r "${principal}:F" 2>&1
    } catch {
    }
}

function Load-ConfigObject {
    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        return $null
    }
    try {
        $raw = [System.IO.File]::ReadAllText($ConfigPath, [System.Text.Encoding]::UTF8)
        return ($raw | ConvertFrom-Json)
    } catch {
        Write-Host "提示：现有配置文件解析失败，将重新进入配置向导。" -ForegroundColor Yellow
        return $null
    }
}

function Save-ConfigObject {
    param([hashtable]$ConfigHash)
    $parent = Split-Path -Parent $ConfigPath
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $json = $ConfigHash | ConvertTo-Json -Depth 10
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($ConfigPath, $json, $utf8NoBom)
    Tighten-FileAcl -FilePath $ConfigPath
}

function Detect-DefaultGDriveBox {
    $candidates = @(
        "G:\我的云端硬盘\AGY_Sync_Box",
        "G:\My Drive\AGY_Sync_Box"
    )
    foreach ($c in $candidates) {
        $root = Split-Path -Parent $c
        if (Test-Path -LiteralPath $root) {
            return $c
        }
    }
    return (Join-Path (Split-Path -Parent $ScriptDir) "AGY_Sync_Box")
}

function Run-ConfigWizard {
    $existing = Load-ConfigObject
    Write-Host ""
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host "  Antigravity 双机同步 — 配置向导" -ForegroundColor Cyan
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host "直接回车可保留方括号中的默认值；路径会自动去除首尾引号。" -ForegroundColor DarkGray
    Write-Host ""

    $defMachine = if ($null -ne $existing -and $existing.machine_id) { [string]$existing.machine_id } else { $env:COMPUTERNAME }
    $machineId = Prompt-WithDefault -Label "1. 本机名称（建议如 PC_HOME / PC_WORK）" -DefaultValue $defMachine

    Write-Host ""
    Write-Host "2. 选择同步中转方式："
    Write-Host "   [1] Google Drive 桌面版 / 本地同步文件夹（推荐，免配置令牌）"
    Write-Host "   [2] rclone 直连 Google Drive（免装 Google Drive 桌面版）"
    Write-Host "   [3] 纯本地 / 手机中转盒文件夹（Syncthing / LocalSend / USB）"
    $defMode = "1"
    if ($null -ne $existing -and $existing.cloud_backend -eq "rclone") {
        $defMode = "2"
    }
    $modeChoice = Prompt-WithDefault -Label "请输入选项编号 (1/2/3)" -DefaultValue $defMode
    $cloudBackend = if ($modeChoice -eq "2") { "rclone" } else { "local_folder" }

    $defBox = if ($null -ne $existing -and $existing.sync_box) { [string]$existing.sync_box } else { Detect-DefaultGDriveBox }
    $boxLabel = if ($cloudBackend -eq "rclone") { "3. 本地临时中转盒目录（供 rclone 上下行缓存）" } else { "3. 中转盒目录路径（Google Drive 盘目录或本地目录）" }
    $syncBox = Prompt-WithDefault -Label $boxLabel -DefaultValue $defBox

    $rcloneRemote = ""
    if ($cloudBackend -eq "rclone") {
        $defRemote = if ($null -ne $existing -and $existing.rclone_remote) { [string]$existing.rclone_remote } else { "gdrive:AGY_Sync_Box" }
        $rcloneRemote = Prompt-WithDefault -Label "4. rclone 远程路径（例如 gdrive:AGY_Sync_Box）" -DefaultValue $defRemote
        $rcloneCmd = Get-Command rclone -ErrorAction SilentlyContinue
        if ($null -eq $rcloneCmd) {
            Write-Host ""
            Write-Host "提示：当前未在 PATH 中检测到 rclone。" -ForegroundColor Yellow
            Write-Host "请先在 PowerShell 执行：winget install Rclone.Rclone" -ForegroundColor Yellow
            Write-Host "然后运行 rclone config 添加名为 gdrive 的 Google Drive 远程配置。" -ForegroundColor Yellow
            Write-Host ""
        } else {
            Write-Host "已检测到 rclone：$($rcloneCmd.Source)" -ForegroundColor Green
        }
    }

    $defProj = if ($null -ne $existing -and $existing.project_root) { [string]$existing.project_root } else { Split-Path -Parent $ScriptDir }
    $projectRoot = Prompt-WithDefault -Label "5. 本机项目根目录（如 E:\antigravity）" -DefaultValue $defProj

    # 路径映射
    $mappings = @{}
    if ($null -ne $existing -and $null -ne $existing.path_mappings) {
        foreach ($prop in $existing.path_mappings.PSObject.Properties) {
            $mappings[[string]$prop.Name] = [string]$prop.Value
        }
    }
    Write-Host ""
    Write-Host "6. 对端电脑项目路径映射（用于把历史对话里的旧路径自动重写为本机路径）"
    if ($mappings.Count -gt 0) {
        Write-Host "   当前已有映射：" -ForegroundColor DarkGray
        foreach ($k in $mappings.Keys) {
            Write-Host "   - $k  -->  $($mappings[$k])" -ForegroundColor DarkGray
        }
        $clearMap = Prompt-YesNo -Label "是否清空现有映射重新输入" -DefaultYes $false
        if ($clearMap) { $mappings = @{} }
    }
    while ($true) {
        $srcMap = Clean-InputText (Read-Host "   输入另一台电脑的项目路径（直接回车结束添加）")
        if ([string]::IsNullOrEmpty($srcMap)) { break }
        $dstMap = Prompt-WithDefault -Label "   对应本机的项目路径" -DefaultValue $projectRoot
        if (-not [string]::IsNullOrEmpty($dstMap)) {
            $mappings[$srcMap] = $dstMap
            Write-Host "   已添加：$srcMap --> $dstMap" -ForegroundColor Green
        }
    }

    Write-Host ""
    Write-Host "7. 同步内容开关："
    $defConv = if ($null -ne $existing -and $null -ne $existing.PSObject.Properties["sync_conversations"]) { [bool]$existing.sync_conversations } else { $true }
    $defDel = if ($null -ne $existing -and $null -ne $existing.PSObject.Properties["sync_deletions"]) { [bool]$existing.sync_deletions } else { $true }
    $defCfg = if ($null -ne $existing -and $null -ne $existing.PSObject.Properties["sync_config"]) { [bool]$existing.sync_config } else { $true }
    $defSens = if ($null -ne $existing -and $null -ne $existing.PSObject.Properties["sync_sensitive_config"]) { [bool]$existing.sync_sensitive_config } else { $false }
    $defProjSync = if ($null -ne $existing -and $null -ne $existing.PSObject.Properties["sync_projects"]) { [bool]$existing.sync_projects } else { $true }

    $syncConversations = Prompt-YesNo -Label "   同步 Antigravity 历史对话与索引" -DefaultYes $defConv
    $syncDeletions = Prompt-YesNo -Label "   同步删除操作（本机删除的对话同步在云端与对端删除）" -DefaultYes $defDel
    $syncConfig = Prompt-YesNo -Label "   同步全局 Skills / Rules / hooks.json" -DefaultYes $defCfg
    $syncSensitive = Prompt-YesNo -Label "   同步敏感配置（mcp_config.json / config.json，可能含 API 密钥）" -DefaultYes $defSens
    $syncProjects = Prompt-YesNo -Label "   同步项目代码（自动排除 .venv / node_modules / dist 等）" -DefaultYes $defProjSync

    $cfgHash = @{
        machine_id            = $machineId
        cloud_backend         = $cloudBackend
        sync_box              = $syncBox
        rclone_remote         = $rcloneRemote
        rclone_bin            = "rclone"
        agy_data_dir          = (Join-Path $env:USERPROFILE ".gemini\antigravity")
        agy_config_dir        = (Join-Path $env:USERPROFILE ".gemini\config")
        backup_root           = (Join-Path $env:USERPROFILE ".gemini\antigravity_backups")
        project_root          = $projectRoot
        path_mappings         = $mappings
        sync_conversations    = $syncConversations
        sync_deletions        = $syncDeletions
        sync_config           = $syncConfig
        sync_sensitive_config = $syncSensitive
        sync_projects         = $syncProjects
        watch_interval_sec    = 3.0
        settle_delay_sec      = 4.0
        sync_on_watch_start   = $true
        notify_on_sync        = $true
    }

    if (-not (Test-Path -LiteralPath $syncBox)) {
        try {
            New-Item -ItemType Directory -Path $syncBox -Force | Out-Null
            Write-Host "已自动创建中转盒目录：$syncBox" -ForegroundColor Green
        } catch {
            Write-Host "警告：无法自动创建目录 $syncBox ：$($_.Exception.Message)" -ForegroundColor Yellow
        }
    }

    Save-ConfigObject -ConfigHash $cfgHash
    Write-Host ""
    Write-Host "配置已保存（UTF-8 无 BOM 并已收紧权限）：$ConfigPath" -ForegroundColor Green

    $pyExe = Find-PythonExe
    if ($null -eq $pyExe) {
        Write-Host "警告：未检测到 Python 3，请先安装 Python 3.10+ 并加入 PATH。" -ForegroundColor Red
    } else {
        $ver = & $pyExe --version 2>&1
        Write-Host "校验通过：$ver" -ForegroundColor Green
    }
}

function Invoke-PyCommand {
    param([string[]]$PyArgs)
    $pyExe = Find-PythonExe
    if ($null -eq $pyExe) {
        Write-Host "[错误] 未找到 python 或 py 命令，请先安装 Python 3.10+。" -ForegroundColor Red
        return
    }
    $fullArgs = @("-u", $PyScript, "--config", $ConfigPath) + $PyArgs
    Write-Host "[执行中] 正在运行 agy_sync $($PyArgs -join ' ') ..." -ForegroundColor Cyan
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $pyExe @fullArgs
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevPref
    }
    if ($code -ne 0) {
        Write-Host "[提示] 操作未完成（退出码=$code），请查看上方错误信息。" -ForegroundColor Yellow
    } else {
        Write-Host "[完成] 操作已结束。" -ForegroundColor Green
    }
}

function Get-WatcherLockPath {
    return (Join-Path $env:USERPROFILE ".gemini\agy_sync_watcher.lock")
}

function Stop-RunningWatcher {
    $lockPath = Get-WatcherLockPath
    if (-not (Test-Path -LiteralPath $lockPath)) {
        return $false
    }
    $pidText = Clean-InputText (Get-Content -LiteralPath $lockPath -Raw -ErrorAction SilentlyContinue)
    $wpid = 0
    if ([int]::TryParse($pidText, [ref]$wpid) -and $wpid -gt 0) {
        $proc = Get-Process -Id $wpid -ErrorAction SilentlyContinue
        if ($null -ne $proc) {
            if ($proc.ProcessName -like "python*") {
                Stop-Process -Id $wpid -Force -ErrorAction SilentlyContinue
                Start-Sleep -Milliseconds 300
                Write-Host "已停止运行中的守护进程（PID=$wpid）。" -ForegroundColor Green
            }
        }
    }
    Remove-Item -LiteralPath $lockPath -Force -ErrorAction SilentlyContinue
    return $true
}

function Manage-AutoStartWatcher {
    Write-Host ""
    Write-Host "--- 开机静默自动同步守护 ---" -ForegroundColor Cyan
    $installed = Test-Path -LiteralPath $ShortcutPath
    if ($installed) {
        Write-Host "当前状态：已安装开机自启（$ShortcutPath）" -ForegroundColor Green
        Write-Host "  [1] 重新安装 / 立即在后台启动"
        Write-Host "  [2] 取消开机自启并停止当前守护"
        Write-Host "  [0] 返回"
        $sub = Clean-InputText (Read-Host "请选择")
        if ($sub -eq "2") {
            $null = Stop-RunningWatcher
            Remove-Item -LiteralPath $ShortcutPath -Force -ErrorAction SilentlyContinue
            Write-Host "已取消开机自启并移除快捷方式。" -ForegroundColor Green
            return
        }
        if ($sub -ne "1") {
            return
        }
    }

    $pyExe = Find-PythonExe
    if ($null -eq $pyExe) {
        Write-Host "[错误] 未找到 Python，无法安装自动守护。" -ForegroundColor Red
        return
    }
    $pywExe = Find-PythonwExe -PythonExe $pyExe
    $targetExe = if ($null -ne $pywExe) { $pywExe } else { $pyExe }
    if ($null -eq $pywExe) {
        Write-Host "提示：未找到 pythonw.exe，将退回 python.exe（可能会显示最小化控制台窗口）。" -ForegroundColor Yellow
    }

    $wsh = New-Object -ComObject WScript.Shell
    $shortcut = $wsh.CreateShortcut($ShortcutPath)
    $shortcut.TargetPath = $targetExe
    $shortcut.Arguments = """$PyScript"" watch --config ""$ConfigPath"""
    $shortcut.WorkingDirectory = $ScriptDir
    $shortcut.WindowStyle = 7
    $shortcut.Description = "Antigravity 关闭时自动同步云端与本地数据库"
    $shortcut.Save()

    Write-Host "已安装开机静默自启快捷方式：$ShortcutPath" -ForegroundColor Green
    $startNow = Prompt-YesNo -Label "是否现在立即在后台启动守护进程" -DefaultYes $true
    if ($startNow) {
        $null = Stop-RunningWatcher
        Start-Process -FilePath $targetExe -ArgumentList @("""$PyScript""", "watch", "--config", """$ConfigPath""") -WorkingDirectory $ScriptDir -WindowStyle Hidden
        Start-Sleep -Milliseconds 600
        Write-Host "守护进程已在后台启动。日志位置：$LogPath" -ForegroundColor Green
    }
}

function Show-StatusAndLogs {
    Write-Host ""
    Invoke-PyCommand -PyArgs @("status")
    Write-Host ""
    if (Test-Path -LiteralPath $LogPath) {
        Write-Host "--- 最近 15 条守护日志（$LogPath）---" -ForegroundColor Cyan
        Get-Content -LiteralPath $LogPath -Tail 15 -Encoding UTF8
    } else {
        Write-Host "守护日志尚未生成（启动过一次守护后会出现）。" -ForegroundColor DarkGray
    }
}

function Invoke-RestoreMenu {
    $backupRoot = Join-Path $env:USERPROFILE ".gemini\antigravity_backups"
    $cfg = Load-ConfigObject
    if ($null -ne $cfg -and $cfg.backup_root) {
        $backupRoot = [string]$cfg.backup_root
    }
    if (-not (Test-Path -LiteralPath $backupRoot)) {
        Write-Host "尚未产生任何备份目录：$backupRoot" -ForegroundColor Yellow
        return
    }
    $dirs = Get-ChildItem -LiteralPath $backupRoot -Directory | Where-Object {
        Test-Path -LiteralPath (Join-Path $_.FullName "backup_manifest.json")
    } | Sort-Object Name -Descending
    if ($dirs.Count -eq 0) {
        Write-Host "未找到有效的备份记录。" -ForegroundColor Yellow
        return
    }
    Write-Host ""
    Write-Host "--- 可回滚备份列表 ---" -ForegroundColor Cyan
    for ($i = 0; $i -lt $dirs.Count; $i++) {
        Write-Host ("  [{0}] {1}" -f ($i + 1), $dirs[$i].Name)
    }
    Write-Host "  [0] 取消"
    $sel = Clean-InputText (Read-Host "请输入要回滚的编号")
    $idx = 0
    if (-not [int]::TryParse($sel, [ref]$idx) -or $idx -lt 1 -or $idx -gt $dirs.Count) {
        return
    }
    $chosen = $dirs[$idx - 1].FullName
    $confirm = Prompt-YesNo -Label "确认退出 Antigravity 后还原到 $chosen" -DefaultYes $false
    if ($confirm) {
        Invoke-PyCommand -PyArgs @("restore", "--backup-dir", $chosen)
    }
}

# 主入口
if (-not (Test-Path -LiteralPath $ConfigPath)) {
    Run-ConfigWizard
}

while ($true) {
    Write-Host ""
    Write-Host "=================================================" -ForegroundColor Cyan
    Write-Host "  Antigravity 双机全量对齐同步工具" -ForegroundColor Cyan
    Write-Host "=================================================" -ForegroundColor Cyan
    Write-Host "  [1] 一键双向对齐（云端拉取合并 → 导出上传）"
    Write-Host "  [2] 仅导出本机数据到云端 / 中转盒"
    Write-Host "  [3] 仅从云端 / 中转盒无损合并到本机"
    Write-Host "  [4] 前台启动自动同步守护（测试 / 观察日志）"
    Write-Host "  [5] 安装 / 取消「开机静默自动守护」（无黑框常驻）"
    Write-Host "  [6] 仅做演练预检（Dry-Run，不改动任何文件）"
    Write-Host "  [7] 修改同步配置"
    Write-Host "  [8] 查看备份并一键回滚"
    Write-Host "  [9] 查看当前状态与守护日志"
    Write-Host "  [0] 退出"
    Write-Host ""

    $choice = Clean-InputText (Read-Host "请选择操作编号")
    switch ($choice) {
        "1" { Invoke-PyCommand -PyArgs @("sync") }
        "2" { Invoke-PyCommand -PyArgs @("export") }
        "3" { Invoke-PyCommand -PyArgs @("import") }
        "4" {
            Write-Host "按 Ctrl+C 可停止前台守护进程。" -ForegroundColor DarkGray
            Invoke-PyCommand -PyArgs @("watch")
        }
        "5" { Manage-AutoStartWatcher }
        "6" { Invoke-PyCommand -PyArgs @("sync", "--dry-run") }
        "7" { Run-ConfigWizard }
        "8" { Invoke-RestoreMenu }
        "9" { Show-StatusAndLogs }
        "0" { break }
        default { Write-Host "无效选项，请输入 0-9。" -ForegroundColor Yellow }
    }
    if ($choice -eq "0") {
        break
    }
    Write-Host ""
    Read-Host "按回车键返回主菜单" | Out-Null
}
