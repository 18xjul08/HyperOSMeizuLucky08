@echo off
echo ===============================================================
echo   Flash HyperOS Port cho Meizu Lucky 08 (Fastboot / Fastbootd)
echo ===============================================================
echo.
echo Huong dan:
echo   - Cach 1 (Khuyen nghi): Flash truc tiep file ZIP (chua payload.bin)
echo     bang Recovery ho tro A/B payload / adb sideload / Fastboot Enhance.
echo   - Cach 2 (Fastbootd thu cong): Dung payload-dumper-go bung file ZIP
echo     vao thu muc images\ roi chay script nay.
echo.
echo Dam bao may da Unlock Bootloader va dang o che do Bootloader (Fastboot).
pause

if exist images\vbmeta.img (
    fastboot --disable-verity --disable-verification flash vbmeta images\vbmeta.img
    if %errorlevel% neq 0 goto :error
)
if exist images\vbmeta_system.img (
    fastboot --disable-verity --disable-verification flash vbmeta_system images\vbmeta_system.img
    if %errorlevel% neq 0 goto :error
)

echo.
echo Dang chuyen sang che do Fastbootd (userspace)...
fastboot reboot fastboot
if %errorlevel% neq 0 goto :error

fastboot flash system images\system.img
if %errorlevel% neq 0 goto :error
fastboot flash system_ext images\system_ext.img
if %errorlevel% neq 0 goto :error
fastboot flash product images\product.img
if %errorlevel% neq 0 goto :error

echo.
echo [BAT BUOC KHI CAI LAN DAU] Bam phim bat ky de Wipe Data (fastboot -w)...
pause
fastboot -w
fastboot reboot
echo.
echo Hoan tat! Lan boot dau tien co the mat 10-15 phut.
pause
exit /b 0

:error
echo.
echo Co loi xay ra trong qua trinh flash! Vui long kiem tra lai ket noi va driver.
pause
exit /b 1
