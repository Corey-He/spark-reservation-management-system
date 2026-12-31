@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
title Spark GPU 预约系统 ^& JupyterHub 一键连接

set "SSH_HOST=your-server-ip"
set "SSH_PORT=22"
set "WEB_PORT=8080"
set "JH_PORT=8000"
set "USER_CACHE=%USERPROFILE%\.spark-booking-user"

echo ========================================================
echo   Spark GPU 预约系统 ^& JupyterHub 一键安全连接工具
echo   目标服务器: %SSH_HOST%:%SSH_PORT%
echo ========================================================
echo.

where ssh >nul 2>&1
if errorlevel 1 goto NO_SSH

REM 检查已有隧道（8080 或 18080）
call :check_health 8080
if not errorlevel 1 goto ALREADY_8080
call :check_health 18080
if not errorlevel 1 goto ALREADY_18080

REM 检查默认端口是否被本机其他程序占用，若占用则回退到 18080 / 18000
call :check_port 8080
if not errorlevel 1 goto TRY_ALT_PORTS
call :check_port 8000
if not errorlevel 1 goto TRY_ALT_PORTS
goto PORTS_OK

:TRY_ALT_PORTS
echo [提示] 本机 8080 或 8000 端口已被占用，自动切换为 18080 / 18000。
set "WEB_PORT=18080"
set "JH_PORT=18000"
call :check_port 18080
if not errorlevel 1 goto PORTS_BUSY
call :check_port 18000
if not errorlevel 1 goto PORTS_BUSY

:PORTS_OK
set "RETRIES=0"
set "DEFAULT_USER="
if exist "%USER_CACHE%" set /p DEFAULT_USER=<"%USER_CACHE%"

:ASK_USER
set "SPARK_USER="
if defined DEFAULT_USER goto ASK_WITH_DEFAULT
set /p "SPARK_USER=请输入你的服务器 Linux 用户名: "
goto CHECK_USER

:ASK_WITH_DEFAULT
set /p "SPARK_USER=请输入你的服务器 Linux 用户名 [直接回车使用 !DEFAULT_USER!]: "
if "!SPARK_USER!"=="" set "SPARK_USER=!DEFAULT_USER!"

:CHECK_USER
call :validate_user
if errorlevel 1 goto BAD_USER
<nul set /p "=!SPARK_USER!">"%USER_CACHE%"
goto CONNECT

:BAD_USER
set /a RETRIES+=1
if !RETRIES! GEQ 5 goto TOO_MANY_RETRIES
echo [提示] 用户名格式无效，需以小写字母开头，仅含小写字母/数字/_/-，长度 2-31。
goto ASK_USER

:CONNECT
set "WEB_URL=http://127.0.0.1:!WEB_PORT!"
set "JH_URL=http://127.0.0.1:!JH_PORT!"

echo.
echo 连接成功后将自动打开浏览器：
echo   预约系统   : !WEB_URL!
echo   JupyterHub : !JH_URL!
echo.
echo 提示：
echo   1. 接下来请输入 !SPARK_USER! 的服务器密码，输入时不显示字符，输完按回车。
echo   2. 浏览器访问期间请保持本窗口开启；关闭本窗口即断开连接。
echo   3. 若电脑开了科学上网/代理软件，请将 127.0.0.1 / localhost 加入绕过列表。
echo.

set "WAITER_PID_FILE=%TEMP%\spark-booking-waiter-%RANDOM%-%RANDOM%.pid"
if not defined SPARK_NO_BROWSER <nul powershell -NoProfile -Command "$pidFile=$env:WAITER_PID_FILE; $port=$env:WEB_PORT; $parentPid=[int](Get-CimInstance Win32_Process -Filter ('ProcessId='+$PID)).ParentProcessId; $code='[System.Net.WebRequest]::DefaultWebProxy=[System.Net.GlobalProxySelection]::GetEmptyWebProxy();for($i=0;$i -lt 90;$i++){if('+$parentPid+' -gt 0 -and -not (Get-Process -Id '+$parentPid+' -ErrorAction SilentlyContinue)){break};try{$r=Invoke-RestMethod -Uri http://127.0.0.1:'+$port+'/api/health -TimeoutSec 1 -ErrorAction Stop;if($r.ok){Start-Process http://127.0.0.1:'+$port+';break}}catch{};Start-Sleep -Seconds 1}'; $p=Start-Process powershell.exe -WindowStyle Hidden -PassThru -ArgumentList '-NoProfile','-Command',$code; Set-Content -Path $pidFile -Value $p.Id -NoNewline -Encoding ASCII" >nul 2>&1

ssh -p %SSH_PORT% -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o StrictHostKeyChecking=accept-new -L 127.0.0.1:!WEB_PORT!:127.0.0.1:8080 -L 127.0.0.1:!JH_PORT!:127.0.0.1:8000 !SPARK_USER!@%SSH_HOST%
set "SSH_RC=%ERRORLEVEL%"
if exist "!WAITER_PID_FILE!" (
  set "WAITER_PID="
  set /p WAITER_PID=<"!WAITER_PID_FILE!"
  if defined WAITER_PID taskkill /PID !WAITER_PID! /T /F >nul 2>&1
  del /q "!WAITER_PID_FILE!" >nul 2>&1
)
echo.
echo 连接已结束，退出码: !SSH_RC!。
if not defined SPARK_NO_PAUSE pause
exit /b !SSH_RC!

:ALREADY_8080
set "LIVE_PORT=8080"
set "LIVE_JH=8000"
goto ALREADY_RUNNING

:ALREADY_18080
set "LIVE_PORT=18080"
set "LIVE_JH=18000"

:ALREADY_RUNNING
echo [提示] 检测到预约系统隧道已在运行，正在打开浏览器...
echo   预约系统   : http://127.0.0.1:!LIVE_PORT!
echo   JupyterHub : http://127.0.0.1:!LIVE_JH!
if not defined SPARK_NO_BROWSER start "" "http://127.0.0.1:!LIVE_PORT!"
if not defined SPARK_NO_PAUSE timeout /t 2 >nul
exit /b 0

:TOO_MANY_RETRIES
echo [错误] 多次未输入有效用户名，已退出。
if not defined SPARK_NO_PAUSE pause
exit /b 1

:NO_SSH
echo [错误] 未检测到系统自带的 OpenSSH 客户端 ssh.exe。
echo 请在 Windows 设置 - 应用 - 可选功能 中添加 OpenSSH 客户端 后重试。
echo.
if not defined SPARK_NO_PAUSE pause
exit /b 1

:PORTS_BUSY
echo [错误] 本机 8080/8000 及备用端口 18080/18000 均被占用，请关闭冲突程序后重试。
if not defined SPARK_NO_PAUSE pause
exit /b 1

:check_health
<nul powershell -NoProfile -Command "[System.Net.WebRequest]::DefaultWebProxy=[System.Net.GlobalProxySelection]::GetEmptyWebProxy(); try { $r=Invoke-RestMethod -Uri 'http://127.0.0.1:%~1/api/health' -TimeoutSec 1 -ErrorAction Stop; if ($r.ok) { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
exit /b %ERRORLEVEL%

:check_port
<nul powershell -NoProfile -Command "$c=New-Object System.Net.Sockets.TcpClient; try { $ar=$c.BeginConnect('127.0.0.1',%~1,$null,$null); if ($ar.AsyncWaitHandle.WaitOne(250,$false) -and $c.Connected) { $c.EndConnect($ar); $c.Close(); exit 0 } } catch {}; $c.Close(); exit 1" >nul 2>&1
exit /b %ERRORLEVEL%

:validate_user
<nul powershell -NoProfile -Command "if ($env:SPARK_USER -match '^[a-z][a-z0-9_-]{1,30}$') { exit 0 } else { exit 1 }" >nul 2>&1
exit /b %ERRORLEVEL%
