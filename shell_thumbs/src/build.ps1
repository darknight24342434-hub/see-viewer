$ErrorActionPreference='Stop'
$root=Split-Path $PSScriptRoot
$output=Join-Path $root 'build'
New-Item -ItemType Directory -Force $output|Out-Null
$env:TEMP=Join-Path $root 'tmp';$env:TMP=$env:TEMP
$compiler=Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe'
if(!(Test-Path $compiler)){throw 'Windows .NET Framework C# compiler unavailable'}
& $compiler /nologo /target:library /platform:x64 /r:System.Drawing.dll "/out:$output\SeeShellThumbs_v3.dll" "$PSScriptRoot\ThumbnailProvider.cs"
if($LASTEXITCODE -ne 0){throw 'Build failed'}
Get-FileHash "$output\SeeShellThumbs_v3.dll"
