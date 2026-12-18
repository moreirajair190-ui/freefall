// Freefall para Claude: inicia o servidor MCP do Freefall com o Python que vem
// dentro da extensão (runtime\brain\python). stdin e stdout são o canal MCP e
// passam direto; stderr vai para %LOCALAPPDATA%\FreefallClaude\server.log.
"use strict";
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const os = require("os");

const logDir = path.join(process.env.LOCALAPPDATA || os.tmpdir(), "FreefallClaude");
try { fs.mkdirSync(logDir, { recursive: true }); } catch (_) {}
const logFile = path.join(logDir, "server.log");
const log = (msg) => { try { fs.appendFileSync(logFile, `[${new Date().toISOString()}] ${msg}\n`); } catch (_) {} };

const root = path.resolve(__dirname, "..", "runtime");
const python = path.join(root, "brain", "python", "python.exe");
if (!fs.existsSync(python)) {
  log(`python.exe não encontrado em ${python}`);
  process.stderr.write(`Freefall: python.exe não encontrado em ${python}\n`);
  process.exit(1);
}

// Porta que nenhum cérebro usa: nesta versão o servidor sempre trabalha
// sozinho, só no modo Teste, mesmo com outro Freefall aberto na 8765.
const env = { ...process.env, FREEFALL_PORT: "8799" };
log(`iniciando ${python}`);
const child = spawn(python, ["-I", "-B", "-m", "freefall.cli", "mcp"], {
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
