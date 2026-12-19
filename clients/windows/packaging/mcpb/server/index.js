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
  for (const f of [python, client, path.join(root, "bin", "freefall-overlay")]) {
    try { fs.chmodSync(f, 0o755); } catch (_) {}
  }
}

const env = { ...process.env };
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
