# Windows Explorer thumbnail provider source

This directory contains the optional Windows shell thumbnail provider and its Python worker. It is separate from the main application and requires a Windows development toolchain and .NET Framework-compatible build tools.

`build.ps1` builds the provider from source. The compiled output is intentionally not tracked. Review `install.ps1` and `uninstall.ps1` before using them: installation registers a per-user Windows shell extension and changes file-extension registry associations. Supply an installation directory containing the built DLL and worker, and a writable working directory for provider runtime data.

The provider is optional; SEE Viewer works without it.
