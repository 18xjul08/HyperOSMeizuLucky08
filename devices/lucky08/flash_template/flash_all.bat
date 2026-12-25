@echo off
echo ===================================================
echo   Flash HyperOS Port cho Meizu Lucky 08 (Fastboot)
echo ===================================================
echo.
echo Dam bao dien thoai da Unlock Bootloader va dang o che do Fastboot / Fastbootd.
pause

fastboot flash vbmeta --disable-verity --disable-verification images\vbmeta.img
if %errorlevel% neq 0 goto :error

fastboot flash super images\super.img
if %errorlevel% neq 0 goto :error

echo.
echo [BAT BUOC KHI CAI LAN DAU] Bam phim bat ky de Wipe Data (Format Userdata)...
pause
fastboot -w
fastboot reboot
echo.
echo Hoan tat! Lan boot dau tien co the mat 3-5 phut.
pause
exit /b 0

:error
echo.
echo Co loi xay ra trong qua trinh flash! Vui long kiem tra lai ket noi va driver.
pause
exit /b 1
