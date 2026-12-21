// Freefall para Claude: inicia `freefall desktop` (servidor MCP, cérebro sem
// modelo e o cliente do sistema) com o Python que vem dentro da extensão
// (runtime/brain/python). stdin e stdout são o canal MCP e passam direto;
// stderr e os registros vão para %LOCALAPPDATA%\FreefallClaude (Windows),
// ~/Library/Logs/FreefallClaude (macOS) ou ~/.local/state/FreefallClaude (Linux).
// As chaves da extensão chegam no ambiente (FREEFALL_DESKTOP_*), postas pelo
// Claude Desktop a partir das configurações que só o usuário muda.
"use strict";
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const os = require("os");

const windows = process.platform === "win32";
const mac = process.platform === "darwin";
const stateHome = process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state");
const logDir = windows
  ? path.join(process.env.LOCALAPPDATA || os.tmpdir(), "FreefallClaude")
  : mac
    ? path.join(os.homedir(), "Library", "Logs", "FreefallClaude")
    : path.join(stateHome, "FreefallClaude");
try { fs.mkdirSync(logDir, { recursive: true }); } catch (_) {}
const logFile = path.join(logDir, "server.log");
const log = (msg) => { try { fs.appendFileSync(logFile, `[${new Date().toISOString()}] ${msg}\n`); } catch (_) {} };

const root = path.resolve(__dirname, "..", "runtime");
const python = windows
  ? path.join(root, "brain", "python", "python.exe")
  // No macOS vão dois Pythons, um para cada tipo de processador.
  : path.join(root, "brain", mac ? `python-${process.arch}` : "python", "bin", "python3");
const client = path.join(root, "bin", windows ? "freefall-windows.exe" : mac ? "freefall-mac" : "freefall-linux");
for (const f of [python, client]) {
  if (!fs.existsSync(f)) {
    log(`arquivo não encontrado: ${f}`);
    process.stderr.write(`Freefall: arquivo não encontrado: ${f}\n`);
    process.exit(1);
  }
}
// Um .mcpb aberto no Linux ou no macOS pode perder o bit de execução.
if (!windows) {
  for (const f of [python, client, path.join(root, "bin", "freefall-fixture")]) {
    try { fs.chmodSync(f, 0o755); } catch (_) {}
  }
}

// Claude Desktop no Linux inicia as extensões sem as variáveis da sessão
// gráfica: DISPLAY e as demais faltam ("no graphical session", visto no
// Linux Mint em 19/12/2026) e o barramento da sessão chega desligado
// (DBUS_SESSION_BUS_ADDRESS=disabled:, que quebrou a acessibilidade na
// 0.4.1: "unsupported transport 'disabled'"). Cada variável que falta, ou
// que veio com um valor que não serve, é completada a partir, nesta ordem,
// de um processo acima deste (o próprio Claude Desktop), de um processo da
// sessão do mesmo usuário (cinnamon-session, gnome-shell...) e, por último,
// do soquete do X e do barramento padrão. O que já serve fica como está.
const SESSION_VARS = [
  "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP",
  "XDG_SESSION_DESKTOP", "DESKTOP_SESSION", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
  "AT_SPI_BUS_ADDRESS", "XDG_DATA_DIRS", "LANG", "LANGUAGE",
];
const SESSION_PROCS = [
  "cinnamon-session", "cinnamon-session-binary", "cinnamon", "gnome-session-binary", "gnome-shell",
  "xfce4-session", "plasmashell", "ksmserver", "mate-session", "lxqt-session", "budgie-wm", "muffin",
  "nemo-desktop", "at-spi-bus-launcher", "at-spi-bus-laun",
];
// O soquete de um endereço "unix:path=/run/user/1000/bus,guid=..." (ou null).
const busSocket = (addr) => {
  const m = /^unix:(?:.*,)?path=([^,;]+)/.exec(addr || "");
  return m ? m[1] : null;
};
// Um valor que serve: não vazio; um barramento que existe e não é "disabled:";
// um arquivo de autorização do X que existe.
const usable = (k, v) => {
  if (!v || !String(v).trim()) return false;
  if (k === "DBUS_SESSION_BUS_ADDRESS" || k === "AT_SPI_BUS_ADDRESS") {
    if (/^disabled/i.test(v)) return false;
    const sock = busSocket(v);
    return sock ? fs.existsSync(sock) : true;
  }
  if (k === "XAUTHORITY" || k === "XDG_RUNTIME_DIR") return fs.existsSync(v);
  return true;
};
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
const graphical = (e) => !!e && (usable("DISPLAY", e.DISPLAY) || usable("WAYLAND_DISPLAY", e.WAYLAND_DISPLAY));
// De onde as variáveis podem vir, a melhor fonte primeiro.
function sessionSources() {
  const sources = [];
  // 1. Os processos acima deste.
  let pid = process.ppid;
  for (let i = 0; i < 16 && pid > 1; i++) {
    const e = readEnviron(pid);
    if (e) sources.push({ from: `processo ${pid} acima da extensão`, env: e });
    pid = parentOf(pid);
  }
  // 2. Os processos da sessão gráfica do mesmo usuário: primeiro os do
  // próprio ambiente (cinnamon-session...), depois qualquer programa com
  // tela e barramento, e por fim qualquer um com tela.
  const uid = process.getuid();
  const named = [], withBus = [], withScreen = [];
  let pids = [];
  try { pids = fs.readdirSync("/proc").filter((d) => /^\d+$/.test(d)); } catch (_) {}
  for (const p of pids) {
    if (Number(p) === process.pid || ownerOf(p) !== uid) continue;
    let comm = "";
    try { comm = fs.readFileSync(`/proc/${p}/comm`, "utf8").trim(); } catch (_) { continue; }
    const preferred = SESSION_PROCS.includes(comm);
    if (!preferred && withBus.length >= 4 && withScreen.length >= 4) continue;
    const e = readEnviron(p);
    if (!graphical(e)) continue;
    const src = { from: `${comm} (${p})`, env: e };
    if (preferred) named.push(src);
    else if (usable("DBUS_SESSION_BUS_ADDRESS", e.DBUS_SESSION_BUS_ADDRESS)) withBus.push(src);
    else withScreen.push(src);
  }
  named.sort((a, b) => SESSION_PROCS.indexOf(a.from.split(" ")[0]) - SESSION_PROCS.indexOf(b.from.split(" ")[0]));
  sources.push(...named, ...withBus.slice(0, 4), ...withScreen.slice(0, 4));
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
  sources.push({ from: "soquetes da sessão", env: e });
  return sources;
}
// Completa `env` e devolve o que mudou ("VAR=valor (de onde)").
function completeSession(env) {
  const changed = [];
  let sources = null;
  const hadScreen = graphical(env);
  for (const k of SESSION_VARS) {
    if (usable(k, env[k])) continue;
    // Com uma tela já dada, a outra (WAYLAND_DISPLAY ou DISPLAY) não é inventada.
    if (hadScreen && (k === "DISPLAY" || k === "WAYLAND_DISPLAY" || k === "XDG_SESSION_TYPE")) continue;
    const bad = env[k];
    sources = sources || sessionSources();
    // A tela e o tipo de sessão vêm de quem tem tela; o resto, de qualquer fonte.
    const hit = sources.find((s) => usable(k, s.env[k]));
    if (hit) {
      env[k] = hit.env[k];
      changed.push(`${k}=${hit.env[k]} (${hit.from}${bad ? `; era "${bad}"` : ""})`);
    } else if (bad !== undefined && !usable(k, bad)) {
      // Um valor que não serve atrapalha mais do que a falta dele.
      delete env[k];
      changed.push(`${k} removida (era "${bad}")`);
    }
  }
  return changed;
}

const env = { ...process.env };
if (!windows && !mac) {
  try {
    const changed = completeSession(env);
    if (changed.length) log(`sessão gráfica completada: ${changed.join(" | ")}`);
    if (!graphical(env)) log("nenhuma sessão gráfica encontrada: só as ferramentas de arquivos e links vão funcionar");
    // O servidor mostra isto no autoteste (freefall_selftest).
    env.FREEFALL_DESKTOP_SESSION_NOTE = changed.filter((c) => c.includes("=")).map((c) => c.split("=")[0]).join(",");
  } catch (e) {
    log(`erro ao procurar a sessão gráfica: ${e.message}`);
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
