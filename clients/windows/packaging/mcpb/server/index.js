// Freefall para Claude: inicia `freefall desktop` (servidor MCP, cérebro sem
// modelo e o cliente do sistema) com o Python que vem dentro da extensão
// (runtime/brain/python). stdin e stdout são o canal MCP e passam direto;
// stderr e os registros vão para %LOCALAPPDATA%\FreefallClaude (Windows) ou
// ~/.local/state/FreefallClaude (Linux).
// As chaves da extensão chegam no ambiente (FREEFALL_DESKTOP_*), postas pelo
// Claude Desktop a partir das configurações que só o usuário muda.
"use strict";
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const os = require("os");

const windows = process.platform === "win32";
const stateHome = process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state");
const logDir = windows
  ? path.join(process.env.LOCALAPPDATA || os.tmpdir(), "FreefallClaude")
  : path.join(stateHome, "FreefallClaude");
try { fs.mkdirSync(logDir, { recursive: true }); } catch (_) {}
const logFile = path.join(logDir, "server.log");
const log = (msg) => { try { fs.appendFileSync(logFile, `[${new Date().toISOString()}] ${msg}\n`); } catch (_) {} };

const root = path.resolve(__dirname, "..", "runtime");
const python = windows
  ? path.join(root, "brain", "python", "python.exe")
  : path.join(root, "brain", "python", "bin", "python3");
const client = path.join(root, "bin", windows ? "freefall-windows.exe" : "freefall-linux");
for (const f of [python, client]) {
  if (!fs.existsSync(f)) {
    log(`arquivo não encontrado: ${f}`);
    process.stderr.write(`Freefall: arquivo não encontrado: ${f}\n`);
    process.exit(1);
  }
}
// Um .mcpb aberto no Linux pode perder o bit de execução.
if (!windows) {
  for (const f of [python, client]) {
    try { fs.chmodSync(f, 0o755); } catch (_) {}
  }
}

// Claude Desktop no Linux inicia as extensões sem as variáveis da sessão
// gráfica (DISPLAY e as demais): sem elas o cliente não acha a tela ("no
// graphical session", visto no Linux Mint em 19/12/2026). Elas vêm, nesta
// ordem, de um processo acima deste (o próprio Claude Desktop), de um
// processo da sessão do mesmo usuário (cinnamon-session, gnome-shell...) ou,
// por último, do soquete do X e do barramento padrão. Só as que faltam.
const SESSION_VARS = [
  "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP",
  "XDG_SESSION_DESKTOP", "DESKTOP_SESSION", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
  "XDG_DATA_DIRS", "LANG", "LANGUAGE",
];
const SESSION_PROCS = [
  "cinnamon-session", "cinnamon", "gnome-session-binary", "gnome-shell", "xfce4-session",
  "plasmashell", "ksmserver", "mate-session", "lxqt-session", "budgie-wm", "muffin", "nemo-desktop",
];
const readEnviron = (pid) => {
  try {
    const out = {};
    for (const kv of fs.readFileSync(`/proc/${pid}/environ`).toString("utf8").split("\0")) {
      const i = kv.indexOf("=");
      if (i > 0) out[kv.slice(0, i)] = kv.slice(i + 1);
    }
    return out;
  } catch (_) { return null; }
};
const parentOf = (pid) => {
  try {
    const s = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
    return parseInt(s.slice(s.lastIndexOf(")") + 2).split(" ")[1], 10) || 0;
  } catch (_) { return 0; }
};
const ownerOf = (pid) => {
  try { return fs.statSync(`/proc/${pid}`).uid; } catch (_) { return -1; }
};
const graphical = (e) => e && (e.DISPLAY || e.WAYLAND_DISPLAY);
function sessionEnv() {
  // 1. Os processos acima deste.
  let pid = process.ppid;
  for (let i = 0; i < 16 && pid > 1; i++) {
    const e = readEnviron(pid);
    if (graphical(e)) return { from: `processo ${pid} acima da extensão`, env: e };
    pid = parentOf(pid);
  }
  // 2. Um processo da sessão gráfica do mesmo usuário.
  const uid = process.getuid();
  let any = null;
  let pids = [];
  try { pids = fs.readdirSync("/proc").filter((d) => /^\d+$/.test(d)); } catch (_) {}
  for (const p of pids) {
    if (ownerOf(p) !== uid) continue;
    let comm = "";
    try { comm = fs.readFileSync(`/proc/${p}/comm`, "utf8").trim(); } catch (_) { continue; }
    const preferred = SESSION_PROCS.includes(comm);
    if (!preferred && any && any.bus) continue;
    const e = readEnviron(p);
    if (!graphical(e)) continue;
    if (preferred) return { from: `${comm} (${p})`, env: e };
    // A program of the session (with its D-Bus, which accessibility needs)
    // over the X server's own process (which has none).
    if (!any || (!any.bus && e.DBUS_SESSION_BUS_ADDRESS)) {
      any = { from: `${comm} (${p})`, env: e, bus: !!e.DBUS_SESSION_BUS_ADDRESS };
    }
  }
  if (any) return any;
  // 3. O soquete do X e o barramento padrão.
  const e = {};
  try {
    const xs = fs.readdirSync("/tmp/.X11-unix").filter((n) => /^X\d+$/.test(n)).sort();
    if (xs.length) e.DISPLAY = ":" + xs[0].slice(1);
  } catch (_) {}
  const run = `/run/user/${uid}`;
  if (fs.existsSync(run)) {
    e.XDG_RUNTIME_DIR = run;
    if (fs.existsSync(`${run}/bus`)) e.DBUS_SESSION_BUS_ADDRESS = `unix:path=${run}/bus`;
    const w = (() => { try { return fs.readdirSync(run).find((n) => /^wayland-\d+$/.test(n)); } catch (_) { return null; } })();
    if (w) e.WAYLAND_DISPLAY = w;
  }
  const xa = path.join(os.homedir(), ".Xauthority");
  if (fs.existsSync(xa)) e.XAUTHORITY = xa;
  return graphical(e) ? { from: "soquetes da sessão", env: e } : null;
}

const env = { ...process.env };
if (!windows && !graphical(env)) {
  const found = sessionEnv();
  if (found) {
    const added = [];
    for (const k of SESSION_VARS) {
      if (!env[k] && found.env[k]) { env[k] = found.env[k]; added.push(`${k}=${found.env[k]}`); }
    }
    const bus = `/run/user/${process.getuid()}/bus`;
    if (!env.DBUS_SESSION_BUS_ADDRESS && fs.existsSync(bus)) {
      env.DBUS_SESSION_BUS_ADDRESS = `unix:path=${bus}`;
      added.push(`DBUS_SESSION_BUS_ADDRESS=unix:path=${bus}`);
    }
    log(`sessão gráfica de ${found.from}: ${added.join(" ")}`);
  } else {
    log("nenhuma sessão gráfica encontrada: só as ferramentas de arquivos e links vão funcionar");
  }
}
// Nunca herdados: o cérebro desta extensão cria o próprio token, e o
// cliente só recebe o dele.
delete env.FREEFALL_OWNER_TOKEN;
delete env.FREEFALL_OWNER_BRAIN;
if (!windows) env.PYTHONNOUSERSITE = "1";
const switches = ["ALLOW_ACTIONS", "ALLOW_DRIVE", "CONFIRMATIONS"]
  .map((k) => `${k}=${env["FREEFALL_DESKTOP_" + k] ?? "(padrão)"}`).join(" ");
log(`iniciando ${python} (${switches})`);
// Sem shell e com lista de argumentos: o caminho pode ter espaços.
const child = spawn(python, ["-I", "-B", "-m", "freefall.cli", "desktop", "--client", client, "--log-dir", logDir], {
  env, cwd: root, stdio: ["pipe", "pipe", "pipe"], windowsHide: true,
});
process.stdin.pipe(child.stdin);
child.stdout.pipe(process.stdout);
child.stderr.on("data", (d) => { try { fs.appendFileSync(logFile, d); } catch (_) {} });
child.on("error", (e) => { log(`erro ao iniciar: ${e.message}`); process.exit(1); });
child.on("exit", (code, sig) => { log(`servidor saiu: código ${code} sinal ${sig}`); process.exit(code ?? 1); });
const stop = () => { try { child.kill(); } catch (_) {} };
process.stdin.on("end", stop);
process.on("SIGTERM", stop);
process.on("SIGINT", stop);
