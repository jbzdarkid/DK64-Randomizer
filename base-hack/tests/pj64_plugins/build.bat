@echo off
rem Builds the Project64 3.0 plugins bin\scripted_input.dll (controller), bin\headless_video.dll (video)
rem and bin\headless_audio.dll (audio), plus the test hosts bin\input_test_host.exe and
rem bin\video_test_host.exe, all x86 with the static CRT.
setlocal
set "SRC=%~dp0"
set "OUT=%~dp0bin"

set "VSDIR="
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if exist "%VSWHERE%" for /f "usebackq delims=" %%i in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSDIR=%%i"
if not exist "%VSDIR%\VC\Auxiliary\Build\vcvars32.bat" set "VSDIR=C:\Program Files\Microsoft Visual Studio\2022\Enterprise"
set "VCVARS=%VSDIR%\VC\Auxiliary\Build\vcvars32.bat"
if not exist "%VCVARS%" (
    echo error: vcvars32.bat not found
    exit /b 1
)
call "%VCVARS%" >nul || exit /b 1

if not exist "%OUT%" mkdir "%OUT%"
pushd "%OUT%"
set "CFLAGS=/nologo /O2 /MT /W4 /WX"
cl %CFLAGS% /LD "%SRC%scripted_input.c" /Fe:scripted_input.dll /link /DEF:"%SRC%scripted_input.def" user32.lib || goto :fail
cl %CFLAGS% /LD "%SRC%headless_video.c" /Fe:headless_video.dll /link /DEF:"%SRC%headless_video.def" user32.lib || goto :fail
cl %CFLAGS% /LD "%SRC%headless_audio.c" /Fe:headless_audio.dll /link /DEF:"%SRC%headless_audio.def" user32.lib || goto :fail
cl %CFLAGS% "%SRC%input_test_host.c" /Fe:input_test_host.exe /link user32.lib || goto :fail
cl %CFLAGS% "%SRC%video_test_host.c" /Fe:video_test_host.exe || goto :fail
popd
echo Built scripted_input.dll, headless_video.dll, headless_audio.dll and the test hosts in "%OUT%"
exit /b 0

:fail
popd
exit /b 1