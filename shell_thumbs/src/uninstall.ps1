param([Parameter(Mandatory=$true)][string]$InstallRoot)
$ErrorActionPreference='Stop'
$dest=[IO.Path]::GetFullPath($InstallRoot)
$clsid='{67F5C9D9-64D6-46DA-90B8-13F9C4383923}'
$reg=[Microsoft.Win32.Registry]::CurrentUser
$backup=Get-Content "$dest\registry-backup.json" -Raw|ConvertFrom-Json
foreach($entry in $backup){
 $k=$reg.OpenSubKey($entry.key,$true)
 if(!$k){continue}
 if($k.GetValue('') -eq $clsid){
  if($entry.value -ne $null){$k.SetValue('',[string]$entry.value)}else{$k.DeleteValue('',$false)}
 }
 $empty=($k.ValueCount -eq 0 -and $k.SubKeyCount -eq 0);$k.Close()
 if(!$entry.existed -and $empty){$reg.DeleteSubKey($entry.key,$false)}
}
$base='Software\Classes\CLSID\'+$clsid
foreach($id in @($clsid,'{67F5C9D9-64D6-46DA-90B8-13F9C4383921}','{67F5C9D9-64D6-46DA-90B8-13F9C4383922}')){if($reg.OpenSubKey('Software\Classes\CLSID\'+$id)){$reg.DeleteSubKeyTree('Software\Classes\CLSID\'+$id,$false)}}
Add-Type -TypeDefinition 'using System;using System.Runtime.InteropServices;public class SeeRemoveNotify{[DllImport("shell32.dll")]public static extern void SHChangeNotify(uint e,uint f,IntPtr a,IntPtr b);}'
[SeeRemoveNotify]::SHChangeNotify(0x08000000,0,[IntPtr]::Zero,[IntPtr]::Zero)
# Keep installed binaries as inert rollback evidence. Loaded DLLs must never force an Explorer restart.
"HKCU provider removed; files retained in $dest for safe later removal."
