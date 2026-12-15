param([Parameter(Mandatory=$true)][string]$InstallRoot,[Parameter(Mandatory=$true)][string]$Python,[Parameter(Mandatory=$true)][string]$Ffmpeg,[Parameter(Mandatory=$true)][string]$WorkRoot,[Parameter(Mandatory=$true)][string[]]$Extensions)
$ErrorActionPreference='Stop'
$dest=[IO.Path]::GetFullPath($InstallRoot)
$JobRoot=[IO.Path]::GetFullPath($WorkRoot)
$clsid='{67F5C9D9-64D6-46DA-90B8-13F9C4383923}'
$shell='{e357fccd-a995-4576-b01f-234630154e96}'
if(!(Test-Path $Python) -or !(Test-Path $Ffmpeg)){throw 'Python/ffmpeg runtime does not exist'}
if(!(Test-Path "$dest\SeeShellThumbs_v3.dll")){throw 'Stage DLL and worker before registration'}
$utf=New-Object System.Text.UTF8Encoding($false)
New-Item -ItemType Directory -Force $JobRoot|Out-Null
[IO.File]::WriteAllLines("$dest\runtime.txt",@($Python,$JobRoot),$utf)
[IO.File]::WriteAllText("$dest\config.json",(@{ffmpeg=$Ffmpeg;ffprobe=(Join-Path (Split-Path $Ffmpeg) 'ffprobe.exe')}|ConvertTo-Json),$utf)
$reg=[Microsoft.Win32.Registry]::CurrentUser
$base='Software\Classes\CLSID\'+$clsid
if($reg.OpenSubKey($base)){throw 'CLSID already exists; do not overwrite prior installation'}
$c=$reg.CreateSubKey($base);$c.SetValue('','SEE bounded content thumbnail provider');$c.Close()
$c=$reg.CreateSubKey($base+'\InprocServer32')
$c.SetValue('',(Join-Path $env:WINDIR 'System32\mscoree.dll'))
$c.SetValue('ThreadingModel','Both');$c.SetValue('Class','SeeThumbnailProvider');$c.SetValue('Assembly','SeeShellThumbs_v3, Version=0.0.0.0, Culture=neutral, PublicKeyToken=null');$c.SetValue('RuntimeVersion','v4.0.30319');$c.SetValue('CodeBase',([Uri](Join-Path $dest 'SeeShellThumbs_v3.dll')).AbsoluteUri);$c.Close()
$backups=@()
foreach($ext in $Extensions){
 if($ext -notmatch '^\.[a-z0-9]+$'){throw ('Unsafe extension '+$ext)}
 $key='Software\Classes\'+$ext+'\shellex\'+$shell
 $k=$reg.OpenSubKey($key);$exists=$null -ne $k;$old=$null
 if($k){$old=$k.GetValue('',$null,[Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames);$k.Close()}
 $backups+=@{key=$key;existed=$exists;value=$old;extension=$ext}
}
[IO.File]::WriteAllText("$dest\registry-backup.json",($backups|ConvertTo-Json -Depth 5),$utf)
foreach($entry in $backups){$k=$reg.CreateSubKey($entry.key);$k.SetValue('',$clsid);$k.Close()}
Add-Type -TypeDefinition 'using System;using System.Runtime.InteropServices;public class SeeNotify{[DllImport("shell32.dll")]public static extern void SHChangeNotify(uint e,uint f,IntPtr a,IntPtr b);}'
[SeeNotify]::SHChangeNotify(0x08000000,0,[IntPtr]::Zero,[IntPtr]::Zero)
Write-Output ('Installed HKCU thumbnail provider for '+($Extensions -join ','))
