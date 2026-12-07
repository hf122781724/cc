@echo off
chcp 936 >nul
setlocal EnableExtensions EnableDelayedExpansion
rem 统一编码，避免中文输出与 Python 输出不一致
set "PYTHONUTF8=0"
set "PYTHONIOENCODING="
title 并发测试工具 - 启动器
cd /d "%~dp0"

echo ==============================================
echo   并发测试工具   启动器
echo ==============================================
echo.

call :CheckFiles
if errorlevel 1 goto Abort

call :EnsurePython
if errorlevel 1 goto Abort

call :EnsurePackages
if errorlevel 1 goto Abort

call :EnvReport

rem 带参数启动时先跑一轮，然后仍然进入交互命令行
if not "%~1"=="" (
    echo [启动] main.py %*
    echo.
    "%PYEXE%" main.py %*
    echo.
)

echo ==============================================
echo 环境检查完毕，解释器: %PYEXE%
echo 直接在这里输入命令回车执行，输入 exit 退出。
echo 示例: py main.py --help
echo       py main.py -u https://example.com -c 500 -d 30
echo ==============================================
echo.

set "EMPTY_CNT=0"
:CommandLoop
set "CMDINPUT="
set /p "CMDINPUT=命令^> "
if defined CMDINPUT goto DoCmd
set /a EMPTY_CNT+=1
if !EMPTY_CNT! GEQ 2 (
    echo.
    echo 未读取到命令，退出。
    exit /b 0
)
goto CommandLoop

:DoCmd
set "EMPTY_CNT=0"
if /i "!CMDINPUT!"=="exit" exit /b 0
if /i "!CMDINPUT!"=="quit" exit /b 0
if /i "!CMDINPUT!"=="py" goto RunPyBare
if /i "!CMDINPUT!"=="python" goto RunPyBare
if /i "!CMDINPUT:~0,3!"=="py " goto RunPy
if /i "!CMDINPUT:~0,7!"=="python " goto RunPython
if /i "!CMDINPUT:~0,7!"=="main.py" goto RunMain
cmd /c !CMDINPUT!
goto CommandLoop

:RunPyBare
"%PYEXE%"
goto CommandLoop
:RunPy
"%PYEXE%" !CMDINPUT:~3!
goto CommandLoop
:RunPython
"%PYEXE%" !CMDINPUT:~7!
goto CommandLoop
:RunMain
"%PYEXE%" !CMDINPUT!
goto CommandLoop

:Abort
echo.
echo [失败] 环境未就绪，已停止，未启动压测。
echo        请按上面的提示处理后重新双击本文件。
pause
exit /b 1


rem ==========================================================
rem  子过程 1：项目文件是否齐全
rem ==========================================================
:CheckFiles
echo [1/4] 检查项目文件 ...
if not exist "main.py" (
    echo       缺少 main.py，请把整个文件夹一起拷贝过来。
    exit /b 1
)
if not exist "engine.py" (
    echo       缺少 engine.py，请把整个文件夹一起拷贝过来。
    exit /b 1
)
echo       项目文件齐全
exit /b 0


rem ==========================================================
rem  子过程 2：确保存在可用的 Python 3.11+
rem ==========================================================
:EnsurePython
set "PYEXE="
echo [2/4] 检测 Python 3.11 及以上环境 ...

where py >nul 2>&1
if not errorlevel 1 (
    py -3 -c "import sys;print(sys.executable)" > "%TEMP%\ct_pyexe.tmp" 2>nul
    if exist "%TEMP%\ct_pyexe.tmp" (
        for /f "usebackq delims=" %%i in ("%TEMP%\ct_pyexe.tmp") do if not defined PYEXE call :CheckOne "%%i"
        del "%TEMP%\ct_pyexe.tmp" >nul 2>&1
    )
)

for %%V in (314 313 312 311 310) do (
    if not defined PYEXE call :CheckOne "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
    if not defined PYEXE call :CheckOne "%LOCALAPPDATA%\Programs\Python\Python%%V-32\python.exe"
    if not defined PYEXE call :CheckOne "C:\Python%%V\python.exe"
    if not defined PYEXE call :CheckOne "C:\Python%%V-32\python.exe"
    if not defined PYEXE call :CheckOne "%ProgramFiles%\Python%%V\python.exe"
)

if not defined PYEXE (
    for /f "delims=" %%i in ('where python 2^>nul') do (
        if not defined PYEXE call :CheckOne "%%i"
    )
)

if defined PYEXE (
    echo       可用 Python: %PYEXE%
    exit /b 0
)

echo       本机没有 3.11 及以上版本，开始自动安装 Python 3.11.6 ...
call :InstallPython
if errorlevel 1 exit /b 1

set "PYEXE="
for %%V in (311 312 313 314) do (
    if not defined PYEXE call :CheckOne "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
    if not defined PYEXE call :CheckOne "%LOCALAPPDATA%\Programs\Python\Python%%V-32\python.exe"
    if not defined PYEXE call :CheckOne "C:\Python%%V\python.exe"
    if not defined PYEXE call :CheckOne "C:\Python%%V-32\python.exe"
    if not defined PYEXE call :CheckOne "%ProgramFiles%\Python%%V\python.exe"
)
if not defined PYEXE (
    echo       安装后仍未找到 Python，请手动安装 Python 3.11 以上版本并勾选 Add to PATH 后重试。
    exit /b 1
)
echo       安装完成: %PYEXE%
exit /b 0

rem 参数 1 = 候选解释器路径；版本合格才写入 PYEXE
:CheckOne
set "ONE=%~1"
if not exist "%ONE%" exit /b 0
echo %ONE% | findstr /i "sandbox_runtime WindowsApps" >nul && exit /b 0
"%ONE%" -c "import sys;sys.exit(0 if sys.version_info[:2]>=(3,11) else 1)" >nul 2>&1
if errorlevel 1 (
    echo       跳过不满足 3.11 的: %ONE%
    exit /b 0
)
set "PYEXE=%ONE%"
exit /b 0

:InstallPython
if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" (
    set "PY_ARCH=arm64"
) else if /i "%PROCESSOR_ARCHITECTURE%"=="x86" (
    set "PY_ARCH=win32"
) else (
    set "PY_ARCH=amd64"
)
set "PY_FILE=python-3.11.6-!PY_ARCH!.exe"
set "PY_INST=%TEMP%\!PY_FILE!"
if exist "!PY_INST!" del "!PY_INST!" >nul 2>&1

echo       正在下载 !PY_FILE! ，约 25MB，首次运行需要联网 ...
call :DownloadPython "https://www.python.org/ftp/python/3.11.6/!PY_FILE!"
if errorlevel 1 call :DownloadPython "https://mirrors.huaweicloud.com/python/3.11.6/!PY_FILE!"
if errorlevel 1 call :DownloadPython "https://registry.npmmirror.com/-/binary/python/3.11.6/!PY_FILE!"
if errorlevel 1 (
    echo       下载失败，请检查网络或代理，或手动安装 Python 3.11 以上版本并勾选 Add to PATH。
    exit /b 1
)

for %%A in ("!PY_INST!") do set "PY_SIZE=%%~zA"
if !PY_SIZE! LSS 5000000 (
    echo       安装包不完整，下载可能被拦截，请手动安装 Python 3.11 以上版本。
    del "!PY_INST!" >nul 2>&1
    exit /b 1
)

echo       静默安装，仅当前用户，自动加入 PATH ...
"!PY_INST!" /quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 Include_launcher=0 Include_test=0
set "INST_RC=!errorlevel!"
del "!PY_INST!" >nul 2>&1
if not "!INST_RC!"=="0" (
    if not "!INST_RC!"=="3010" (
        echo       安装程序返回码 !INST_RC!，安装未成功。
        exit /b 1
    )
)
exit /b 0

rem 参数 1 = 下载地址
:DownloadPython
if exist "!PY_INST!" exit /b 0
powershell -NoProfile -ExecutionPolicy Bypass -Command "try{$ProgressPreference='SilentlyContinue';[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;Invoke-WebRequest -Uri '%~1' -OutFile '!PY_INST!' -UseBasicParsing}catch{exit 1}" >nul 2>&1
if exist "!PY_INST!" exit /b 0
exit /b 1


rem ==========================================================
rem  子过程 3：确保 aiohttp / rich 可用（装完再实际导入验证）
rem ==========================================================
:EnsurePackages
echo [3/4] 检测依赖包 aiohttp / rich ...
"%PYEXE%" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo       缺少 pip，尝试自动修复 ...
    "%PYEXE%" -m ensurepip --upgrade >nul 2>&1
    "%PYEXE%" -m pip --version >nul 2>&1
    if errorlevel 1 (
        echo       pip 不可用，请手动执行: python -m ensurepip --upgrade
        exit /b 1
    )
)

"%PYEXE%" -m pip show aiohttp >nul 2>&1
if errorlevel 1 goto DoInstall
"%PYEXE%" -m pip show rich >nul 2>&1
if errorlevel 1 goto DoInstall
echo       依赖已存在，跳过安装
goto VerifyImport

:DoInstall
echo       正在安装 aiohttp 与 rich ...
"%PYEXE%" -m pip install --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple aiohttp rich
if errorlevel 1 (
    echo       镜像源不可用，改用官方源重试 ...
    "%PYEXE%" -m pip install --disable-pip-version-check aiohttp rich
    if errorlevel 1 (
        echo       依赖安装失败，请检查网络或代理设置。
        exit /b 1
    )
)

:VerifyImport
"%PYEXE%" -c "import aiohttp,rich,engine,sys;print('   import ok:'+sys.version.split()[0])" > "%TEMP%\ct_selftest.txt" 2>&1
if errorlevel 1 (
    echo       依赖校验失败，输出如下:
    type "%TEMP%\ct_selftest.txt"
    del "%TEMP%\ct_selftest.txt" >nul 2>&1
    exit /b 1
)
type "%TEMP%\ct_selftest.txt"
del "%TEMP%\ct_selftest.txt" >nul 2>&1
exit /b 0


rem ==========================================================
rem  子过程 4：打印可直接复核的环境信息
rem ==========================================================
:EnvReport
echo [4/4] 环境检查通过
echo ----------------------------------------------
"%PYEXE%" -c "import sys,aiohttp,rich,os,struct;print('   Python : '+sys.version.split()[0]);print('   位置 : '+sys.executable);print('   位数 : '+str(8*struct.calcsize('P'))+' bit');print('   aiohttp: '+aiohttp.__version__);print('   rich   : '+__import__('importlib.metadata',fromlist=['version']).version('rich'));print('   CPU核 : '+str(os.cpu_count()))"
echo ----------------------------------------------
echo 正在启动，按 Ctrl+C 可随时中止压测。
echo.
exit /b 0