using System;using System.Drawing;using System.Drawing.Imaging;using System.Runtime.InteropServices;
[ComImport,Guid("6d5140c1-7436-11ce-8034-00aa006009fa"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]interface IService { [PreserveSig]int QueryService(ref Guid service,ref Guid iid,[MarshalAs(UnmanagedType.Interface)]out object obj); }
[ComImport,Guid("000214E2-0000-0000-C000-000000000046"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]interface IBrowser {
 void GetWindow(out IntPtr h);void ContextSensitiveHelp();void InsertMenus();void SetMenu();void RemoveMenus();void SetStatusText();void EnableModeless();void TranslateAccelerator();void BrowseObject();void GetViewStateStream();void GetControlWindow();void SendControlMsg();void QueryActiveShellView([MarshalAs(UnmanagedType.Interface)]out object view);
}
[ComImport,Guid("1af3a467-214f-4298-908e-06b03e0b39f9"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]interface IView2 {
 void a01();void a02();void a03();void a04();void a05();void a06();void a07();void a08();void a09();void a10();void a11();void a12();void a13();void a14();
 void b01();void b02();void b03();void b04();void b05();void b06();void b07();void b08();void b09();void b10();void b11();void b12();void b13();void b14();void b15();void b16();void b17();void b18();
 void SetViewModeAndIconSize(uint mode,int size);void GetViewModeAndIconSize(out uint mode,out int size);
}
public class ExplorerCapture {
 [StructLayout(LayoutKind.Sequential)]struct RECT {public int left,top,right,bottom;}
 [DllImport("user32.dll")]public static extern IntPtr GetForegroundWindow();
 [DllImport("user32.dll")]public static extern bool ShowWindow(IntPtr h,int command);
 [DllImport("user32.dll")]public static extern bool SetWindowPos(IntPtr h,IntPtr after,int x,int y,int w,int height,uint flags);
 [DllImport("user32.dll")]static extern bool PrintWindow(IntPtr h,IntPtr dc,uint flags);
 [DllImport("user32.dll")]static extern bool GetWindowRect(IntPtr h,out RECT r);
 public static string Large(object window){Guid s=new Guid("4C96BE40-915C-11CF-99D3-00AA004AE837"),id=new Guid("000214E2-0000-0000-C000-000000000046");object browser;int hr=((IService)window).QueryService(ref s,ref id,out browser);Marshal.ThrowExceptionForHR(hr);object view;((IBrowser)browser).QueryActiveShellView(out view);var fv=(IView2)view;fv.SetViewModeAndIconSize(1,128);uint mode;int size;fv.GetViewModeAndIconSize(out mode,out size);Marshal.ReleaseComObject(view);Marshal.ReleaseComObject(browser);return "mode="+mode+" iconSize="+size;}
 public static bool Capture(IntPtr h,string path){RECT r;if(!GetWindowRect(h,out r))return false;using(var bmp=new Bitmap(r.right-r.left,r.bottom-r.top)){using(var g=Graphics.FromImage(bmp)){IntPtr dc=g.GetHdc();bool ok=PrintWindow(h,dc,2);g.ReleaseHdc(dc);if(!ok)return false;}bmp.Save(path,ImageFormat.Png);return true;}}
}
