using System;
using System.Text;
using System.IO;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using Microsoft.Win32;
[StructLayout(LayoutKind.Sequential)] public struct SIZE { public int cx,cy; }
[ComImport,Guid("bcc18b79-ba16-442f-80c4-8a59c30c463b"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IFactory { [PreserveSig] int GetImage(SIZE s,uint flags,out IntPtr bitmap); }
class Probe {
 [DllImport("shell32.dll",CharSet=CharSet.Unicode,PreserveSig=true)] static extern int SHCreateItemFromParsingName(string p,IntPtr b,ref Guid id,[MarshalAs(UnmanagedType.Interface)] out IFactory obj);
 [DllImport("shlwapi.dll",CharSet=CharSet.Unicode)] static extern int AssocQueryString(uint flags,uint str,string assoc,string extra,StringBuilder value,ref uint len);
 [DllImport("gdi32.dll")] static extern bool DeleteObject(IntPtr h);
 static string Query(string ext,uint kind,string extra) {uint n=4096;var s=new StringBuilder(4096);int hr=AssocQueryString(0,kind,ext,extra,s,ref n);return hr==0?s.ToString():"";}
 [STAThread] static int Main(string[] a) {
  try {
   if(a[0]=="assoc") {
    foreach(string ext in File.ReadAllLines(a[1])) {
     string cls=Query(ext,16,"{e357fccd-a995-4576-b01f-234630154e96}");
     string dll=""; using(var k=Registry.ClassesRoot.OpenSubKey("CLSID\\"+cls+"\\InprocServer32")) if(k!=null) dll=Convert.ToString(k.GetValue(""));
     Console.WriteLine(ext+"\t"+Query(ext,20,null)+"\t"+cls+"\t"+dll);
    } return 0;
   }
   Guid id=new Guid("bcc18b79-ba16-442f-80c4-8a59c30c463b");IFactory f;IntPtr h=IntPtr.Zero;
   int r=SHCreateItemFromParsingName(a[0],IntPtr.Zero,ref id,out f);if(r<0) return r;
   try {r=f.GetImage(new SIZE{cx=256,cy=256},8|1,out h);if(r<0||h==IntPtr.Zero){Console.WriteLine("FAIL 0x"+r.ToString("X8"));return 2;}
    using(var bmp=Image.FromHbitmap(h)) {bmp.Save(a[1],ImageFormat.Png);Console.WriteLine("OK "+bmp.Width+"x"+bmp.Height);}return 0;
   } finally {if(h!=IntPtr.Zero)DeleteObject(h);Marshal.ReleaseComObject(f);}
  } catch(Exception ex){Console.WriteLine(ex.GetType().Name+":"+ex.Message);return 3;}
 }
}
