const fs = require("node:fs");
const path = require("node:path");
const { execFileSync, spawn } = require("node:child_process");

// GUI shells and ordinary terminals do not inherit the MSVC environment.
function buildEnvironment() {
  if (process.platform !== "win32" || process.env.VCINSTALLDIR) return process.env;
  const vswhere = path.join(process.env["ProgramFiles(x86)"] || "C:\\Program Files (x86)",
    "Microsoft Visual Studio", "Installer", "vswhere.exe");
  if (!fs.existsSync(vswhere)) throw new Error("Install Visual Studio Build Tools with C++ and a Windows SDK.");
  const install = execFileSync(vswhere, ["-latest", "-products", "*", "-requires",
    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"],
    { encoding: "utf8", windowsHide: true }).trim();
  if (!install) throw new Error("No Visual Studio installation with the C++ tools was found.");
  const devcmd = path.join(install, "Common7", "Tools", "VsDevCmd.bat");
  if (/["%\r\n]/.test(devcmd)) throw new Error("Unsupported Visual Studio installation path.");
  const output = execFileSync(process.env.ComSpec || "cmd.exe",
    ["/d", "/s", "/c", `call "${devcmd}" -no_logo -arch=x64 -host_arch=x64 >nul && set`],
    { encoding: "utf8", windowsHide: true, windowsVerbatimArguments: true });
  const env = { ...process.env };
  for (const line of output.split(/\r?\n/)) {
    const separator = line.indexOf("=");
    if (separator > 0) {
      const key = line.slice(0, separator);
      // Windows env names are case-insensitive; Node requires one PATH entry.
      for (const old of Object.keys(env)) if (old.toLowerCase() === key.toLowerCase()) delete env[old];
      env[key] = line.slice(separator + 1);
    }
  }
  return env;
}

try {
  const child = spawn(process.execPath, [require.resolve("@tauri-apps/cli/tauri.js"), ...process.argv.slice(2)],
    { env: buildEnvironment(), stdio: "inherit", windowsHide: true });
  child.on("error", (error) => { console.error(error.message); process.exitCode = 1; });
  child.on("exit", (code) => { process.exitCode = code ?? 1; });
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
