using System;
using System.IO;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using Microsoft.Win32;
[ComVisible(true),Guid("e357fccd-a995-4576-b01f-234630154e96"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IThumbnailProvider { [PreserveSig] int GetThumbnail(uint cx,out IntPtr bitmap,out uint alpha); }
[ComVisible(true),Guid("b824b49d-22ac-4161-ac8a-9916e8fa3f7f"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IInitializeWithStream { [PreserveSig] int Initialize([MarshalAs(UnmanagedType.Interface)] IStream stream,uint mode); }
[ComVisible(true),Guid("b7d14566-0509-4cce-a71f-0a554233bd9b"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IInitializeWithFile { [PreserveSig] int Initialize([MarshalAs(UnmanagedType.LPWStr)] string path,uint mode); }
[ComVisible(true),Guid("67F5C9D9-64D6-46DA-90B8-13F9C4383923"),ClassInterface(ClassInterfaceType.None)]
public sealed class SeeThumbnailProvider:IThumbnailProvider,IInitializeWithStream,IInitializeWithFile {
 IStream input;string path;
 const int Fail=unchecked((int)0x80004005); const long Limit=512L*1024*1024;
 void Trace(string s){try {string h=Path.GetDirectoryName(typeof(SeeThumbnailProvider).Assembly.Location);string[] c=File.ReadAllLines(Path.Combine(h,"runtime.txt"));if(c.Length>2&&c[2]=="diagnostic"){string log=Path.Combine(c[1],"events.txt");if(!File.Exists(log)||new FileInfo(log).Length<131072)File.AppendAllText(log,DateTime.Now.ToString("o")+" "+s+Environment.NewLine);}}catch{}}
 public int Initialize(IStream stream,uint mode){Trace("Initialize stream mode="+mode);if(input!=null||path!=null)return Fail;if((mode&3)!=0)return unchecked((int)0x80030005);input=stream;return 0;}
 public int Initialize(string file,uint mode){Trace("Initialize file "+file+" mode="+mode);if(input!=null||path!=null)return Fail;if((mode&3)!=0)return unchecked((int)0x80030005);path=file;return 0;}
 [DllImport("kernel32.dll",CharSet=CharSet.Unicode)]static extern IntPtr CreateJobObject(IntPtr attributes,string name);
 [DllImport("kernel32.dll")]static extern bool SetInformationJobObject(IntPtr job,int cls,ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION info,uint size);
 [DllImport("kernel32.dll")]static extern bool AssignProcessToJobObject(IntPtr job,IntPtr process);
 [DllImport("kernel32.dll")]static extern bool TerminateJobObject(IntPtr job,uint code);
 [DllImport("kernel32.dll")]static extern bool CloseHandle(IntPtr h);
 [StructLayout(LayoutKind.Sequential)]struct BASIC {public long perProcess,perJob;public uint flags;public UIntPtr min,max;public uint active;public UIntPtr affinity;public uint priority,scheduling;}
 [StructLayout(LayoutKind.Sequential)]struct IO {public ulong a,b,c,d,e,f;}
 [StructLayout(LayoutKind.Sequential)]struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION {public BASIC basic;public IO io;public UIntPtr processMemory,jobMemory,peakProcess,peakJob;}
 static string Q(string s){return "\""+s.Replace("\"","")+"\"";}
 public int GetThumbnail(uint cx,out IntPtr bitmap,out uint alpha) {
  bitmap=IntPtr.Zero;alpha=0;string spool=null,png=null;IntPtr job=IntPtr.Zero;Process p=null;var clock=Stopwatch.StartNew();
  try {
   Trace("GetThumbnail cx="+cx+" path="+path);
   if(cx==0)return Fail;cx=Math.Min(cx,512);
   string home=Path.GetDirectoryName(typeof(SeeThumbnailProvider).Assembly.Location);
   string[] cfg=File.ReadAllLines(Path.Combine(home,"runtime.txt"));string tmp=cfg[1];Directory.CreateDirectory(tmp);
   string source=path;
   if(input!=null){
    System.Runtime.InteropServices.ComTypes.STATSTG stat;input.Stat(out stat,0);Trace("Stream name="+stat.pwcsName+" size="+stat.cbSize);if(stat.cbSize<=0||stat.cbSize>Limit)return Fail;
    string suffix=Path.GetExtension(stat.pwcsName??"");if(suffix.Length>12||suffix.IndexOfAny(Path.GetInvalidFileNameChars())>=0)suffix=".bin";
    spool=Path.Combine(tmp,"stream_"+Guid.NewGuid().ToString("N")+suffix);source=spool;
    byte[] buf=new byte[65536];IntPtr got=Marshal.AllocHGlobal(4);
    try {input.Seek(0,0,IntPtr.Zero);using(var f=new FileStream(spool,FileMode.CreateNew,FileAccess.Write,FileShare.None)) {
     long total=0;while(true){if(clock.ElapsedMilliseconds>1500)return Fail;Marshal.WriteInt32(got,0);input.Read(buf,buf.Length,got);int n=Marshal.ReadInt32(got);if(n<=0)break;total+=n;if(total>Limit)return Fail;f.Write(buf,0,n);}
    }}finally{Marshal.FreeHGlobal(got);}
   }
   if(source==null||!File.Exists(source))return Fail;
   var info=new FileInfo(source);if(info.Length==0||info.Length>Limit)return Fail;
   png=Path.Combine(tmp,"thumb_"+Guid.NewGuid().ToString("N")+".png");
   job=CreateJobObject(IntPtr.Zero,null);if(job==IntPtr.Zero)return Fail;
   var ji=new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();ji.basic.flags=0x2000|0x100|0x8;ji.basic.active=3;ji.processMemory=(UIntPtr)(768UL*1024*1024);
   if(!SetInformationJobObject(job,9,ref ji,(uint)Marshal.SizeOf(ji)))return Fail;
   var start=new ProcessStartInfo(cfg[0],"-I -B "+Q(Path.Combine(home,"worker.py"))+" "+Q(source)+" "+Q(png)+" "+cx.ToString());start.UseShellExecute=false;start.CreateNoWindow=true;start.WindowStyle=ProcessWindowStyle.Hidden;start.WorkingDirectory=tmp;
   // Hold the worker until it is assigned to the kill-on-close Job. No child can escape the deadline.
   string gate=png+".go";start.Arguments+=" "+Q(gate);
   p=Process.Start(start);if(!AssignProcessToJobObject(job,p.Handle)){p.Kill();return Fail;}
   File.WriteAllText(gate,"go");
   try {int remaining=(int)Math.Max(1,6500-clock.ElapsedMilliseconds);if(!p.WaitForExit(remaining)){Trace("TIMEOUT "+source);TerminateJobObject(job,1);return Fail;}Trace("Worker exit="+p.ExitCode+" source="+source);if(p.ExitCode!=0||!File.Exists(png))return Fail;
    using(var image=Image.FromFile(png)){if(image.Width>1024||image.Height>1024)return Fail;using(var result=new Bitmap(image.Width,image.Height,PixelFormat.Format32bppArgb)){using(var g=Graphics.FromImage(result)){g.Clear(Color.White);g.DrawImage(image,0,0,image.Width,image.Height);}bitmap=result.GetHbitmap(Color.White);alpha=1;return 0;}}
   }finally{try{File.Delete(gate);}catch{}}
  }catch(Exception ex){Trace(ex.ToString());return Fail;}
  finally {if(job!=IntPtr.Zero){TerminateJobObject(job,0);CloseHandle(job);}if(p!=null)p.Dispose();if(input!=null){try{Marshal.ReleaseComObject(input);}catch{}input=null;}try{if(spool!=null)File.Delete(spool);}catch{}try{if(png!=null)File.Delete(png);}catch{}}
 }
}
